import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
import os
import time

import pytest

from ashen_review_bot import cnb
from ashen_review_bot.config import Config
from ashen_review_bot.handover import claim_idle
from ashen_review_bot.process import ProcessFailure
from ashen_review_bot.scheduled_pr import ScheduledPR, ScheduledPRs
from ashen_review_bot.store import Store


@pytest.fixture
def setup(tmp_path, monkeypatch):
    config = Config("cli_test", "oc_group", "ou_bot", "test/repo", tmp_path / "source", tmp_path,
                    scheduled_pr_enabled=True)
    store = Store(tmp_path / "queue.sqlite3")
    scheduler = ScheduledPR(config, store)
    monkeypatch.setenv(config.scheduled_pr_token_env, "teammate-test-token")
    versions = {"base": "a" * 40, "head": "b" * 40}

    async def changes():
        return dict(versions), True

    async def current_versions():
        return dict(versions)

    monkeypatch.setattr(scheduler, "changes", changes)
    monkeypatch.setattr(scheduler, "versions", current_versions)
    return config, store, scheduler, versions


def pull(config, number=1, **updates):
    return {"number": str(number), "state": "open", "body": "", "author": {"username": config.scheduled_pr_author},
            "base": {"ref": "refs/heads/" + config.scheduled_pr_base, "sha": "a" * 40, "repo": {"path": config.allowed_repo}},
            "head": {"ref": "refs/heads/" + config.scheduled_pr_head, "sha": "b" * 40, "repo": {"path": config.allowed_repo}},
            **updates}


def gateway(monkeypatch, config, *, pulls=None, failure=None, author=None, moved=False, page_size=100):
    records, calls, sessions = list(pulls or []), [], []

    @asynccontextmanager
    async def session(_, **kwargs):
        sessions.append(kwargs)
        yield object()

    async def call(_, name, args, **kwargs):
        assert kwargs == {"scheduled": True}
        calls.append((name, args))
        if name == "cnb_list_pulls":
            rows = [p for p in records if args["state"] == "all" or p["state"] == args["state"]]
            return deepcopy(rows[(args["page"] - 1) * page_size:args["page"] * page_size])
        if name == "cnb_get_pull":
            return deepcopy(next(p for p in records if int(p["number"]) == args["number"]))
        if name == "cnb_create_pull":
            created = pull(replace(config, scheduled_pr_head=args["head"], scheduled_pr_base=args["base"]), max([int(p["number"]) for p in records] or [0]) + 1, body=args["body"])
            if author:
                created["author"]["username"] = author
            if moved:
                created["head"]["sha"] = "c" * 40
            if failure != "before":
                records.append(created)
            if failure:
                raise TimeoutError()
            return deepcopy(created)
        raise AssertionError(name)

    monkeypatch.setattr(cnb, "session", session)
    monkeypatch.setattr(cnb, "call", call)
    return records, calls, sessions


def creates(calls):
    return [args for name, args in calls if name == "cnb_create_pull"]


def test_existing_pr_by_any_author_skips_even_on_second_page(setup, monkeypatch):
    config, store, scheduler, _ = setup
    unrelated = [pull(config, n + 1) for n in range(100)]
    for p in unrelated:
        p["head"]["ref"] = "refs/heads/other"
    existing = pull(config, 1284, author={"username": "other-member"})
    _, calls, _ = gateway(monkeypatch, config, pulls=unrelated + [existing])
    result = asyncio.run(scheduler.check())
    assert result["state"] == "existing" and result["number"] == 1284
    assert not creates(calls)
    assert [args["page"] for name, args in calls if name == "cnb_list_pulls"] == [1, 2, 3]
    assert store.db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    assert store.db.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0


def test_proxy_page_cap_does_not_hide_existing_pr(setup, monkeypatch):
    config, _, scheduler, _ = setup
    unrelated = [pull(config, n + 1) for n in range(10)]
    for p in unrelated:
        p["head"]["ref"] = "refs/heads/other"
    _, calls, _ = gateway(monkeypatch, config, pulls=unrelated + [pull(config, 1284)], page_size=10)
    result = asyncio.run(scheduler.check())
    assert result["state"] == "existing" and result["number"] == 1284
    assert not creates(calls)


def test_short_pages_recover_unknown_creation_after_restart(setup, monkeypatch):
    config, store, scheduler, versions = setup
    marker = "<!-- ashen-scheduled-pr:recover-later-page -->"
    store.set(scheduler.pending_key, {"scope": scheduler.scope, "versions": versions, "marker": marker})
    records = [pull(config, n + 1, state="closed") for n in range(10)]
    _, calls, _ = gateway(monkeypatch, config, pulls=records + [pull(config, 11, body=marker)], page_size=10)
    restarted = ScheduledPR(config, store)
    result = asyncio.run(restarted.check())
    assert result["state"] == "created" and result["number"] == 11
    assert store.get(scheduler.pending_key) is None
    assert not creates(calls)


