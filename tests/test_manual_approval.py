import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import time

import pytest

from ashen_review_bot import cnb
from ashen_review_bot.config import Config
from ashen_review_bot.events import ApprovalRequest, InvalidRequest, Request, parse_event
from ashen_review_bot.handover import claim_idle
from ashen_review_bot.manual_approval import ManualApprover, approval_reply, confirmation_body
from ashen_review_bot.service import Service
from ashen_review_bot.store import Store


PRIMARY = "example/team/agnes_core"
SECONDARY = "example/team/pavo-cli"
URL = f"https://cnb.cool/{PRIMARY}/-/pulls/1375"


def event(content, **changes):
    return {"type": "im.message.receive_v1", "chat_id": "oc_group", "chat_type": "group",
            "sender_type": "user", "sender_id": "ou_requester", "message_id": "om_confirm", "message_type": "text",
            "mentions": [{"id": "ou_bot", "name": "阿审", "key": "@_user_1"}], "content": content, **changes}


@pytest.fixture
def config(tmp_path):
    identities = tmp_path / "identities.toml"
    # Manual confirmation needs no Git-email inference.
    identities.write_text('[[people]]\nname="示例用户乙"\nlark_open_id="ou_requester"\ncnb_username="example-reviewer"\n'
                          '[[people]]\nname="其他成员"\nlark_open_id="ou_other"\ncnb_username="other"\n')
    return Config("cli_test", "oc_group", "ou_bot", PRIMARY, tmp_path / "source", tmp_path,
                  identity_map=identities, manual_approval_enabled=True,
                  review_repositories={SECONDARY: tmp_path / "secondary"})


@pytest.mark.parametrize("repo", [PRIMARY, SECONDARY])
@pytest.mark.parametrize("suffix", ["", "/diff", "/diff/"])
@pytest.mark.parametrize("command", ["pass", "PASS", "Pass", "lgtm", "LGTM", "LgTm", "确认通过"])
@pytest.mark.parametrize("template", ["@阿审 {url} {command}", "@_user_1 {command} {url}", "@阿审 {url} {command}。"])
def test_exact_confirmation_command(config, repo, suffix, command, template):
    url = f"https://cnb.cool/{repo}/-/pulls/1375"
    req = parse_event(event(template.format(url=url + suffix, command=command), message_type="post"), config)
    assert isinstance(req, ApprovalRequest)
    assert req.url == url and req.number == 1375 and req.sender_id == "ou_requester"


@pytest.mark.parametrize("text", [
    f"不要确认通过 {URL}", f"{URL} 确认通过吗？", f"{URL} 未确认通过", f"{URL} 他说确认通过",
    f'"确认通过" {URL}', f"{URL} review 确认通过", f"{URL} 确认通过后怎么办",
    f"{URL} @其他成员 确认通过", f"确认通过 {URL} $(touch forbidden)", f"{URL} 确认通过 ultra",
    f"{URL} bypass", f"{URL} password", f"{URL} lgtmish", f"{URL} approve", f"{URL} pass lgtm",
])
def test_prose_and_review_notes_cannot_skip_review(config, text):
    assert not isinstance(parse_event(event(text), config), ApprovalRequest)


@pytest.mark.parametrize("command", ["pass", "lgtm"])
@pytest.mark.parametrize("template", [
    "{url} {command}?", "do not {command} {url}", '"{command}" {url}', "`{command}` {url}",
    "> {command} {url}", "review {url} {command}", "{url} @其他成员 {command}",
    "{command} {url} $(touch forbidden)", "{url} {command} ultra",
])
def test_english_prose_and_review_notes_cannot_skip_review(config, command, template):
    text = template.format(command=command, url=URL)
    assert not isinstance(parse_event(event(text), config), ApprovalRequest)


@pytest.mark.parametrize("command", ["pass", "lgtm", "确认通过"])
@pytest.mark.parametrize("target", [
    "", "https://cnb.cool/other/repo/-/pulls/1", f"{URL}?x=secret",
    f"{URL}#diff", f"{URL}/evil", f"{URL} {URL.replace('1375','1376')}",
])
def test_bad_confirmation_target_returns_help_without_work(config, command, target):
    text = f"{command} {target}"
    service = Service(config)
    service.accept(event(text))
    request = parse_event(event(text), config)
    assert isinstance(request, InvalidRequest)
    if not target:
        assert "pass" in request.reason and "lgtm" in request.reason
    for table in ("approvals", "jobs", "analysis_jobs", "publications"):
        assert service.store.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert service.store.db.execute("SELECT count(*) FROM outbox").fetchone()[0] == 1


@pytest.mark.parametrize("changes", [{"chat_id": "oc_elsewhere"}, {"chat_type": "p2p"}, {"mentions": []},
                                     {"mentions": [{"id": "ou_imposter", "name": "阿审"}]}, {"sender_type": "bot"}])
