from dataclasses import replace

import pytest

from ashen_review_bot.config import Config
from ashen_review_bot.conversation import conversation_reply
from ashen_review_bot.events import AnalysisRequest, EFFORT_HELP, InvalidRequest, Query, Request, parse_event
from ashen_review_bot.service import Service


URL = "https://cnb.cool/example/team/agnes_core/-/pulls/1273"


@pytest.fixture
def config(tmp_path):
    return Config("cli_test", "oc_group", "ou_bot", "example/team/agnes_core", tmp_path / "source", tmp_path)


def event(content, **updates):
    return {"type": "im.message.receive_v1", "chat_type": "group", "chat_id": "oc_group",
            "sender_type": "user", "sender_id": "ou_human", "message_type": "text", "message_id": "om_chat",
            "mentions": [{"id": "ou_bot", "name": "阿审", "key": "@_user_1"}],
            "content": content, **updates}


@pytest.mark.parametrize("content,kind", [
    ("@阿审 hi", "greeting"), ("@_user_1 Hello! 👋", "greeting"),
    ("@阿审 你好呀！", "greeting"), ("@阿审 在吗？", "greeting"),
    ("@阿审 帮助", "help"), ("@阿审 你能干啥？", "help"),
    ("@阿审 你好，你能做什么？", "help"), ("@阿审 怎么用", "help"),
    ("@阿审 HELP", "help"), ("@阿审 怎么 review？", "help"),
])
def test_greetings_and_help_use_query_path(config, content, kind):
    query = parse_event(event(content, message_type="post"), config)
    assert isinstance(query, Query)
    assert query.kind == kind and query.number is None


@pytest.mark.parametrize("change", [
    {"chat_id": "oc_other"}, {"chat_type": "p2p"}, {"sender_type": "bot"},
    {"sender_id": "ou_bot"}, {"mentions": []},
    {"mentions": [{"id": "ou_other", "name": "阿审"}]},
])
@pytest.mark.parametrize("content", ["@阿审 hi", "@阿审 帮助", f"@阿审 reiview {URL}"])
def test_new_intents_require_verified_group_and_mention(config, content, change):
    assert parse_event(event(content, **change), config) is None


@pytest.mark.parametrize("word", ["reiview", "reveiw", "reivew", "REVIWE"])
def test_typo_keeps_validated_pr_and_explicit_effort(config, word):
    request = parse_event(event(f"@阿审 hi 帮我 {word} {URL} ultra"), config)
    assert isinstance(request, Request)
    assert (request.url, request.number, request.reasoning_effort) == (URL, 1273, "ultra")


@pytest.mark.parametrize("word", ["review", "reiview", "审查"])
def test_missing_link_prompts_without_job_and_deduplicates(config, word):
    svc = Service(config)
    message = event(f"@阿审 {word}")
    svc.accept(message)
    svc.accept(message)
    assert svc.store.db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    replies = svc.store.db.execute("SELECT body FROM outbox").fetchall()
    assert len(replies) == 1 and "完整 PR 链接" in replies[0][0]


@pytest.mark.parametrize("content", [
    f"@阿审 reiview {URL} 推理强度 low", "@阿审 reiview 推理强度 low",
    f"@阿审 hi reiview {URL} high ultra",
])
def test_typo_does_not_bypass_invalid_effort(config, content):
    parsed = parse_event(event(content), config)
    assert isinstance(parsed, InvalidRequest) and parsed.reason == EFFORT_HELP


@pytest.mark.parametrize("content", [
    "@阿审 hi reiview https://cnb.cool/other/repo/-/pulls/1",
    f"@阿审 reiview {URL} {URL.replace('1273', '1274')}", f"@阿审 reiview {URL}#diff",
])
def test_conversation_does_not_broaden_review_scope(config, content):
    assert isinstance(parse_event(event(content), config), InvalidRequest)


@pytest.mark.parametrize("content", [
    f"@阿审 hi {URL}", f"@阿审 帮助 {URL}?token=x", f"@阿审 preview {URL}",
    f"@阿审 reviewer {URL}", "@阿审 https://example.com/reiview", "@阿审 highlight", "@阿审 今天天气怎样",
])
def test_non_review_text_enters_readonly_analysis(config, content):
    assert isinstance(parse_event(event(content), config), AnalysisRequest)


@pytest.mark.parametrize("text,kind", [("查询进度", "progress"), ("当前模型", "model")])
def test_existing_queries_take_precedence_over_greeting_and_typo(config, text, kind):
    parsed = parse_event(event(f"@阿审 hi reiview {text} {URL}"), config)
    assert isinstance(parsed, Query) and parsed.kind == kind and parsed.number == 1273


def test_typo_joins_same_pr_and_keeps_original_effort(config):
    svc = Service(config)
    svc.accept(event(f"@阿审 review {URL} xhigh", message_id="om_first"))
    svc.accept(event(f"@阿审 reiview {URL} ultra", sender_id="ou_second"))
    jobs = svc.store.db.execute("SELECT requested_effort FROM jobs").fetchall()
    assert len(jobs) == 1 and jobs[0][0] == "xhigh"
    assert svc.store.db.execute("SELECT count(*) FROM requests").fetchone()[0] == 2
    reply = svc.store.db.execute("SELECT body FROM outbox WHERE message_id='om_chat'").fetchone()[0]
    assert "xhigh" in reply and "ultra" not in reply


def test_conversation_during_reviews_is_local_and_durable(config, monkeypatch):
    from ashen_review_bot import progress

    def unexpected(*args, **kwargs):
        pytest.fail("greetings/help must not read model or review progress")

    monkeypatch.setattr(progress, "configured_model", unexpected)
    svc = Service(config)
    for number in (1273, 1275):
        svc.accept(event(f"@阿审 review {URL.replace('1273', str(number))}", message_id=f"om_pr{number}"))
        svc.store.claim(lambda: {"model": "test", "reasoning_effort": "high"})
    before = [tuple(row) for row in svc.store.db.execute("SELECT * FROM jobs")]
    for word in ("hi", "帮助"):
        message = event(f"@阿审 {word}", message_id="om_hi" if word == "hi" else "om_help")
        svc.accept(message)
        svc.store.db.close()
        svc = Service(config)
        svc.accept(message)
    assert [tuple(row) for row in svc.store.db.execute("SELECT * FROM jobs")] == before
    replies = svc.store.db.execute("SELECT body FROM outbox WHERE stage='query'").fetchall()
    assert len(replies) == 2
    assert "嗨，我是阿审" in replies[0][0] and "1. 审查 PR" in replies[1][0]
    assert all("PR #1273" not in row[0] and "PR #1275" not in row[0] for row in replies)
    assert svc.store.db.execute("SELECT count(*) FROM publications").fetchone()[0] == 0


def test_help_describes_enabled_capabilities_without_claiming_published_results(config):
    basic = conversation_reply("help", config)
    assert "完整报告回复到群里" in basic
    assert "评论到对应 PR" not in basic and "自动完成通过评审" not in basic and "提醒提交者" not in basic
    enabled = conversation_reply("help", replace(config, auto_comment=True, auto_approve=True, notify_risk_authors=True))
    for expected in ("high、xhigh 或 ultra", "评论到对应 PR", "建议合入", "PR 版本仍一致", "评论确认成功", "已确认身份", "不会自动合并"):
        assert expected in enabled