def test_repeated_page_blocks_creation(setup, monkeypatch):
    config, store, scheduler, _ = setup
    _, calls, _ = gateway(monkeypatch, config)
    original = cnb.call

    async def repeated(sess, name, args, **kwargs):
        if name == "cnb_list_pulls":
            p = pull(config)
            p["head"]["ref"] = "refs/heads/other"
            return [p]
        return await original(sess, name, args, **kwargs)

    monkeypatch.setattr(cnb, "call", repeated)
    with pytest.raises(ProcessFailure, match="分页未推进"):
        asyncio.run(scheduler.check())
    assert not creates(calls) and store.get(scheduler.pending_key) is None


def test_create_readback_then_restart_skips_existing(setup, monkeypatch):
    config, store, scheduler, _ = setup
    _, calls, sessions = gateway(monkeypatch, config)
    assert asyncio.run(scheduler.check())["state"] == "created"
    assert store.get("scheduled_pr_pending") is None
    store.db.close()
    reopened = Store(config.data_dir / "queue.sqlite3")
    assert asyncio.run(ScheduledPR(config, reopened).check())["state"] == "existing"
    assert len(creates(calls)) == 1
    assert sessions[0]["token_env"] == config.scheduled_pr_token_env
    assert creates(calls)[0]["head"] == "feat-ca" and creates(calls)[0]["base"] == "pavo-dev"
    assert reopened.get("scheduled_pr_last_created")["actual_author"] == "example-author"


def test_closed_pr_does_not_block_next_creation(setup, monkeypatch):
    config, _, scheduler, _ = setup
    _, calls, _ = gateway(monkeypatch, config, pulls=[pull(config, state="closed")])
    assert asyncio.run(scheduler.check())["state"] == "created"
    assert len(creates(calls)) == 1


def test_no_changes_and_dry_run_do_not_write(setup, monkeypatch):
    config, store, scheduler, versions = setup
    _, calls, sessions = gateway(monkeypatch, config)
    assert asyncio.run(scheduler.check(dry_run=True))["state"] == "would_create"
    assert sessions[0]["token_env"] is None

    async def unchanged():
        return versions, False

    monkeypatch.setattr(scheduler, "changes", unchanged)
    assert asyncio.run(scheduler.check())["state"] == "no_changes"
    assert not creates(calls) and store.get("scheduled_pr_pending") is None


def test_missing_creator_token_never_falls_back(setup, monkeypatch):
    config, _, scheduler, _ = setup
    monkeypatch.delenv(config.scheduled_pr_token_env)
    _, calls, sessions = gateway(monkeypatch, config)
    assert asyncio.run(scheduler.check())["state"] == "missing_credential"
    assert calls == sessions == []


@pytest.mark.parametrize("failure,expected", [("before", "unknown"), ("after", "created")])
def test_timeout_reconciles_and_never_repeats_write(setup, monkeypatch, failure, expected):
    config, store, scheduler, _ = setup
    _, calls, _ = gateway(monkeypatch, config, failure=failure)
    assert asyncio.run(scheduler.check())["state"] == expected
    # Recreate scheduler to simulate restart while keeping the durable intent.
    assert asyncio.run(ScheduledPR(config, store).check())["state"] in ("unknown", "existing")
    assert len(creates(calls)) == 1


@pytest.mark.parametrize("kwargs", [{"author": "approver"}, {"moved": True}])
def test_wrong_author_or_changed_version_stops_creating(setup, monkeypatch, kwargs):
    config, store, scheduler, _ = setup
    _, calls, _ = gateway(monkeypatch, config, **kwargs)
    assert asyncio.run(scheduler.check())["state"] == "unknown"
    assert store.get("scheduled_pr_pending")
    assert asyncio.run(scheduler.check())["state"] == "unknown"
    assert len(creates(calls)) == 1


def test_recheck_catches_pr_created_during_git_fetch(setup, monkeypatch):
    config, _, scheduler, versions = setup
    records, calls, _ = gateway(monkeypatch, config)

    async def changes():
        records.append(pull(config))
        return versions, True

    monkeypatch.setattr(scheduler, "changes", changes)
    assert asyncio.run(scheduler.check())["state"] == "existing"
    assert not creates(calls)