@pytest.mark.parametrize("command", ["pass", "lgtm", "确认通过"])
def test_confirmation_keeps_group_and_mention_boundary(config, changes, command):
    assert parse_event(event(f"{URL} {command}", **changes), config) is None


@pytest.mark.parametrize("command", ["pass", "lgtm", "确认通过"])
def test_disabled_command_has_no_review_or_analysis_fallback(config, command):
    service = Service(replace(config, manual_approval_enabled=False))
    service.accept(event(f"{URL} {command}"))
    for table in ("approvals", "jobs", "analysis_jobs"):
        assert service.store.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert "未启用" in service.store.db.execute("SELECT body FROM outbox").fetchone()[0]


def test_confirmation_queue_survives_restart_and_never_creates_review(config):
    service = Service(config)
    incoming = event(f"{URL} 确认通过")
    service.accept(incoming)
    job = service.store.claim_approval()
    service.store.save_approval(job, {"comment": "sending", "snapshot": {"head_sha": "a" * 40}})
    service.store.db.close()
    service = Service(config)
    service.store.recover(2)
    service.accept(incoming)
    service.accept(event(f"{URL} pass"))
    service.accept(event(f"{URL} lgtm"))
    service.accept(event(f"review {URL}"))  # Edited redelivery must not switch workflows.
    assert service.store.db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 1
    assert service.store.db.execute("SELECT count(*) FROM outbox").fetchone()[0] == 1
    assert json.loads(service.store.claim_approval()["result"])["comment"] == "sending"
    for table in ("jobs", "analysis_jobs", "publications"):
        assert service.store.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


@pytest.fixture
def prepared(config):
    store = Store(config.data_dir / "queue.sqlite3")
    store.enqueue_approval(parse_event(event(f"{URL} pass"), config), 20)
    return config, store, store.claim_approval()


class Lark:
    async def members(self):
        return {"ou_requester": "示例用户乙", "ou_other": "其他成员"}


def gateway(monkeypatch, prepared, *, comment_failure=None, approval_failure=None, change_at=None, change_field="head", closed=False):
    config, store, job = prepared
    scoped = config.for_url(job["url"])
    calls, comments = [], []
    reads = 0
    pull = {"number": job["number"], "state": "closed" if closed else "open", "user": {"username": "other"},
            **{side: {"sha": sha * 40, "ref": f"refs/heads/{side}", "repo": {"path": scoped.allowed_repo}}
               for side, sha in (("base", "a"), ("head", "b"))}}
    response = {"status": "review_submitted", "decision": "approve", "repo": scoped.allowed_repo, "number": job["number"],
                "expected_head_sha": "b" * 40, "observed_head_sha_before": "b" * 40, "observed_head_sha_after": "b" * 40,
                "post_attempted": True, "race_detected": False, "merge_performed": False,
                "review_readback": {"id": "r1", "reviewer_username": "service-account", "state": "approved"}}

    @asynccontextmanager
    async def session(config, **kwargs):
        assert config.allowed_repo == scoped.allowed_repo
        assert kwargs["required_tools"] == cnb.READ_TOOLS | cnb.PUBLICATION_TOOLS
        yield object()

    async def call(_, name, arguments, **kwargs):
        nonlocal reads
        assert arguments["repo"] == scoped.allowed_repo
        calls.append((name, arguments))
        if name == "cnb_get_pull":
            reads += 1
            if change_at == reads:
                if change_field == "state":
                    pull["state"] = "closed"
                else:
                    pull[change_field]["sha"] = "c" * 40
            return pull
        if name == "cnb_list_pull_comments":
            return comments
        assert kwargs.get("publication") is True
        checkpoint = json.loads(store.db.execute("SELECT result FROM approvals WHERE message_id=?", (job["message_id"],)).fetchone()[0])
        assert checkpoint["snapshot"] == {"base_sha": "a" * 40, "head_sha": "b" * 40}
        if name == "cnb_create_pull_comment":
            assert checkpoint["comment"] == "sending"
            if comment_failure != "before":
                comments.append({"id": "c1", "body": arguments["body"]})
            if comment_failure:
                raise TimeoutError()
            return comments[-1]
        if name == "cnb_approve_pull":
            assert checkpoint["approval"] == "sending" and checkpoint["comment"] == "posted"
            assert arguments["expected_head_sha"] == "b" * 40
            if approval_failure:
                raise TimeoutError()
            return response
        pytest.fail("Unexpected CNB tool: " + name)

    monkeypatch.setattr(cnb, "session", session)
    monkeypatch.setattr(cnb, "call", call)
    return calls, comments, response


def run(prepared, lark=None):
    config, store, job = prepared
    return asyncio.run(ManualApprover(config, store, lark or Lark()).run(job))


