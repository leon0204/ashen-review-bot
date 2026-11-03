import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import threading
import time

import pytest

from ashen_review_bot import cnb
from ashen_review_bot.config import Config
from ashen_review_bot.events import Query, Request
from ashen_review_bot.process import ProcessFailure
from ashen_review_bot.progress import query_reply
from ashen_review_bot.review import Reviewer
from ashen_review_bot.service import Lock, Service
from ashen_review_bot.store import Store


@pytest.fixture
def config(tmp_path):
    return Config("cli_test", "oc_group", "ou_bot", "a/b", tmp_path / "source", tmp_path)


def request(mid="om_one", number=1, effort=None):
    return Request(mid, "oc_group", "ou_" + mid, f"https://cnb.cool/a/b/-/pulls/{number}", number, effort)


def result():
    return {"base_sha": "a" * 40, "head_sha": "b" * 40, "verdict": "满足条件后合入", "summary": "risk",
            "report": "report" * 30, "review_complete": True, "covered_files": ["file.py"]}


def finish(config, store, job):
    run = Reviewer(config).run_path(job)
    run.mkdir(parents=True)
    pull = {"state": "open", "base": {"sha": "a" * 40}, "head": {"sha": "b" * 40}}
    (run / "packet.json").write_text(json.dumps({"pull": pull, "url": job["url"], "changed_files": ["file.py"]}))
    (run / "validated.json").write_text(json.dumps(result()))
    (run / "report.md").write_text(result()["report"])
    store.complete(job, result(), run / "report.md", publish=True)
    return pull


def test_simultaneous_people_create_one_job_and_keep_both_requests(config):
    path = config.data_dir / "queue.sqlite3"
    Store(path).db.close()
    barrier = threading.Barrier(2)
    def enqueue(mid):
        store = Store(path)
        barrier.wait(timeout=3)
        try:
            return store.enqueue(request(mid), 20)
        finally:
            store.db.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert all(pool.map(enqueue, ["om_one", "om_two"]))
    store = Store(path)
    assert store.db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
    assert store.db.execute("SELECT count(DISTINCT job_id),count(*) FROM requests").fetchone()[:] == (1, 2)
    assert not store.enqueue(request("om_two"), 20)


def test_merge_when_full_and_keep_original_settings(config):
    store = Store(config.data_dir / "queue.sqlite3")
    store.enqueue(request(effort="high"), 1)
    store.enqueue(request("om_two", effort="ultra"), 1)
    assert store.db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
    job = store.claim()
    assert job["execution"]["reasoning_effort"] == "high"
    assert "合并" in store.db.execute("SELECT body FROM outbox WHERE message_id='om_two' AND stage='queued'").fetchone()[0]
    merged = store.db.execute("SELECT body FROM outbox WHERE message_id='om_two' AND stage='queued'").fetchone()[0]
    assert "沿用本轮推理强度：high" in merged and "ultra" not in merged
    assert all("ultra" not in r[0] for r in store.db.execute("SELECT body FROM outbox"))
    store.enqueue(request("om_three", number=3), 1)
    assert store.db.execute("SELECT state FROM jobs WHERE message_id='om_three'").fetchone()[0] == "rejected"


def test_running_retry_and_restart_fan_out_but_publish_and_ping_once(config):
    path = config.data_dir / "queue.sqlite3"
    store = Store(path)
    store.enqueue(request(), 20)
    job = store.claim()
    # A review lasting more than a minute is still shared by later callers.
    with store.db:
        store.db.execute("UPDATE jobs SET created=?", (time.time() - 120,))
    store.enqueue(request("om_two"), 20)
    store.fail(job, "temporary", 2)
    store.enqueue(request("om_three"), 20)
    store.db.close()
    store = Store(path)
    with store.db:
        store.db.execute("UPDATE jobs SET next_at=0")
    job = store.claim()
    assert job["attempts"] == 2
    store.complete(job, result(), config.data_dir / "report.md", publish=True,
                   attribution={"findings": [{"severity": "P2", "title": "risk", "path": "file.py", "start_line": 1, "authors": []}]})
    publication = store.next_publication()
    assert publication and store.next_publication() is None
    store.publication_done(job, {"comment": "posted"}, "已发布")
    store.recover(2)
    assert store.claim() is None and store.next_publication() is None
    for mid in ("om_one", "om_two", "om_three"):
        stages = {r[0] for r in store.db.execute("SELECT stage FROM outbox WHERE message_id=?", (mid,))}
        assert {"queued", "started", "started-2", "failure-1", "result", "report", "publication"} <= stages
    assert store.db.execute("SELECT count(*) FROM outbox WHERE stage='risk-authors'").fetchone()[0] == 1


