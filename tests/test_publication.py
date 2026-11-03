import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from ashen_review_bot import cnb
from ashen_review_bot.config import Config
from ashen_review_bot.events import Request
from ashen_review_bot.publication import Publisher, comment_body, publication_reply, verified_approval
from ashen_review_bot.review import Reviewer
from ashen_review_bot.store import Store


@pytest.fixture
def sample(tmp_path, request):
    config = Config("cli_test", "oc_group", "ou_bot", "example/team/agnes_core", tmp_path / "source", tmp_path,
                    auto_comment=True, auto_approve=True)
    store = Store(tmp_path / "queue.sqlite3")
    url = "https://cnb.cool/example/team/agnes_core/-/pulls/1131"
    store.enqueue(Request("om_123", config.chat_id, "ou_user", url, 1131, getattr(request, "param", "high")), 20)
    job = store.claim(lambda: {"model": "gpt-6-astra", "reasoning_effort": "ultra"})
    result = {"base_sha": "a" * 40, "head_sha": "b" * 40, "verdict": "建议合入", "summary": "验证完成",
              "report": "实现行为与调用方已经核验。" * 20, "review_complete": True, "covered_files": ["file.py"]}
    pull = {"number": 1131, "state": "open", **{side: {"sha": sha * 40, "ref": f"refs/heads/{side}", "repo": {"path": config.allowed_repo}} for side, sha in (("base", "a"), ("head", "b"))}}
    run = Reviewer(config).run_path(job)
    run.mkdir(parents=True)
    (run / "packet.json").write_text(json.dumps({"url": url, "pull": pull, "changed_files": ["file.py"]}))
    (run / "validated.json").write_text(json.dumps(result))
    (run / "report.md").write_text(result["report"])
    store.complete(job, result, run / "report.md", publish=True)
    job = store.next_publication()
    return config, store, job, result, pull, run


def gateway(monkeypatch, sample, *, create_failure=None, move_after_comment=False, approval_status="review_submitted"):
    config, _, job, result, pull, _ = sample
    calls, comments = [], []
    response = {"status": approval_status, "decision": "approve", "repo": config.allowed_repo, "number": 1131,
                "expected_head_sha": result["head_sha"], "observed_head_sha_before": result["head_sha"], "observed_head_sha_after": result["head_sha"],
                "post_attempted": True, "race_detected": False, "merge_performed": False,
                "review_readback": {"id": "r1", "reviewer_username": "actor", "state": "approved"}, "error": None}

    class Session:
        async def list_tools(self):
            return SimpleNamespace(tools=[SimpleNamespace(name=name) for name in cnb.READ_TOOLS | cnb.PUBLICATION_TOOLS])

    @asynccontextmanager
    async def session(_):
        yield Session()

    async def call(_, name, arguments, **kwargs):
        calls.append((name, arguments, kwargs))
        if name == "cnb_get_pull":
            if move_after_comment and comments:
                return {**pull, "head": {**pull["head"], "sha": "c" * 40}}
            return pull
        if name == "cnb_list_pull_comments":
            return list(comments)
        assert kwargs.get("publication") is True
        if name == "cnb_create_pull_comment":
            if create_failure != "before":
                comments.append({"id": "c1", "body": arguments["body"]})
            if create_failure:
                raise TimeoutError()
            return comments[-1]
        if name == "cnb_approve_pull":
            return response
        raise AssertionError(name)

    monkeypatch.setattr(cnb, "session", session)
    monkeypatch.setattr(cnb, "call", call)
    return calls, comments, response


@pytest.mark.parametrize("sample", ["high", "xhigh", "ultra"], indirect=True)
def test_publish_complete_report_and_approve_once(sample, monkeypatch):
    config, store, job, result, _, run = sample
    calls, comments, _ = gateway(monkeypatch, sample)
    publisher = Publisher(config)
    receipt = asyncio.run(publisher.run(job))
    assert receipt["comment"] == "posted" and receipt["approval"] == "approved"
    assert comments[0]["body"].endswith(f"<!-- agnes-pr-risk-review head={result['head_sha']} -->")
    assert "ultra" not in comments[0]["body"] and "high" not in comments[0]["body"]
    assert "gpt-6-astra" in comments[0]["body"]
    assert "推理强度" not in comments[0]["body"]
    effort = json.loads(job["execution"])["reasoning_effort"]
    for stage in ("started", "result"):
        assert f"推理强度：{effort}" in store.db.execute("SELECT body FROM outbox WHERE stage=?", (stage,)).fetchone()[0]
    assert f"推理强度：{effort}" in publication_reply(job, receipt)
    assert "推理强度" not in (run / "report.md").read_text()
    assert asyncio.run(publisher.run(job)) == receipt
    assert sum(name == "cnb_create_pull_comment" for name, *_ in calls) == 1
    assert sum(name == "cnb_approve_pull" for name, *_ in calls) == 1
    assert not any("merge" in name for name, *_ in calls)
    assert json.loads(publisher.journal_path(job).read_text())["finished"]