def test_manual_confirmation_comments_as_requester_then_approves_without_review(prepared, monkeypatch):
    calls, comments, _ = gateway(monkeypatch, prepared)
    result = run(prepared)
    assert (result["comment"], result["approval"]) == ("posted", "approved")
    assert comments[0]["body"].startswith("@example-reviewer 已确认上述无阻断事件，允许通过合并。")
    assert "未重新运行自动代码审查" in comments[0]["body"]
    assert "@other" not in comments[0]["body"] and "ou_requester" not in comments[0]["body"]
    writes = [n for n, _ in calls if n in cnb.PUBLICATION_TOOLS]
    assert writes == ["cnb_create_pull_comment", "cnb_approve_pull"]
    for name, args in calls:
        if name in cnb.PUBLICATION_TOOLS:
            assert "人工确认" in args["body"]
            assert not any(word in args["body"] for word in ("群", "飞书", "lark", "ou_requester", "oc_group"))
    assert not any("merge" in name for name, _ in calls)
    config, store, job = prepared
    reply = approval_reply(job, result)
    assert "示例用户乙" in reply and "未运行 review" in reply and "推理强度" not in reply
    store.approval_done(job, result, reply)
    store.recover(2)
    assert store.claim_approval() is None
    for table in ("jobs", "analysis_jobs", "publications"):
        assert store.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_secondary_repository_routes_all_writes(prepared, monkeypatch):
    config, store, job = prepared
    job["url"] = job["url"].replace(PRIMARY, SECONDARY)
    with store.db:
        store.db.execute("UPDATE approvals SET url=?", (job["url"],))
    calls, _, _ = gateway(monkeypatch, prepared)
    assert run(prepared)["approval"] == "approved"
    assert all(args["repo"] == SECONDARY for _, args in calls)
    assert config.allowed_repo == PRIMARY


@pytest.mark.parametrize("invalid", ["missing", "conflict", "shared_account", "name", "username", "member"])
def test_unverified_identity_never_writes_cnb(prepared, monkeypatch, invalid):
    config, store, job = prepared
    if invalid == "missing":
        config.identity_map.write_text("")
    elif invalid == "conflict":
        with config.identity_map.open("a") as f:
            f.write('\n[[people]]\nname="示例用户乙"\nlark_open_id="ou_requester"\ncnb_username="imposter"\n')
    else:
        text = config.identity_map.read_text()
        text = text.replace('cnb_username="other"', 'cnb_username="example-reviewer"') if invalid == "shared_account" else text
        text = text.replace('name="示例用户乙"', 'name="伪造名字"') if invalid == "name" else text
        text = text.replace('cnb_username="example-reviewer"', 'cnb_username="all"') if invalid == "username" else text
        config.identity_map.write_text(text)
    calls, _, _ = gateway(monkeypatch, prepared)
    class NoMember:
        async def members(self):
            return {}
    result = run(prepared, NoMember() if invalid == "member" else None)
    assert result["approval"] == "not_submitted" and result["comment"] == "not_posted"
    assert not calls


@pytest.mark.parametrize("change_at,comment,approval", [(2, "not_posted", "not_submitted"), (3, "posted", "not_submitted"), (4, "posted", "approved")])
@pytest.mark.parametrize("field", ["base", "head", "state"])
def test_version_or_state_change_stops_further_writes(prepared, monkeypatch, change_at, comment, approval, field):
    calls, _, _ = gateway(monkeypatch, prepared, change_at=change_at, change_field=field)
    result = run(prepared)
    assert result["comment"] == comment and result["approval"] == approval and result.get("error")
    assert sum(name == "cnb_approve_pull" for name, _ in calls) == (approval == "approved")


def test_closed_pr_is_never_commented_or_approved(prepared, monkeypatch):
    calls, _, _ = gateway(monkeypatch, prepared, closed=True)
    result = run(prepared)
    assert result["comment"] == "not_posted" and result["approval"] == "not_submitted"
    assert not any(name in cnb.PUBLICATION_TOOLS for name, _ in calls)


@pytest.mark.parametrize("failure,expected", [("before", "unknown"), ("after", "posted")])
def test_comment_timeout_only_uses_readback(prepared, monkeypatch, failure, expected):
    calls, _, _ = gateway(monkeypatch, prepared, comment_failure=failure)
    result = run(prepared)
    assert result["comment"] == expected
    assert result["approval"] == ("approved" if expected == "posted" else "not_submitted")
    config, store, job = prepared
    store.recover(2)
    resumed = store.claim_approval()
    assert asyncio.run(ManualApprover(config, store, Lark()).run(resumed)) == result
    assert sum(name == "cnb_create_pull_comment" for name, _ in calls) == 1