@pytest.mark.parametrize("changed", [None, "base", "head", "state", "unavailable"])
def test_completed_within_window_reused_only_after_fresh_version_check(config, monkeypatch, changed):
    store = Store(config.data_dir / "queue.sqlite3")
    store.enqueue(request(), 20)
    first = store.claim()
    pull = finish(config, store, first)
    store.enqueue(request("om_two", effort="ultra"), 20)
    second = store.claim()
    assert second["reuse_from"] == first["message_id"]
    calls = []
    async def snapshot(*_):
        calls.append(True)
        if changed == "unavailable":
            raise TimeoutError()
        if changed in ("base", "head"):
            pull[changed]["sha"] = "c" * 40
        if changed == "state":
            pull["state"] = "closed"
        return pull, []
    monkeypatch.setattr(cnb, "snapshot", snapshot)
    reused = asyncio.run(Service(config, store=store).reuse_recent(second))
    assert calls and reused == (changed is None)
    if reused:
        notice = store.db.execute("SELECT body FROM outbox WHERE message_id='om_two' AND stage='reused'").fetchone()[0]
        assert "推理强度：high" in notice and "ultra" not in notice
        assert store.db.execute("SELECT job_id FROM requests WHERE message_id='om_two'").fetchone()[0] == "om_one"
        assert store.db.execute("SELECT state FROM jobs WHERE message_id='om_two'").fetchone()[0] == "merged"
        assert store.query_job()["message_id"] == "om_one"
        assert store.db.execute("SELECT count(*) FROM publications").fetchone()[0] == 1
        pub = store.next_publication()
        store.publication_done(pub, {"comment": "posted"}, "已发布")
        assert store.db.execute("SELECT count(*) FROM outbox WHERE stage='publication'").fetchone()[0] == 2
    else:
        store.fresh_review(second)
        assert second["reuse_from"] is None
        assert "推理强度：ultra" in store.db.execute("SELECT body FROM outbox WHERE message_id='om_two' AND stage='started'").fetchone()[0]


def test_completed_after_window_needs_new_review(config):
    store = Store(config.data_dir / "queue.sqlite3")
    store.enqueue(request(), 20)
    first = store.claim()
    finish(config, store, first)
    with store.db:
        store.db.execute("UPDATE jobs SET created=?", (time.time() - 61,))
    store.enqueue(request("om_two"), 20)
    assert store.claim()["reuse_from"] is None


def test_late_join_after_publication_gets_receipt_without_second_write(config, monkeypatch):
    store = Store(config.data_dir / "queue.sqlite3")
    store.enqueue(request(), 20)
    first = store.claim()
    pull = finish(config, store, first)
    store.publication_done(store.next_publication(), {"comment": "posted"}, "已发布")
    store.enqueue(request("om_two"), 20)
    second = store.claim()
    async def snapshot(*_):
        return pull, []
    monkeypatch.setattr(cnb, "snapshot", snapshot)
    assert asyncio.run(Service(config, store=store).reuse_recent(second))
    assert store.next_publication() is None
    assert {row[0] for row in store.db.execute("SELECT stage FROM outbox WHERE message_id='om_two'")} >= {"result", "report", "publication"}
    store.db.close()
    store = Store(config.data_dir / "queue.sqlite3")
    assert store.db.execute("SELECT job_id FROM requests WHERE message_id='om_two'").fetchone()[0] == "om_one"
    assert not store.enqueue(request("om_two"), 20)