def test_child_workspace_cannot_supply_publication_receipts(sample, monkeypatch):
    config, _, job, _, _, run = sample
    (run / "publication.json").write_text(json.dumps({"finished": True, "comment": "posted", "approval": "approved"}))
    calls, _, _ = gateway(monkeypatch, sample)
    receipt = asyncio.run(Publisher(config).run(job))
    assert receipt["approval"] == "approved"
    assert any(name == "cnb_approve_pull" for name, *_ in calls)
    assert run not in Publisher(config).journal_path(job).parents


def test_secondary_repository_publication_routes_every_read_and_write(sample, monkeypatch):
    config, _, job, _, _, _ = sample
    calls, _, _ = gateway(monkeypatch, sample)
    root = replace(config, allowed_repo="other/default", source_repo=config.data_dir / "unused",
                   review_repositories={config.allowed_repo: config.source_repo})
    receipt = asyncio.run(Publisher(root).run(job))
    assert receipt["comment"] == "posted" and receipt["approval"] == "approved"
    assert calls and all(arguments["repo"] == config.allowed_repo for _, arguments, _ in calls)
    assert root.allowed_repo == "other/default"


def test_publication_includes_only_matching_parent_attribution(sample, monkeypatch):
    from ashen_review_bot.attribution import attribution_path, result_key
    config, _, job, result, _, _ = sample
    config = replace(config, notify_risk_authors=True)
    data = {"head_sha": result["head_sha"], "result_key": result_key(result), "findings": [
        {"severity": "P3", "title": "Risk", "path": "file.py", "start_line": 1,
         "authors": [{"cnb_username": "alice", "display_name": "Alice", "commit": "d" * 40}]}]}
    attribution_path(config, job).write_text(json.dumps(data))
    _, comments, _ = gateway(monkeypatch, sample)
    receipt = asyncio.run(Publisher(config).run(job))
    assert receipt["comment"] == "posted" and "@alice" in comments[0]["body"]


def test_stale_attribution_is_not_published(sample, monkeypatch):
    from ashen_review_bot.attribution import attribution_path, result_key
    config, _, job, result, _, _ = sample
    config = replace(config, notify_risk_authors=True)
    attribution_path(config, job).write_text(json.dumps({"head_sha": "c" * 40, "result_key": result_key(result), "findings": [{"bad": "@other"}]}))
    _, comments, _ = gateway(monkeypatch, sample)
    assert asyncio.run(Publisher(config).run(job))["comment"] == "posted"
    assert "@other" not in comments[0]["body"]


@pytest.mark.parametrize("verdict", ["满足条件后合入", "暂不建议合入"])
def test_conditional_or_failed_review_comments_but_never_approves(sample, monkeypatch, verdict):
    config, _, job, result, _, run = sample
    result["verdict"] = verdict
    job["result"] = json.dumps(result)
    (run / "validated.json").write_text(json.dumps(result))
    calls, _, _ = gateway(monkeypatch, sample)
    receipt = asyncio.run(Publisher(config).run(job))
    assert receipt["comment"] == "posted" and receipt["approval"] == "not_submitted"
    assert not any(name == "cnb_approve_pull" for name, *_ in calls)


@pytest.mark.parametrize("change", [{"review_complete": False}, {"covered_files": []}, {"head_sha": "d" * 40}])
def test_incomplete_or_wrong_version_never_publishes(sample, monkeypatch, change):
    config, _, job, result, _, run = sample
    (run / "validated.json").write_text(json.dumps({**result, **change}))
    calls, _, _ = gateway(monkeypatch, sample)
    receipt = asyncio.run(Publisher(config).run(job))
    assert receipt["comment"] == "not_posted"
    assert calls == []


@pytest.mark.parametrize("change", ["head", "base", "closed"])
def test_changed_version_or_closed_pr_before_publication_never_writes(sample, monkeypatch, change):
    config, _, job, _, pull, _ = sample
    if change == "closed":
        pull["state"] = "closed"
    else:
        pull[change]["sha"] = "d" * 40
    calls, _, _ = gateway(monkeypatch, sample)
    receipt = asyncio.run(Publisher(config).run(job))
    assert receipt["comment"] == "not_posted"
    assert not any(name in cnb.PUBLICATION_TOOLS for name, *_ in calls)


def test_changed_head_after_comment_never_approves(sample, monkeypatch):
    config, _, job, _, _, _ = sample
    calls, _, _ = gateway(monkeypatch, sample, move_after_comment=True)
    receipt = asyncio.run(Publisher(config).run(job))
    assert receipt["comment"] == "posted" and receipt["approval"] == "not_submitted"
    assert not any(name == "cnb_approve_pull" for name, *_ in calls)


def test_comment_lost_response_reconciles_without_reposting(sample, monkeypatch):
    config, _, job, _, _, _ = sample
    calls, _, _ = gateway(monkeypatch, sample, create_failure="after")
    receipt = asyncio.run(Publisher(config).run(job))
    assert receipt["comment"] == "posted" and receipt["approval"] == "approved"
    assert sum(name == "cnb_create_pull_comment" for name, *_ in calls) == 1


