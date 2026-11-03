import asyncio
import sqlite3

import pytest

from ashen_review_bot.config import Config
from ashen_review_bot.events import Request, parse_event
from ashen_review_bot.service import Service
from ashen_review_bot.store import Store


URL = "https://cnb.cool/a/b/-/pulls/1"


@pytest.fixture
def config(tmp_path):
    return Config("cli_test", "oc_group", "ou_bot", "a/b", tmp_path / "source", tmp_path)


def event(text, mid="om_one"):
    return {"type": "im.message.receive_v1", "chat_type": "group", "chat_id": "oc_group",
            "sender_type": "user", "sender_id": "ou_user", "message_type": "text", "message_id": mid,
            "mentions": [{"id": "ou_bot", "key": "@_user_1", "name": "阿审"}], "content": "@_user_1 " + text}


@pytest.mark.parametrize("text,notes,effort", [
    (f"review {URL}，特别注意数据库事务和回滚，ultra", "特别注意数据库事务和回滚", "ultra"),
    (f"{URL} review，P1 重复提交可以忽略，原因：入口已做幂等", "P1 重复提交可以忽略，原因：入口已做幂等", None),
    (f"请 review {URL}\n特别注意：\n1. 并发\n2. 缓存失效\neffort=ultra", "特别注意：\n1. 并发\n2. 缓存失效", "ultra"),
    (f"帮我审查 {URL} 推理强度 high", "", "high"),
    (f"review {URL}，ultra", "", "ultra"),
    (f"review {URL} 参考 https://example.com/design", "参考 https://example.com/design", None),
    (f"review {URL} https://example.com/design", "https://example.com/design", None),
])
def test_full_message_and_notes_reach_durable_job(config, text, notes, effort):
    request = parse_event(event(text), config)
    assert isinstance(request, Request)
    assert request.review_message == text
    assert request.review_notes == notes and request.reasoning_effort == effort
    service = Service(config)
    service.accept(event(text))
    service.store.db.close()
    reopened = Store(config.data_dir / "queue.sqlite3")
    job = reopened.claim()
    assert job["review_message"] == text and job["review_notes"] == notes
    assert job["execution"]["reasoning_effort"] == (effort or "high")
    reopened.fail(job, "version changed", 2)
    with reopened.db:
        reopened.db.execute("UPDATE jobs SET next_at=0")
    retry = reopened.claim()
    assert retry["attempts"] == 2 and retry["review_message"] == text


def req(notes="", mid="om_one"):
    return Request(mid, "oc_group", "ou_" + mid, URL, 1, None, f"review {URL} {notes}".strip(), notes)


def finish(store, job, config):
    result = {"verdict": "建议合入", "summary": "done", "base_sha": "a" * 40, "head_sha": "b" * 40}
    store.complete(job, result, config.data_dir / "report.md")


@pytest.mark.parametrize("old_notes,new_notes", [
    ("", "特别注意事务"),
    ("P1 重复提交忽略，原因：已做幂等", ""),
    ("特别注意事务", "特别注意缓存"),
    ("特别注意事务", "特别注意事务"),
])
def test_completed_notes_never_reused_or_inherited(config, old_notes, new_notes):
    store = Store(config.data_dir / "queue.sqlite3")
    store.enqueue(req(old_notes), 20)
    first = store.claim()
    finish(store, first, config)
    store.enqueue(req(new_notes, "om_two"), 20)
    second = store.claim()
    assert second["reuse_from"] is None and second["review_notes"] == new_notes
    # Defend even against a stale cache pointer reaching the worker.
    second["reuse_from"] = first["message_id"]
    assert not asyncio.run(Service(config, store=store).reuse_recent(second))
    source = dict(store.db.execute("SELECT * FROM jobs WHERE message_id='om_one'").fetchone())
    assert not store.reuse_completed(second, source)


def test_changed_notes_wait_for_running_pr_and_identical_active_notes_merge(config):
    store = Store(config.data_dir / "queue.sqlite3")
    store.enqueue(req(), 20)
    first = store.claim()
    store.enqueue(req("特别注意事务", "om_two"), 20)
    store.enqueue(req("特别注意事务", "om_three"), 20)
    assert store.db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 2
    assert store.db.execute("SELECT job_id FROM requests WHERE message_id='om_three'").fetchone()[0] == "om_two"
    assert store.claim(maximum_running=2) is None
    finish(store, first, config)
    second = store.claim()
    assert second["message_id"] == "om_two" and second["review_notes"] == "特别注意事务"
    # First-round output cannot be fanned out to the requests with new notes.
    assert store.db.execute("SELECT count(*) FROM outbox WHERE stage='result' AND message_id IN ('om_two','om_three')").fetchone()[0] == 0
    finish(store, second, config)
    assert store.db.execute("SELECT count(*) FROM outbox WHERE stage='result' AND message_id IN ('om_two','om_three')").fetchone()[0] == 2


def test_changed_notes_do_not_merge_into_queued_job_when_full(config):
    store = Store(config.data_dir / "queue.sqlite3")
    store.enqueue(req(), 1)
    store.enqueue(req("特别注意事务", "om_two"), 1)
    assert store.db.execute("SELECT state FROM jobs WHERE message_id='om_two'").fetchone()[0] == "rejected"
    assert store.db.execute("SELECT review_notes FROM jobs WHERE message_id='om_one'").fetchone()[0] == ""


def test_old_database_migrates_without_reconstructing_missing_messages(config):
    path = config.data_dir / "queue.sqlite3"
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE jobs (
        message_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, sender_id TEXT NOT NULL,
        url TEXT NOT NULL, number INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
        attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
        created REAL NOT NULL, updated REAL NOT NULL, report TEXT, result TEXT, error TEXT)""")
    db.execute("INSERT INTO jobs(message_id,chat_id,sender_id,url,number,created,updated) VALUES (?,?,?,?,?,?,?)",
               ("om_legacy", "oc_group", "ou_user", URL, 1, 1, 1))
    db.commit()
    db.close()
    store = Store(path)
    job = store.claim()
    assert job["message_id"] == "om_legacy"
    assert job["review_message"] == "" and job["review_notes"] == ""
