import asyncio
from dataclasses import replace
import json
import subprocess

import pytest

from ashen_review_bot.attribution import RiskAttributor, findings_from, group_alert, load_identities, pr_attribution
from ashen_review_bot.config import Config
from ashen_review_bot.events import Request
from ashen_review_bot.lark import Lark
from ashen_review_bot.process import ProcessFailure
from ashen_review_bot.publication import comment_body
from ashen_review_bot.review import Reviewer
from ashen_review_bot.service import Service
from ashen_review_bot.store import Store


@pytest.fixture
def sample(tmp_path):
    config = Config("cli_test", "oc_group", "ou_bot", "a/b", tmp_path / "source", tmp_path,
                    notify_risk_authors=True, identity_map=tmp_path / "identities.toml")
    config.identity_map.write_text('''[[people]]
name="Alice"
git_emails=["alice@example.test"]
lark_open_id="ou_alice"
cnb_username="alice-cnb"
[[people]]
name="Bob"
git_emails=["bob@example.test"]
lark_open_id="ou_bob"
cnb_username="bob-cnb"
''')
    store = Store(tmp_path / "queue.sqlite3")
    store.enqueue(Request("om_test", "oc_group", "ou_requester", "https://cnb.cool/a/b/-/pulls/1", 1), 20)
    job = store.claim()
    run = Reviewer(config).run_path(job)
    repo = run / "repo"
    repo.mkdir(parents=True)

    def git(*args):
        return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args], text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Base Author")
    git("config", "user.email", "base@example.test")
    path = repo / "file.py"
    path.write_text("original one\nunchanged context\noriginal three\n")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    path.write_text("changed by Alice\nunchanged context\noriginal three\n")
    git("commit", "-qam", "first", "--author", "Alice <alice@example.test>")
    first = git("rev-parse", "HEAD")
    path.write_text("changed by Alice\nunchanged context\nchanged by Bob\n")
    git("commit", "-qam", "second", "--author", "Bob <bob@example.test>")
    head = git("rev-parse", "HEAD")
    (run / "packet.json").write_text(json.dumps({"merge_base": base, "changed_files": ["file.py"],
                                               "pull": {"base": {"sha": base}, "head": {"sha": head}}}))
    result = {"base_sha": base, "head_sha": head, "verdict": "满足条件后合入", "summary": "risk",
              "report": "风险报告正文。" * 20, "review_complete": True, "covered_files": ["file.py"],
              "findings": [{"severity": "P2", "title": "Failure", "path": "file.py", "start_line": 1, "end_line": 3}]}

    class Members:
        async def members(self):
            return {"ou_alice": "Alice", "ou_bob": "Bob"}

    return config, store, job, result, Members(), first


def test_blame_only_changed_lines_and_dedup_mentions(sample):
    config, _, job, result, lark, first = sample
    result["findings"].append({**result["findings"][0], "severity": "P3", "start_line": 3})
    data = asyncio.run(RiskAttributor(config, lark).run(job, result))
    authors = data["findings"][0]["authors"]
    assert [(a["display_name"], a["commit"]) for a in authors] == [("Alice", first), ("Bob", result["head_sha"])]
    alert = group_alert(job, data)
    assert [n["user_id"] for row in alert["content"] for n in row if n["tag"] == "at"] == ["ou_alice", "ou_bob"]
    body = comment_body(result, {"model": "test-model", "reasoning_effort": "ultra"}, data)
    assert "@alice-cnb" in body and "@bob-cnb" in body
    assert "base@example.test" not in body and "ultra" not in body


@pytest.mark.parametrize("finding", [
    {"start_line": 2, "end_line": 2}, {"path": "../file.py"}, {"path": "/file.py"},
    {"path": "other.py"}, {"end_line": 102}, {"start_line": 3, "end_line": 1},
])
def test_context_or_invalid_locations_never_assign_author(sample, finding):
    config, _, job, result, lark, _ = sample
    result["findings"][0].update(finding)
    data = asyncio.run(RiskAttributor(config, lark).run(job, result))
    assert not data["findings"][0]["authors"]
    assert data["findings"][0]["unresolved"]
    assert not group_alert(job, data)["verified_user_ids"]


