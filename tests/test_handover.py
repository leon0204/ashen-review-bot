import time

import pytest

from ashen_review_bot.events import Request
from ashen_review_bot.handover import claim_idle
from ashen_review_bot.process import ProcessFailure
from ashen_review_bot.store import Store


def setup_store(tmp_path):
    store = Store(tmp_path / "queue.sqlite3")
    store.set("health", {"pid": 123, "listener": "ready", "heartbeat": time.time()})
    return store


@pytest.mark.parametrize("state", ["running", "queued"])
def test_handover_never_stops_active_or_retrying_review(tmp_path, state):
    store = setup_store(tmp_path)
    store.enqueue(Request("om_1", "oc_g", "ou_u", "https://cnb.cool/a/b/-/pulls/1", 1), 20)
    with store.db:
        store.db.execute("UPDATE jobs SET state=?", (state,))
        store.db.execute("UPDATE outbox SET state='sent'")
    assert claim_idle(store, 123) is None
    assert store.get("stop_requested", False) is False
    assert store.get("paused", False) is False


def test_handover_drains_group_replies_before_stop(tmp_path):
    store = setup_store(tmp_path)
    store.answer_query("om_1", "reply")
    assert claim_idle(store, 123) is None
    assert store.get("stop_requested", False) is False
    with store.db:
        store.db.execute("UPDATE outbox SET state='sent'")
    assert claim_idle(store, 123) == {"prior_pause": False}
    assert store.get("stop_requested") and store.get("paused")


@pytest.mark.parametrize("state", ["pending", "running"])
def test_handover_waits_for_cnb_publication(tmp_path, state):
    store = setup_store(tmp_path)
    with store.db:
        store.db.execute("INSERT INTO publications(message_id,state,updated) VALUES ('om_1',?,?)", (state, time.time()))
    assert claim_idle(store, 123) is None
    assert not store.get("stop_requested", False)


@pytest.mark.parametrize("change", [{"pid": 456}, {"listener": "stopped"}, {"heartbeat": 0}])
def test_handover_cancels_when_service_changed(tmp_path, change):
    store = setup_store(tmp_path)
    store.set("health", {**store.get("health"), **change})
    with pytest.raises(ProcessFailure):
        claim_idle(store, 123)
    assert store.get("stop_requested", False) is False