def test_workers_overlap_different_prs_and_respect_limit_with_failure_isolation(config):
    async def run():
        entered = {n: asyncio.Event() for n in (1, 2, 3)}
        release = {n: asyncio.Event() for n in (1, 2, 3)}
        calls = []
        class FakeReviewer:
            async def run(self, job):
                n = job["number"]
                calls.append(n)
                entered[n].set()
                await release[n].wait()
                if n == 1:
                    raise ProcessFailure("不变量测试失败")
                return result(), config.data_dir / f"report-{n}.md"
        svc = Service(config, reviewer=FakeReviewer())
        svc.store.enqueue(request(), 20)
        svc.store.enqueue(request("om_two", 2), 20)
        # Run three workers to prove the durable admission limit, not just task count.
        tasks = [asyncio.create_task(svc.worker()) for _ in range(3)]
        try:
            await asyncio.wait_for(asyncio.gather(entered[1].wait(), entered[2].wait()), 2)
            svc.store.enqueue(request("om_same", 1), 20)
            svc.store.enqueue(request("om_three", 3), 20)
            assert svc.store.claim(maximum_running=2) is None
            assert calls == [1, 2] and not entered[3].is_set()
            assert len(svc.health["active_reviews"]) == 2
            answer = query_reply(Query("om_query", "oc_group", "ou_user", "progress"), config, svc.store)
            assert all(f"PR #{n}" in answer for n in (1, 2, 3)) and "合并 2 条" in answer
            release[1].set()
            await asyncio.wait_for(entered[3].wait(), 2)
            assert not release[2].is_set()
            assert {v["number"] for v in svc.health["active_reviews"]} == {2, 3}
            assert svc.store.db.execute("SELECT state FROM jobs WHERE number=1").fetchone()[0] == "failed"
            assert calls == [1, 2, 3]
        finally:
            svc.stop.set()
            for flag in release.values():
                flag.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 3)
        assert svc.health["worker"] == "idle"
        assert svc.store.db.execute("SELECT count(*) FROM jobs WHERE state='completed'").fetchone()[0] == 2
        assert svc.store.db.execute("SELECT count(*) FROM outbox WHERE stage='failure-1'").fetchone()[0] == 2
    asyncio.run(run())


def test_shared_service_gate_still_excludes_standalone_review(config):
    path = config.data_dir / "review.lock"
    with Lock(path, shared=True), Lock(path, shared=True):
        with pytest.raises(ProcessFailure):
            with Lock(path):
                pass
    with Lock(path):
        with pytest.raises(ProcessFailure):
            with Lock(path, shared=True):
                pass


def test_service_runs_two_reviews_but_publishes_each_pr_once(config, monkeypatch):
    config = replace(config, auto_comment=True)
    async def run():
        entered = {n: asyncio.Event() for n in (1, 2)}
        release = asyncio.Event()
        published, sent = [], []
        class Stream:
            def __init__(self, _, on_event, on_health):
                self.on_event, self.on_health = on_event, on_health
            async def consume(self):
                self.on_health("ready")
                for mid, number in (("om_one", 1), ("om_two", 2), ("om_same", 1)):
                    self.on_event({"type": "im.message.receive_v1", "chat_type": "group", "chat_id": config.chat_id,
                                   "sender_type": "user", "sender_id": "ou_" + mid.replace("_", ""), "message_type": "text", "message_id": mid,
                                   "mentions": [{"id": config.bot_open_id}], "content": f"review {request(mid, number).url}"})
                await asyncio.Event().wait()
        class Review:
            def recover_completed(self, _):
                return None
            async def run(self, job):
                entered[job["number"]].set()
                await release.wait()
                return result(), config.data_dir / f"report-{job['number']}.md"
        class Chat:
            async def identity(self):
                return {}
            async def send(self, item):
                sent.append((item["message_id"], item["stage"]))
                return "om_receipt"
        class Publish:
            async def run(self, job):
                published.append(job["number"])
                return {"comment": "posted", "approval": "not_submitted"}
        monkeypatch.setattr("ashen_review_bot.service.EventStream", Stream)
        svc = Service(config, reviewer=Review(), lark=Chat(), publisher=Publish())
        task = asyncio.create_task(svc.run())
        try:
            await asyncio.wait_for(asyncio.gather(entered[1].wait(), entered[2].wait()), 2)
            release.set()
            deadline = time.monotonic() + 3
            while sum(stage == "publication" for _, stage in sent) < 3 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert sorted(published) == [1, 2]
            for mid in ("om_one", "om_two", "om_same"):
                assert (mid, "result") in sent and (mid, "report") in sent and (mid, "publication") in sent
            assert len(sent) == len(set(sent))
        finally:
            release.set()
            svc.stop.set()
            await asyncio.wait_for(task, 3)
    asyncio.run(run())