def test_unconfirmed_comment_stops_writes_and_retries(sample, monkeypatch):
    config, _, job, _, _, _ = sample
    calls, _, _ = gateway(monkeypatch, sample, create_failure="before")
    receipt = asyncio.run(Publisher(config).run(job))
    assert receipt["comment"] == "unknown" and receipt["approval"] == "not_submitted"
    asyncio.run(Publisher(config).run(job))
    assert sum(name == "cnb_create_pull_comment" for name, *_ in calls) == 1
    assert not any(name == "cnb_approve_pull" for name, *_ in calls)


@pytest.mark.parametrize("stage", ["comment", "approval"])
def test_crash_after_write_intent_does_not_repeat_mutation(sample, monkeypatch, stage):
    config, _, job, result, _, run = sample
    calls, comments, _ = gateway(monkeypatch, sample)
    state = {"comment": "sending", "approval": "not_submitted"}
    if stage == "approval":
        comments.append({"id": "c1", "body": comment_body(result, json.loads(job["execution"]))})
        state.update(comment="posted", comment_id="c1", approval="sending")
    Publisher(config).journal_path(job).write_text(json.dumps(state))
    receipt = asyncio.run(Publisher(config).run(job))
    assert receipt[stage] == "unknown"
    assert not any(name in cnb.PUBLICATION_TOOLS for name, *_ in calls)


@pytest.mark.parametrize("verdict", ["建议合入", "满足条件后合入", "暂不建议合入"])
def test_existing_different_conclusions_do_not_block_new_report(sample, monkeypatch, verdict):
    config, _, job, result, _, run = sample
    result["verdict"] = verdict
    result["report"] = "已完成源码审查。本次结论：" + verdict
    job["result"] = json.dumps(result)
    (run / "validated.json").write_text(json.dumps(result))
    calls, comments, _ = gateway(monkeypatch, sample)
    for index, old_verdict in enumerate(("建议合入", "暂不建议合入")):
        comments.append({"id": f"old-{index}", "body": f"{old_verdict}\n<!-- agnes-pr-risk-review head={result['head_sha']} -->"})
    original = list(comments)
    receipt = asyncio.run(Publisher(config).run(job))
    assert receipt["comment"] == "posted"
    assert receipt["approval"] == ("approved" if verdict == "建议合入" else "not_submitted")
    assert comments[:2] == original
    assert comments[-1]["body"] == comment_body(result, json.loads(job["execution"]))
    assert sum(name == "cnb_create_pull_comment" for name, *_ in calls) == 1


@pytest.mark.parametrize("copies", [1, 2])
def test_matching_report_reused_despite_other_old_comments(sample, monkeypatch, copies):
    config, _, job, result, _, _ = sample
    calls, comments, _ = gateway(monkeypatch, sample)
    comments.append({"id": "different", "body": f"暂不建议合入\n<!-- agnes-pr-risk-review head={result['head_sha']} -->"})
    for index in range(copies):
        comments.append({"id": f"same-{index}", "body": comment_body(result, json.loads(job["execution"]))})
    receipt = asyncio.run(Publisher(config).run(job))
    assert receipt["comment"] == "posted" and receipt["approval"] == "approved"
    assert receipt["comment_id"] == f"same-{copies - 1}"
    assert not any(name == "cnb_create_pull_comment" for name, *_ in calls)


def test_unrelated_old_comment_does_not_resolve_unknown_write(sample, monkeypatch):
    config, _, job, result, _, _ = sample
    calls, comments, _ = gateway(monkeypatch, sample)
    comments.append({"id": "old", "body": f"旧报告\n<!-- agnes-pr-risk-review head={result['head_sha']} -->"})
    Publisher(config).journal_path(job).write_text(json.dumps({"comment": "sending", "approval": "not_submitted"}))
    receipt = asyncio.run(Publisher(config).run(job))
    assert receipt["comment"] == "unknown" and receipt["approval"] == "not_submitted"
    assert not any(name in cnb.PUBLICATION_TOOLS for name, *_ in calls)


def test_unknown_approval_never_claims_success_or_retries(sample, monkeypatch):
    config, _, job, _, _, _ = sample
    calls, _, _ = gateway(monkeypatch, sample, approval_status="verification_unknown")
    receipt = asyncio.run(Publisher(config).run(job))
    assert receipt["comment"] == "posted" and receipt["approval"] == "unknown"
    asyncio.run(Publisher(config).run(job))
    assert sum(name == "cnb_approve_pull" for name, *_ in calls) == 1


@pytest.mark.parametrize("field,value", [("observed_head_sha_after", "c" * 40), ("race_detected", True), ("merge_performed", True), ("review_readback", None)])
def test_approval_requires_full_receipt(sample, monkeypatch, field, value):
    config, _, job, result, _, _ = sample
    _, _, response = gateway(monkeypatch, sample)
    response[field] = value
    assert not verified_approval(response, config, job, result)


def test_publication_recovery_does_not_rerun_review(sample):
    _, store, job, _, _, _ = sample
    store.recover(2)
    assert store.claim() is None
    assert store.next_publication()["message_id"] == job["message_id"]
    store.publication_done(job, {"comment": "posted", "approval": "approved"}, "success")
    store.recover(2)
    assert store.next_publication() is None