def test_changed_branches_do_not_create(setup, monkeypatch):
    config, _, scheduler, versions = setup
    _, calls, _ = gateway(monkeypatch, config)

    async def current():
        return {**versions, "head": "c" * 40}

    monkeypatch.setattr(scheduler, "versions", current)
    assert asyncio.run(scheduler.check())["state"] == "branches_changed"
    assert not creates(calls)


def test_headers_use_teammate_only_for_creator(monkeypatch):
    monkeypatch.setenv("SXDEVOPS_TOKEN", "approver-token")
    monkeypatch.setenv("ASHEN_PR_SXDEVOPS_TOKEN", "creator-token")
    transport = {"bearer_token_env_var": "SXDEVOPS_TOKEN"}
    assert cnb.connection_headers(transport)["Authorization"] == "Bearer approver-token"
    assert cnb.connection_headers(transport, "ASHEN_PR_SXDEVOPS_TOKEN")["Authorization"] == "Bearer creator-token"
    assert os.environ["SXDEVOPS_TOKEN"] == "approver-token"
    monkeypatch.setenv("ASHEN_PR_SXDEVOPS_TOKEN", "approver-token")
    with pytest.raises(ProcessFailure, match="相同"):
        cnb.connection_headers(transport, "ASHEN_PR_SXDEVOPS_TOKEN")


def test_handover_waits_for_scheduled_pr(setup):
    _, store, _, _ = setup
    store.set("health", {"pid": 123, "listener": "ready", "heartbeat": time.time()})
    store.set("scheduled_pr_running", True)
    assert claim_idle(store, 123) is None
    assert not store.get("stop_requested", False)
    store.set("scheduled_pr_running", False)
    assert claim_idle(store, 123) == {"prior_pause": False}


def test_schedule_keeps_next_check_across_restart_and_pause(setup, monkeypatch):
    config, store, scheduler, _ = setup
    count = 0

    async def check():
        nonlocal count
        count += 1
        return scheduler.result("existing", number=1)

    monkeypatch.setattr(scheduler, "check", check)

    async def run_briefly():
        stop = asyncio.Event()
        task = asyncio.create_task(scheduler.run(stop))
        await asyncio.sleep(0.01)
        stop.set()
        await task

    asyncio.run(run_briefly())
    assert count == 1
    assert time.time() + 170 < store.get("scheduled_pr")["next_check_at"] < time.time() + 190
    asyncio.run(run_briefly())
    assert count == 1
    store.set("scheduled_pr", {})
    store.set("paused", True)
    asyncio.run(run_briefly())
    assert count == 1 and not store.get("scheduled_pr_running")


@pytest.mark.parametrize("updates", [{"scheduled_pr_interval": 0}, {"scheduled_pr_head": "-bad"},
    {"scheduled_pr_head": "a..b"}, {"scheduled_pr_base": "feat-ca"}, {"scheduled_pr_token_env": "a token"}])
def test_invalid_schedule_config(setup, updates):
    config, store, _, _ = setup
    with pytest.raises(ValueError):
        ScheduledPR(replace(config, **updates), store)


def test_git_copy_is_independent_and_squashed_changes_are_skipped(tmp_path, monkeypatch):
    from ashen_review_bot import scheduled_pr as module
    from ashen_review_bot.review import git
    config = Config("cli_test", "oc_group", "ou_bot", "test/repo", tmp_path / "source", tmp_path,
                    scheduled_pr_enabled=True)
    config.source_repo.mkdir()
    scheduler = ScheduledPR(config, Store(tmp_path / "queue.sqlite3"))

    async def check():
        source = config.source_repo
        await git(source, "init")
        await git(source, "config", "user.name", "Test")
        await git(source, "config", "user.email", "test@example.test")
        (source / "file.txt").write_text("base\n")
        await git(source, "add", "file.txt")
        await git(source, "commit", "-m", "base")
        base = (await git(source, "rev-parse", "HEAD")).strip()
        (source / "file.txt").write_text("feature\n")
        await git(source, "commit", "-am", "feature")
        head = (await git(source, "rev-parse", "HEAD")).strip()
        await git(source, "update-ref", "refs/heads/feat-ca", head)
        await git(source, "update-ref", "refs/heads/pavo-dev", base)
        versions = {"head": head, "base": base}

        async def current():
            return dict(versions)

        async def local_git(repo, *args, **kwargs):
            args = [str(source) if arg == "https://cnb.cool/test/repo.git" else arg for arg in args]
            return await git(repo, *args, **kwargs)

        monkeypatch.setattr(scheduler, "versions", current)
        monkeypatch.setattr(module, "git", local_git)
        (source / "file.txt").write_text("parallel developer edit\n")
        before = (source / ".git/config").read_bytes()
        assert await scheduler.changes() == (versions, True)
        copied = tmp_path / "scheduled-pr.git"
        assert not (copied / "objects/info/alternates").exists()
        original_object = source / ".git/objects" / head[:2] / head[2:]
        copied_object = copied / "objects" / head[:2] / head[2:]
        assert original_object.stat().st_ino != copied_object.stat().st_ino
        assert (source / "file.txt").read_text() == "parallel developer edit\n"
        assert (source / ".git/config").read_bytes() == before
        # Same final tree after squash must not repeatedly open empty PRs.
        squash = (await git(source, "commit-tree", f"{head}^{{tree}}", "-p", base, "-m", "squash")).strip()
        await git(source, "update-ref", "refs/heads/pavo-dev", squash)
        versions["base"] = squash
        assert await scheduler.changes() == (versions, False)

    asyncio.run(check())