def test_unknown_approval_is_not_retried_after_restart(prepared, monkeypatch):
    calls, _, _ = gateway(monkeypatch, prepared, approval_failure=True)
    result = run(prepared)
    assert result["approval"] == "unknown"
    config, store, job = prepared
    store.recover(2)
    assert asyncio.run(ManualApprover(config, store, Lark()).run(store.claim_approval())) == result
    assert sum(name == "cnb_approve_pull" for name, _ in calls) == 1


@pytest.mark.parametrize("step,present", [("comment", True), ("comment", False), ("approval", True)])
def test_crash_during_write_reconciles_without_repeating_it(prepared, monkeypatch, step, present):
    config, store, job = prepared
    calls, comments, _ = gateway(monkeypatch, prepared)
    snapshot = {"base_sha": "a" * 40, "head_sha": "b" * 40}
    actor = {"name": "示例用户乙", "cnb_username": "example-reviewer", "lark_open_id": "ou_requester"}
    state = {"snapshot": snapshot, "actor": actor, "comment": "sending" if step == "comment" else "posted",
             "approval": "sending" if step == "approval" else "not_submitted"}
    if present:
        comments.append({"id": "c1", "body": confirmation_body(job, actor, snapshot)})
    store.save_approval(job, state)
    store.recover(2)
    result = asyncio.run(ManualApprover(config, store, Lark()).run(store.claim_approval()))
    assert not any(name == "cnb_create_pull_comment" for name, _ in calls)
    if step == "approval":
        assert result["approval"] == "unknown" and not any(name == "cnb_approve_pull" for name, _ in calls)
    else:
        assert result["approval"] == ("approved" if present else "not_submitted")


@pytest.mark.parametrize("field,value", [("expected_head_sha", "c" * 40), ("merge_performed", True),
                                         ("repo", SECONDARY), ("status", "unknown")])
def test_approval_receipt_must_match_exact_version_and_repository(prepared, monkeypatch, field, value):
    _, _, response = gateway(monkeypatch, prepared)
    response[field] = value
    assert run(prepared)["approval"] == "unknown"


@pytest.mark.parametrize("state", ["queued", "running"])
def test_upgrade_waits_for_confirmation(config, state):
    store = Store(config.data_dir / "queue.sqlite3")
    store.enqueue_approval(parse_event(event(f"{URL} 确认通过"), config), 20)
    if state == "running":
        store.claim_approval()
    store.set("health", {"pid": 123, "listener": "ready", "heartbeat": time.time()})
    with store.db:
        store.db.execute("UPDATE outbox SET state='sent'")
    assert claim_idle(store, 123) is None
    assert not store.get("stop_requested", False)


def test_manual_and_automatic_publications_are_serialized(config):
    store = Store(config.data_dir / "queue.sqlite3")
    store.enqueue(Request("om_review", config.chat_id, "ou_other", URL, 1375), 20)
    review = store.claim()
    store.complete(review, {"verdict": "建议合入", "summary": "done", "base_sha": "a" * 40, "head_sha": "b" * 40}, config.data_dir / "report.md", publish=True)
    store.enqueue_approval(parse_event(event(f"{URL} 确认通过"), config), 20)
    published = store.next_publication()
    assert store.claim_approval() is None
    store.publication_done(published, {}, "done")
    assert store.claim_approval()
    assert store.next_publication() is None


def test_queue_limit_and_pause(config):
    store = Store(config.data_dir / "queue.sqlite3")
    store.enqueue_approval(parse_event(event(f"{URL} 确认通过"), config), 1)
    store.enqueue_approval(parse_event(event(f"{URL} 确认通过", message_id="om_another"), config), 1)
    assert store.db.execute("SELECT state FROM approvals WHERE message_id='om_another'").fetchone()[0] == "rejected"
    store.set("paused", True)
    assert store.claim_approval() is None


@pytest.mark.parametrize("command", ["pass", "lgtm", "确认通过"])
def test_existing_review_message_cannot_be_reinterpreted_as_confirmation(config, command):
    service = Service(config)
    service.accept(event(f"review {URL}"))
    service.accept(event(f"{URL} {command}"))
    assert service.store.db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0


@pytest.mark.parametrize("command", ["pass", "lgtm", "确认通过"])
def test_parent_publish_loop_handles_confirmation_without_model(config, command):
    async def check():
        service = Service(config)
        service.accept(event(f"{URL} {command}"))
        class Approver:
            async def run(self, job):
                service.stop.set()
                return {"comment": "posted", "approval": "approved"}
        service.manual_approver = Approver()
        await service.publish()
        assert service.store.db.execute("SELECT state FROM approvals").fetchone()[0] == "done"
        assert service.store.db.execute("SELECT count(*) FROM outbox WHERE stage='approval-result'").fetchone()[0] == 1
        assert service.store.db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
        assert service.store.db.execute("SELECT count(*) FROM analysis_jobs").fetchone()[0] == 0
    asyncio.run(check())
