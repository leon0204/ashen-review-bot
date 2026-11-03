import asyncio
import json
from types import SimpleNamespace

import pytest

from ashen_review_bot.config import Config
from ashen_review_bot.events import Request, Query
from ashen_review_bot import review
from ashen_review_bot.process import ProcessFailure
from ashen_review_bot.progress import query_reply
from ashen_review_bot.retry import PRVersionChanged, PRReviewStopped, attempt_limit
from ashen_review_bot.service import Service
from ashen_review_bot.store import Store


VERSION = "审查期间 PR base/head/state 发生变化，需要重新审查"


@pytest.fixture
def config(tmp_path):
    return Config("cli_test", "oc_group", "ou_bot", "a/b", tmp_path / "source", tmp_path)


@pytest.mark.parametrize("failure,limit", [
    (PRVersionChanged(VERSION), 5),
    (ProcessFailure("普通网络错误"), 2),
    (ProcessFailure("审查副本源码不再对应 PR head"), 1),
    (PRReviewStopped("PR 已关闭或已合并，停止自动重试"), 1),
    (PRReviewStopped("等待 PR 版本稳定超过 10 分钟"), 1),
])
def test_service_uses_bounded_error_specific_retry_budget(config, failure, limit):
    async def run():
        calls = []
        class Reviewer:
            async def run(self, job):
                calls.append(job)
                if len(calls) == limit:
                    svc.stop.set()
                raise failure
        svc = Service(config, reviewer=Reviewer())
        svc.store.enqueue(Request("om_retry", "oc_group", "ou_user", "https://cnb.cool/a/b/-/pulls/1", 1,
                                  "ultra", "review 要求", "特别注意事务"), 20)
        original_fail = svc.store.fail
        def fail(*args, **kwargs):
            original_fail(*args, **kwargs)
            with svc.store.db:
                svc.store.db.execute("UPDATE jobs SET next_at=0 WHERE state='queued'")
        svc.store.fail = fail
        await asyncio.wait_for(svc.worker(), 3)
        job = svc.store.query_job(1)
        assert job["state"] == "failed" and job["attempts"] == limit
        assert len(calls) == limit
        assert all(j["execution"]["reasoning_effort"] == "ultra" and j["review_notes"] == "特别注意事务" for j in calls)
        messages = [r[0] for r in svc.store.db.execute("SELECT body FROM outbox WHERE stage LIKE 'failure-%' ORDER BY id")]
        assert len(messages) == limit and "已停止自动重试" in messages[-1]
        if limit == 5:
            assert "第 5/5 次尝试" in messages[-2]
            assert "连续 120 秒不变" in messages[0]
        if limit == 2:
            assert "第 2/2 次尝试" in messages[0]
        assert svc.store.next_publication() is None
    asyncio.run(run())


def retry_job(config):
    job = {"number": 1, "message_id": "om_retry", "attempts": 3, "error": VERSION}
    run = review.Reviewer(config).run_path(job)
    run.mkdir(parents=True)
    return job, run


@pytest.mark.parametrize("changing_side", ["base", "head"])
def test_stability_window_resets_on_either_branch_without_starting_codex(config, monkeypatch, changing_side):
    job, run = retry_job(config)
    clock, snapshots = [0], []
    async def sleep(seconds):
        clock[0] += seconds
    monkeypatch.setattr(review, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0]))
    monkeypatch.setattr(review, "asyncio", SimpleNamespace(timeout=asyncio.timeout, sleep=sleep))
    async def snapshot(*_):
        snapshots.append(clock[0])
        pull = {"state": "open", "base": {"sha": "a"}, "head": {"sha": "b"}}
        if clock[0] >= 60:
            pull[changing_side]["sha"] = "c"
        return pull, []
    async def forbidden(*_, **__):
        raise AssertionError("stability wait must not invoke a process")
    monkeypatch.setattr(review.cnb, "snapshot", snapshot)
    monkeypatch.setattr(review, "command", forbidden)
    asyncio.run(review.Reviewer(config).wait_for_stable(job))
    assert snapshots == [0, 30, 60, 90, 120, 150, 180]
    phase = json.loads((run / "phase.json").read_text())
    assert phase["stable_seconds"] == 120 and phase["phase"] == "waiting_stability"
    assert job["attempts"] == 3


def test_closed_pr_during_stability_wait_stops_without_codex(config, monkeypatch):
    job, _ = retry_job(config)
    async def snapshot(*_):
        return {"state": "closed"}, []
    monkeypatch.setattr(review.cnb, "snapshot", snapshot)
    with pytest.raises(PRReviewStopped, match="已关闭或已合并"):
        asyncio.run(review.Reviewer(config).wait_for_stable(job))


def test_network_timeout_is_not_mislabeled_as_ten_minute_instability(config, monkeypatch):
    job, _ = retry_job(config)
    async def snapshot(*_):
        raise TimeoutError("network")
    monkeypatch.setattr(review.cnb, "snapshot", snapshot)
    with pytest.raises(TimeoutError, match="network"):
        asyncio.run(review.Reviewer(config).wait_for_stable(job))


def test_stability_wait_has_a_deadline(config, monkeypatch):
    job, _ = retry_job(config)
    real_timeout = asyncio.timeout
    monkeypatch.setattr(review, "asyncio", SimpleNamespace(timeout=lambda _: real_timeout(0.01), sleep=asyncio.sleep))
    async def snapshot(*_):
        await asyncio.sleep(1)
    monkeypatch.setattr(review.cnb, "snapshot", snapshot)
    with pytest.raises(PRReviewStopped, match="尚未启动 Codex"):
        asyncio.run(review.Reviewer(config).wait_for_stable(job))


def test_progress_displays_version_budget_and_stability_without_claiming_model_started(config):
    store = Store(config.data_dir / "queue.sqlite3")
    store.enqueue(Request("om_retry", "oc_group", "ou_user", "https://cnb.cool/a/b/-/pulls/1", 1), 20)
    with store.db:
        store.db.execute("UPDATE jobs SET attempts=2,error=?", (VERSION,))
    job = store.claim()
    run = review.Reviewer(config).run_path(job)
    run.mkdir(parents=True)
    review.Reviewer(config).phase(job, "waiting_stability", stable_seconds=30, required_stable_seconds=120)
    answer = query_reply(Query("om_query", "oc_group", "ou_user", "progress", 1), config, store)
    assert "第 3/5 次" in answer and "尚未启动 Codex" in answer and "30/120 秒" in answer
    assert attempt_limit(config, VERSION) == 5 and attempt_limit(config, "普通错误") == 2
