import asyncio
from dataclasses import replace
import json

import pytest

from ashen_review_bot.config import Config
from ashen_review_bot.events import AnalysisRequest, InvalidRequest, parse_event
from ashen_review_bot.lark import Lark
from ashen_review_bot.process import ProcessFailure
from ashen_review_bot.service import Service
from ashen_review_bot.store import Store

URL = "https://cnb.cool/example/team/agnes_core/-/pulls/1510"


@pytest.fixture
def config(tmp_path):
    return Config("cli_test", "oc_group", "ou_bot", "example/team/agnes_core",
                  tmp_path / "source", tmp_path, private_user_id="ou_owner")


def dm(content="分析这个问题", **updates):
    return {"type": "im.message.receive_v1", "chat_type": "p2p", "chat_id": "oc_private",
            "sender_type": "user", "sender_id": "ou_owner", "message_type": "text",
            "message_id": "om_private", "content": content, **updates}


def test_owner_private_message_needs_no_mention(config):
    req = parse_event(dm(), config)
    assert isinstance(req, AnalysisRequest)
    assert req.chat_id == "oc_private" and req.sender_id == "ou_owner"
    assert parse_event(dm(), replace(config, private_user_id="")) is None


@pytest.mark.parametrize("change", [{"sender_id": "ou_other", "sender_name": "管理员"},
    {"sender_type": "bot"}, {"sender_id": "ou_bot"}, {"chat_id": "oc_group"},
    {"chat_id": None}, {"chat_type": "group"}, {"chat_type": "unknown"}])
def test_private_scope_cannot_be_forged(config, change):
    assert parse_event(dm(**change), config) is None


@pytest.mark.parametrize("word", ["pass", "LGTM", "确认通过"])
def test_private_manual_approval_remains_disabled(config, word):
    assert isinstance(parse_event(dm(f"{URL} {word}"), config), InvalidRequest)
    svc = Service(replace(config, manual_approval_enabled=True))
    svc.accept(dm(f"{URL} {word}"))
    assert svc.store.db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0


def test_private_reply_route_persists_and_conflicts_are_rejected(config):
    svc = Service(config)
    svc.accept(dm("你好"))
    svc.accept(dm("分析问题", chat_id="oc_different"))
    assert svc.store.db.execute("SELECT count(*) FROM analysis_jobs").fetchone()[0] == 0
    svc.store.db.close()
    store = Store(config.data_dir / "queue.sqlite3")
    item = store.next_delivery(5)
    assert (item["chat_id"], item["sender_id"], item["chat_type"]) == ("oc_private", "ou_owner", "p2p")
    assert "不需要 @" in item["body"]
    assert store.next_delivery(5) is None


def test_private_effort_progress_and_requests_are_isolated(config):
    svc = Service(config)
    group = {"chat_type": "group", "chat_id": "oc_group", "mentions": [{"id": "ou_bot"}]}
    svc.accept(dm("设置推理强度 ultra"))
    svc.accept(dm(f"review {URL}", message_id="om_group", **group))
    svc.accept(dm("查询进度", message_id="om_progress"))
    answer = svc.store.db.execute("SELECT body FROM outbox WHERE message_id='om_progress'").fetchone()[0]
    assert "当前没有审查任务" in answer and "1510" not in answer
    svc.accept(dm(f"review {URL}", message_id="om_review"))
    jobs = {r["chat_id"]: r["requested_effort"] for r in svc.store.db.execute("SELECT * FROM jobs")}
    assert jobs == {"oc_group": "high", "oc_private": "ultra"}


def test_private_sender_checks_authorization_before_sending_and_exact_reply_chat(config, monkeypatch):
    svc = Service(config)
    svc.accept(dm("帮助"))
    item = svc.store.next_delivery(5)
    calls = []
    async def fake(argv, **kwargs):
        calls.append(argv)
        return json.dumps({"ok": True, "identity": "bot", "data": {"chat_id": "oc_private", "message_id": "om_answer"}})
    monkeypatch.setattr("ashen_review_bot.lark.command", fake)
    assert asyncio.run(Lark(config).send(item)) == "om_answer"
    assert item["message_id"] in calls[0]
    with pytest.raises(ProcessFailure):
        asyncio.run(Lark(replace(config, private_user_id="ou_other")).send(item))
    assert len(calls) == 1
    async def wrong_chat(*args, **kwargs):
        return json.dumps({"ok": True, "identity": "bot", "data": {"chat_id": "oc_group", "message_id": "om_answer"}})
    monkeypatch.setattr("ashen_review_bot.lark.command", wrong_chat)
    with pytest.raises(ProcessFailure, match="回复目标"):
        asyncio.run(Lark(config).send(item))


def test_private_allowlist_grants_and_revokes_without_reloading_config(config):
    path = config.data_dir / 'private-users.json'
    new = dm(sender_id='ou_second', chat_id='oc_second')
    assert parse_event(new, config) is None
    path.write_text(json.dumps([{'name':'授权同事', 'open_id':'ou_second'}]))
    assert isinstance(parse_event(new, config), AnalysisRequest)
    assert isinstance(parse_event({**new, 'content':f'{URL} pass'}, config), InvalidRequest)
    assert isinstance(parse_event(dm(), config), AnalysisRequest)
    path.write_text('[]')
    assert parse_event(new, config) is None


@pytest.mark.parametrize('content', ['not json', '{}', '[{"name":"同事","open_id":"ou_bot"}]',
                                     '[{"name":"同事","open_id":"*"}]'])
def test_bad_private_allowlist_never_opens_access(config, content):
    (config.data_dir / 'private-users.json').write_text(content)
    assert parse_event(dm(sender_id='ou_second'), config) is None
    assert config.private_user_allowed('ou_owner')


def test_additional_private_user_receives_only_own_conversation(config, monkeypatch):
    (config.data_dir / 'private-users.json').write_text(json.dumps([{'name':'同事', 'open_id':'ou_second'}]))
    svc = Service(config)
    svc.accept(dm('你好', sender_id='ou_second', chat_id='oc_second'))
    item = svc.store.next_delivery(5)
    assert (item['chat_id'], item['sender_id']) == ('oc_second', 'ou_second')
    async def fake(*args, **kwargs):
        return json.dumps({'ok':True,'identity':'bot','data':{'chat_id':'oc_second','message_id':'om_answer'}})
    monkeypatch.setattr('ashen_review_bot.lark.command', fake)
    assert asyncio.run(Lark(config).send(item)) == 'om_answer'
    (config.data_dir / 'private-users.json').write_text('[]')
    with pytest.raises(ProcessFailure, match='未获授权'):
        asyncio.run(Lark(config).send(item))
