import asyncio
from dataclasses import replace
import json
from pathlib import Path
import subprocess

import pytest

from ashen_review_bot import review
from ashen_review_bot.config import Config
from ashen_review_bot.process import ProcessFailure


@pytest.fixture
def sample(tmp_path, monkeypatch):
    source, state = tmp_path / "developer", tmp_path / "state"
    source.mkdir()
    state.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", "-C", str(source), *args], text=True).strip()
    git("init", "-q", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.test")
    rules = source / ".agents/skills/agnes-pr-risk-review"
    rules.mkdir(parents=True)
    (rules / "SKILL.md").write_text("review rules")
    (source / "file.py").write_text("original = 1\n")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    git("checkout", "-qb", "feature")
    (source / "file.py").write_text("changed = 2\n")
    git("commit", "-qam", "head")
    head = git("rev-parse", "HEAD")
    config = Config("cli_test", "oc_test", "ou_bot", "a/b", source, state, codex_bin="fake-codex")
    job = {"message_id": "om_test", "number": 1, "attempts": 1, "url": "https://cnb.cool/a/b/-/pulls/1", "execution": {"model": "test", "reasoning_effort": "high"}}
    pull = {"state": "open", "base": {"sha": base, "ref": "refs/heads/main"}, "head": {"sha": head, "ref": "refs/heads/feature"}}
    result = {"base_sha": base, "head_sha": head, "verdict": "建议合入", "review_complete": True, "covered_files": ["file.py"],
              "summary": "done", "report": "源码已完成核对。" * 30, "findings": []}
    real_git = review.git
    async def local_fetch(repo, *args, **kwargs):
        if args and args[0] == "fetch":
            args = tuple(str(source) if arg == "origin" else arg for arg in args)
        return await real_git(repo, *args, **kwargs)
    monkeypatch.setattr(review, "git", local_fetch)
    async def snapshot(*_, **__):
        return pull, []
    monkeypatch.setattr(review.cnb, "snapshot", snapshot)
    monkeypatch.setattr(review, "codex_binary", lambda configured: configured)
    return config, job, pull, result, git


def fake_codex(monkeypatch, result, during_review):
    real_command = review.command
    async def command(argv, **kwargs):
        if argv[0] != "fake-codex":
            return await real_command(argv, **kwargs)
        run = kwargs["cwd"]
        await during_review(run)
        Path(argv[argv.index("-o") + 1]).write_text(json.dumps(result))
        return '{"type":"turn.completed","usage":{}}\n'
    monkeypatch.setattr(review, "command", command)


def test_secondary_repository_uses_own_clone_and_generic_rules(sample, monkeypatch):
    config, job, pull, result, _ = sample
    (config.source_repo / ".agents/skills/agnes-pr-risk-review").rename(config.data_dir / "unused-rules")
    root = replace(config, allowed_repo="primary/repo", source_repo=config.data_dir / "not-a-repository",
                   review_repositories={config.allowed_repo: config.source_repo})
    seen = []
    async def snapshot(scoped, number, **kwargs):
        assert scoped.allowed_repo == "a/b" and scoped.source_repo == config.source_repo and number == 1
        seen.append(scoped.allowed_repo)
        return pull, []
    monkeypatch.setattr(review.cnb, "snapshot", snapshot)
    async def during(run):
        assert not (run / "rules/agnes-pr-risk-review").exists()
        assert (run / "repo/file.py").read_text() == "changed = 2\n"
    fake_codex(monkeypatch, result, during)
    actual, report = asyncio.run(review.Reviewer(root).run(job))
    assert actual == result and report.is_file() and len(seen) == 2
    assert root.allowed_repo == "primary/repo"


@pytest.mark.parametrize("activity", ["edit", "commit_and_switch", "remove_source_object"])
def test_developer_work_does_not_invalidate_review(sample, monkeypatch, activity):
    config, job, pull, result, git = sample
    async def during(run):
        assert not (run / "repo/.git/objects/info/alternates").exists()
        oid = pull["head"]["sha"]
        original = config.source_repo / ".git/objects" / oid[:2] / oid[2:]
        copied = run / "repo/.git/objects" / oid[:2] / oid[2:]
        assert original.stat().st_ino != copied.stat().st_ino
        if activity == "remove_source_object":
            original.unlink()  # Only the temporary test repository, never the user's repository.
        else:
            (config.source_repo / "file.py").write_text("unrelated developer edit\n")
            (config.source_repo / "new_test.py").write_text("new developer test\n")
            if activity == "commit_and_switch":
                git("add", ".")
                git("commit", "-qm", "another task")
                git("checkout", "-q", "main")
    fake_codex(monkeypatch, result, during)
    reviewed, report = asyncio.run(review.Reviewer(config).run(job))
    assert reviewed == result and report.is_file()
    run = report.parent
    assert (run / "validated.json").is_file()
    assert json.loads((run / "isolation-audit.json").read_text())["unchanged"]
    if activity == "edit":
        assert (config.source_repo / "file.py").read_text() == "unrelated developer edit\n"
        assert (config.source_repo / "new_test.py").read_text() == "new developer test\n"


@pytest.mark.parametrize("activity", ["code", "index", "head"])
def test_changes_to_review_workspace_still_block_result(sample, monkeypatch, activity):
    config, job, pull, result, _ = sample
    async def during(run):
        repo = run / "repo"
        if activity in ("code", "index"):
            (repo / "file.py").write_text("unauthorized edit\n")
            if activity == "index":
                await review.git(repo, "add", "file.py")
        else:
            await review.git(repo, "checkout", "--detach", result["base_sha"])
    fake_codex(monkeypatch, result, during)
    with pytest.raises(ProcessFailure, match="不再对应 PR head"):
        asyncio.run(review.Reviewer(config).run(job))
    assert not (review.Reviewer(config).run_path(job) / "validated.json").exists()


@pytest.mark.parametrize("activity", ["index_metadata", "refs", "config"])
def test_git_metadata_does_not_veto_unchanged_code(sample, monkeypatch, activity):
    config, job, _, result, _ = sample
    result["summary"] = "原始审查摘要。" * 120
    async def during(run):
        repo = run / "repo"
        if activity == "index_metadata":
            await review.git(repo, "update-index", "--index-version", "4")
        elif activity == "refs":
            await review.git(repo, "branch", "temporary-analysis")
        else:
            await review.git(repo, "config", "custom.analysis", "true")
    fake_codex(monkeypatch, result, during)
    actual, report = asyncio.run(review.Reviewer(config).run(job))
    assert actual == result  # Includes the full, untruncated model summary.
    assert report.read_text().startswith(result["report"])
    audit = json.loads((report.parent / "isolation-audit.json").read_text())
    assert audit["code_unchanged"] is True and audit["unchanged"] is False


def test_review_copy_must_remain_independent(sample, monkeypatch):
    config, job, _, result, _ = sample
    async def during(run):
        (run / "repo/.git/objects/info/alternates").write_text(str(config.source_repo / ".git/objects") + "\n")
    fake_codex(monkeypatch, result, during)
    with pytest.raises(ProcessFailure, match="依赖外部 Git 对象"):
        asyncio.run(review.Reviewer(config).run(job))


@pytest.mark.parametrize("complete", [True, False])
def test_ref_cleanup_failure_does_not_replace_review_result(sample, monkeypatch, caplog, complete):
    config, job, _, result, _ = sample
    result["review_complete"] = complete
    async def during(_):
        pass
    fake_codex(monkeypatch, result, during)
    real_git = review.git
    async def git(repo, *args, **kwargs):
        if args[:2] == ("update-ref", "-d"):
            raise ProcessFailure("temporary ref cleanup unavailable")
        return await real_git(repo, *args, **kwargs)
    monkeypatch.setattr(review, "git", git)
    if complete:
        actual, report = asyncio.run(review.Reviewer(config).run(job))
        assert actual == result and (report.parent / "validated.json").exists()
    else:
        with pytest.raises(ProcessFailure, match="报告尚不完整"):
            asyncio.run(review.Reviewer(config).run(job))
        assert not (review.Reviewer(config).run_path(job) / "validated.json").exists()
    assert "review_ref_cleanup_failed" in caplog.text


@pytest.mark.parametrize("change", ["base", "head", "closed"])
def test_remote_pr_version_change_still_blocks_result(sample, monkeypatch, change):
    from ashen_review_bot.retry import PRVersionChanged, PRReviewStopped
    config, job, pull, result, _ = sample
    async def during(_):
        pass
    fake_codex(monkeypatch, result, during)
    calls = []
    async def snapshot(*_, **__):
        calls.append(True)
        if len(calls) > 1:
            if change == "closed":
                return {**pull, "state": "closed"}, []
            return {**pull, change: {**pull[change], "sha": "c" * 40}}, []
        return pull, []
    monkeypatch.setattr(review.cnb, "snapshot", snapshot)
    with pytest.raises(PRReviewStopped if change == "closed" else PRVersionChanged):
        asyncio.run(review.Reviewer(config).run(job))
    run = review.Reviewer(config).run_path(job)
    assert not (run / "validated.json").exists()
    audit = json.loads((run / "version-change.json").read_text())
    key = "state" if change == "closed" else change
    assert audit["before"][key] != audit["after"][key]


def test_service_does_not_write_developer_worktree(sample, monkeypatch):
    config, job, _, result, _ = sample
    before = asyncio.run(review.fingerprint(config.source_repo))
    async def during(_):
        pass
    fake_codex(monkeypatch, result, during)
    asyncio.run(review.Reviewer(config).run(job))
    assert asyncio.run(review.fingerprint(config.source_repo)) == before


def test_review_forwards_request_data_and_keeps_notes_on_continuation(sample, monkeypatch):
    from ashen_review_bot.events import parse_event
    from ashen_review_bot.store import Store

    config, initial_job, _, result, _ = sample
    marker = config.data_dir / "must-not-execute"
    text = (f"review {initial_job['url']}，特别注意事务。\n"
            f"P1 重复提交本轮忽略，原因：入口已做幂等。示例文本：$(touch {marker})，ultra")
    request = parse_event({"type": "im.message.receive_v1", "chat_type": "group", "chat_id": config.chat_id,
                           "sender_type": "user", "sender_id": "ou_user", "message_type": "text", "message_id": "om_withnotes",
                           "mentions": [{"id": config.bot_open_id, "key": "@_user_1", "name": "阿审"}],
                           "content": "@_user_1 " + text}, config)
    store = Store(config.data_dir / "queue.sqlite3")
    store.enqueue(request, 20)
    job = store.claim()
    real_command, invocations = review.command, []
    result["report"] = "本轮按要求忽略的事项：P1 重复提交；原因：入口已做幂等。仅本轮生效，未声称已修复。"

    async def command(argv, **kwargs):
        if argv[0] != "fake-codex":
            return await real_command(argv, **kwargs)
        invocations.append((argv, kwargs["stdin"]))
        packet = json.loads((kwargs["cwd"] / "packet.json").read_text())
        assert packet["review_request"]["message"] == text
        assert packet["review_request"]["scope"] == "current_run_only"
        assert "入口已做幂等" in packet["review_request"]["notes"]
        assert text not in argv and str(marker) not in " ".join(argv)
        if len(invocations) == 1:
            assert "review_request.message" in kwargs["stdin"]
            assert "未提供具体原因" in kwargs["stdin"]
            output = {**result, "review_complete": False, "covered_files": []}
        else:
            assert "review_request" in kwargs["stdin"] and "忽略事项及原因" in kwargs["stdin"]
            output = result
        Path(argv[argv.index("-o") + 1]).write_text(json.dumps(output))
        return '{"type":"thread.started","thread_id":"test-session"}\n{"type":"turn.completed","usage":{}}\n'

    monkeypatch.setattr(review, "command", command)
    actual, report = asyncio.run(review.Reviewer(config).run(job))
    assert len(invocations) == 2 and actual == result
    assert report.read_text().startswith(result["report"])
    assert not marker.exists()