def test_interactive_tokens_keep_approval_and_creator_separate(setup, monkeypatch):
    from ashen_review_bot import cli
    config, _, _, _ = setup
    monkeypatch.delenv("SXDEVOPS_TOKEN", raising=False)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)

    async def transport(_):
        return {"bearer_token_env_var": "SXDEVOPS_TOKEN"}

    answers = iter(["original-approval-token", "teammate-creator-token"])
    monkeypatch.setattr(cnb, "registered_transport", transport)
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: next(answers))
    cli.prompt_pr_tokens(config)
    assert os.environ["SXDEVOPS_TOKEN"] == "original-approval-token"
    assert os.environ[config.scheduled_pr_token_env] == "teammate-creator-token"


def test_creation_tools_never_allow_approval_or_merge():
    async def check():
        for name in ("cnb_approve_pull", "cnb_merge_pull", "cnb_update_pull"):
            with pytest.raises(ValueError, match="未授权"):
                await cnb.call(None, name, {}, scheduled=True)

    asyncio.run(check())


def multi_scheduler(config, store, monkeypatch, versions, reverse=False):
    routes = [{"head": "feat-ca", "base": "pavo-dev"}, {"head": "pavo-dev", "base": "main"}]
    runner = ScheduledPRs(replace(config, scheduled_pr_routes=routes[::-1] if reverse else routes), store)
    for route in runner.routes:
        async def changes():
            return dict(versions), True
        async def current():
            return dict(versions)
        monkeypatch.setattr(route, "changes", changes)
        monkeypatch.setattr(route, "versions", current)
    return runner


def test_two_routes_create_distinct_prs_with_robot_overview_and_dedup(setup, monkeypatch):
    config, store, _, versions = setup
    runner = multi_scheduler(config, store, monkeypatch, versions)
    _, calls, _ = gateway(monkeypatch, config)
    result = asyncio.run(runner.check())
    assert [r["state"] for r in result["routes"]] == ["created", "created"]
    assert [(p["head"], p["base"]) for p in creates(calls)] == [("feat-ca", "pavo-dev"), ("pavo-dev", "main")]
    assert all(p["body"].startswith("此pr由阿审robot创建\n\n") for p in creates(calls))
    assert len({r["pending"] for r in result["routes"]}) == 1
    assert all(r["last_created"]["actual_author"] == "example-author" for r in result["routes"])
    restarted = multi_scheduler(config, store, monkeypatch, versions, reverse=True)
    assert [r["state"] for r in asyncio.run(restarted.check())["routes"]] == ["existing", "existing"]
    assert len(creates(calls)) == 2


def test_legacy_unknown_write_is_preserved_without_blocking_other_route(setup, monkeypatch):
    config, store, old, versions = setup
    pending = {"scope": old.scope, "versions": versions, "marker": "unconfirmed-test-marker"}
    store.set("scheduled_pr_pending", pending)
    runner = multi_scheduler(config, store, monkeypatch, versions)
    _, calls, _ = gateway(monkeypatch, config)
    result = asyncio.run(runner.check())
    assert [r["state"] for r in result["routes"]] == ["unknown", "created"]
    assert store.get("scheduled_pr_pending") is None
    assert store.get(runner.routes[0].pending_key) == pending
    assert creates(calls)[0]["head"] == "pavo-dev"
    asyncio.run(runner.check())
    assert len(creates(calls)) == 1


@pytest.mark.parametrize("routes", [[], [{"head":"a","base":"a"}], [{"head":"a","base":"b"}]*2, [{"head":"a"}]])
def test_invalid_multi_route_config(setup, routes):
    config, store, _, _ = setup
    with pytest.raises(ValueError):
        ScheduledPRs(replace(config, scheduled_pr_routes=routes), store)