def test_unknown_or_departed_member_is_not_pinged(sample):
    config, _, job, result, _, _ = sample
    config.identity_map.write_text('[[people]]\nname="Alice"\ngit_emails=["alice@example.test"]\nlark_open_id="ou_alice"\ncnb_username="alice-cnb"\n')
    class EmptyMembers:
        async def members(self):
            return {}
    data = asyncio.run(RiskAttributor(config, EmptyMembers()).run(job, result))
    assert not group_alert(job, data)["verified_user_ids"]
    assert "@alice-cnb" in pr_attribution(data) and "@bob-cnb" not in pr_attribution(data)
    assert all(a.get("unresolved") for a in data["findings"][0]["authors"])


def test_duplicate_email_mapping_refuses_all_mentions(sample):
    config, *_ = sample
    with config.identity_map.open("a") as file:
        file.write('[[people]]\nname="Imposter"\ngit_emails=["ALICE@example.test"]\nlark_open_id="ou_other"\n')
    with pytest.raises(ProcessFailure, match="多名成员"):
        load_identities(config.identity_map)


def test_legacy_markdown_findings_and_resolved_exclusion():
    result = {"report": "**[P2][新发现] 国际化错误** — `file.py:529`\n\n"
                         "**[P3][作者已解决] fixed** — `file.py:1`\n"
                         "### [P1] Other — `other.py:20-25`\n未发现 P0/P1\n"}
    assert [(f["severity"], f["title"], f["start_line"], f["end_line"]) for f in findings_from(result)] == [
        ("P2", "国际化错误", 529, 529), ("P1", "Other", 20, 25)]


def test_real_mentions_and_inert_untrusted_text(sample, monkeypatch):
    config, _, job, result, members, _ = sample
    result["findings"][0]["title"] = '<at user_id="all">all</at> @everyone'
    data = asyncio.run(RiskAttributor(config, members).run(job, result))
    sent = []
    async def command(argv, **_):
        sent.append(argv)
        return json.dumps({"ok": True, "identity": "bot", "data": {"chat_id": config.chat_id, "message_id": "om_reply"}})
    monkeypatch.setattr("ashen_review_bot.lark.command", command)
    item = {"message_id": job["message_id"], "stage": "risk-authors", "kind": "risk_mentions", "body": json.dumps(group_alert(job, data))}
    assert asyncio.run(Lark(config).send(item)) == "om_reply"
    argv = sent[0]
    assert argv[argv.index("--msg-type") + 1] == "post"
    payload = json.loads(argv[argv.index("--content") + 1])["zh_cn"]["content"]
    assert {n["user_id"] for row in payload for n in row if n["tag"] == "at"} == {"ou_alice", "ou_bob"}
    assert "<at" not in json.dumps(payload)
    assert "@everyone" not in pr_attribution(data)
    bad = {"verified_user_ids": ["all"], "content": [[{"tag": "at", "user_id": "all"}]]}
    with pytest.raises(ProcessFailure):
        asyncio.run(Lark(config).send({**item, "body": json.dumps(bad)}))
    bad = {"verified_user_ids": ["ou_alice"], "content": [[{"tag": "at", "user_id": "ou_other"}]]}
    with pytest.raises(ProcessFailure):
        asyncio.run(Lark(config).send({**item, "body": json.dumps(bad)}))
    assert len(sent) == 1


def test_completion_queues_mentions_once_and_attribution_failure_preserves_review(sample):
    config, store, job, result, members, _ = sample
    async def run():
        service = Service(config, store=store, lark=members)
        report = config.data_dir / "report.md"
        await service.complete(job, result, report)
        await service.complete(job, result, report)
        rows = store.db.execute("SELECT * FROM outbox WHERE stage='risk-authors'").fetchall()
        assert len(rows) == 1 and rows[0]["kind"] == "risk_mentions"
        assert len(json.loads(rows[0]["body"])["verified_user_ids"]) == 2
        class Failed:
            async def run(self, *_):
                raise TimeoutError()
        service.attributor = Failed()
        await service.complete(job, result, report)
        assert store.query_job()["state"] == "completed"
        assert store.query_job()["attempts"] == 1
    asyncio.run(run())
