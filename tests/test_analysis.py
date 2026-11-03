import asyncio
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import time

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from ashen_review_bot.analysis import Analyst, invocation
from ashen_review_bot.config import Config
from ashen_review_bot.events import AnalysisRequest, Query, parse_event
from ashen_review_bot.handover import claim_idle
from ashen_review_bot.process import ProcessFailure
from ashen_review_bot.progress import query_reply
from ashen_review_bot.query_tools import QueryTools, Redactor, broker, source_path
from ashen_review_bot.service import Service
from ashen_review_bot.store import Store


@pytest.fixture
def config(tmp_path):
    return Config("cli_test", "oc_group", "ou_bot", "example/team/agnes_core", tmp_path / "source", tmp_path)


@pytest.fixture
def socket_config(config):
    root = Path(__file__).parents[1] / "work" / "test-sockets"
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="q-", dir=root) as folder:
        yield replace(config, data_dir=Path(folder))


def message(prompt, mid="om_question", **values):
    return {"type": "im.message.receive_v1", "chat_id": "oc_group", "chat_type": "group",
            "sender_type": "user", "sender_id": "ou_human", "message_type": "text", "message_id": mid,
            "mentions": [{"id": "ou_bot", "key": "@_user_1", "name": "阿审"}], "content": "@_user_1 " + prompt, **values}


@pytest.mark.parametrize("prompt", [
    "帮我分析这个 bug 的进度为什么不更新", "解释当前模型出现幻觉的原因", "review 这个单词是什么意思",
    "帮我查询 https://tenant.example.invalid/wiki/ExampleDocument?table=ExampleResource&view=ExampleView\nPAVO-BUG-0234 这个 bug 是什么问题，如何解决方案",
    "分析 https://cnb.cool/example/team/agnes_core/-/pulls/1273 的背景",
])
def test_prose_reaches_codex_not_local_commands(config, prompt):
    parsed = parse_event(message(prompt, reply_to="om_previous"), config)
    assert isinstance(parsed, AnalysisRequest)
    assert parsed.prompt == prompt and parsed.reply_to == "om_previous"


@pytest.mark.parametrize("effort", ["high", "xhigh", "ultra"])
def test_question_explicit_effort(config, effort):
    parsed = parse_event(message("分析问题 推理强度 " + effort), config)
    assert parsed.reasoning_effort == effort and parsed.prompt == "分析问题"


def test_analysis_queue_dedup_concurrency_and_no_publication(config):
    service = Service(config)
    for n in range(3):
        event = message("帮我分析", f"om_q{n}")
        service.accept(event)
        service.accept(event)
    store = service.store
    first = store.claim_analysis(lambda: {"model": "test", "reasoning_effort": "ultra"}, 2)
    second = store.claim_analysis(lambda: {"model": "test"}, 2)
    assert first["execution"]["reasoning_effort"] == "high"
    assert second and not store.claim_analysis(lambda: {}, 2)
    assert store.db.execute("SELECT count(*) FROM analysis_jobs").fetchone()[0] == 3
    assert store.db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    assert store.db.execute("SELECT count(*) FROM publications").fetchone()[0] == 0
    store.complete_analysis(first, "answer", config.data_dir / "answer.md")
    assert store.claim_analysis(lambda: {}, 2)


def test_reply_context_uses_sent_message_and_same_user_only(config):
    service = Service(config)
    service.accept(message("第一问", "om_first"))
    store = service.store
    parent = store.claim_analysis(lambda: {}, 2)
    store.complete_analysis(parent, "第一答", config.data_dir / "answer.md")
    with store.db:
        store.db.execute("UPDATE outbox SET sent_id='om_botanswer' WHERE stage='analysis-result-001'")
    service.accept(message("继续问", "om_second", reply_to="om_botanswer"))
    child = store.claim_analysis(lambda: {}, 2)
    assert store.analysis_context(child) == [{"question": "第一问", "answer": "第一答"}]
    service.accept(message("另一人", "om_other", reply_to="om_botanswer", sender_id="ou_other"))
    other = store.claim_analysis(lambda: {}, 2)
    assert other["parent_id"] is None and store.analysis_context(other) == []
    assert store.analysis_parent("om_botanswer", "oc_other", "ou_human") is None


def test_followup_waits_for_parent_and_pause(config):
    service = Service(config)
    service.accept(message("第一问", "om_parent"))
    service.accept(message("第二问", "om_child", reply_to="om_parent"))
    store = service.store
    parent = store.claim_analysis(lambda: {}, 2)
    assert store.claim_analysis(lambda: {}, 2) is None
    store.complete_analysis(parent, "answer", config.data_dir / "answer.md")
    store.set("paused", True)
    assert store.claim_analysis(lambda: {}, 2) is None
    store.set("paused", False)
    assert store.claim_analysis(lambda: {}, 2)["message_id"] == "om_child"


def test_long_answer_delivered_fully_once_and_progress_truthful(config):
    service = Service(config)
    service.accept(message("第一问"))
    store = service.store
    job = store.claim_analysis(lambda: {"model": "test"}, 2)
    answer = "测试完整内容" * 2000
    store.complete_analysis(job, answer, config.data_dir / "answer.md")
    store.complete_analysis(job, answer, config.data_dir / "answer.md")
    rows = store.db.execute("SELECT body FROM outbox WHERE stage LIKE 'analysis-result-%' ORDER BY stage").fetchall()
    assert "".join(r[0].split("\n\n", 1)[1] for r in rows) == answer
    query = Query("om_progress", "oc_group", "ou_human", "progress", reply_to=job["message_id"])
    assert "尚未全部确认" in query_reply(query, config, store)
    with store.db:
        store.db.execute("UPDATE outbox SET state='sent'")
    assert "已回复原消息" in query_reply(query, config, store)


@pytest.mark.parametrize("state", ["queued", "running"])
def test_handover_waits_for_analyses(config, state):
    service = Service(config)
    service.accept(message("问题"))
    store = service.store
    store.set("health", {"pid": 123, "listener": "ready", "heartbeat": time.time()})
    with store.db:
        store.db.execute("UPDATE analysis_jobs SET state=?", (state,))
        store.db.execute("UPDATE outbox SET state='sent'")
    assert claim_idle(store, 123) is None
    assert not store.get("stop_requested", False)


@pytest.mark.parametrize("path", ["../outside", "/etc/passwd", ".git/config", "a/../../x", ".env", "a/secret.key", "a/credentials.json", "a:b"])
def test_source_path_rejects_sensitive_or_escaping_paths(path):
    with pytest.raises(ProcessFailure):
        source_path(path)


def test_tool_policy_rejects_writes_and_arbitrary_attachments(config):
    query = QueryTools(config, config.data_dir)
    async def check():
        for name, args in [
            ("query_tool", {"source": "agnes-cnb", "tool": "cnb_approve_pull", "arguments": {}}),
            ("query_tool", {"source": "agnes-jira", "tool": "jira_transition_issue", "arguments": {}}),
            ("shell", {"command": "rm -rf /"}),
            ("feishu_image", {"base_token": "base", "table_id": "tbl", "record_id": "rec", "file_token": "token"}),
            ("feishu_document", {"url": "https://evil.example/wiki/xxx"}),
        ]:
            result = await query.call(name, args)
            assert result.isError
    asyncio.run(check())


def test_readonly_stdio_broker_roundtrip(socket_config):
    config = socket_config
    async def check():
        query = QueryTools(config, config.data_dir)
        socket = config.data_dir / "m.sock"
        bridge = Path(__file__).parents[1] / "src/ashen_review_bot/query_bridge.py"
        async with broker(query, socket):
            params = StdioServerParameters(command=sys.executable, args=[str(bridge), str(socket)])
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    definitions = (await session.list_tools()).tools
                    assert all(t.annotations.readOnlyHint for t in definitions)
                    result = await session.call_tool("query_tool", {"source": "agnes-cnb", "tool": "cnb_create_pull_comment", "arguments": {}})
                    assert result.isError and "只读" in result.content[0].text
        assert not socket.exists()
    asyncio.run(check())


def test_codex_query_does_not_inherit_terminal_or_secret_env(config, monkeypatch):
    from ashen_review_bot.review import isolated_env
    monkeypatch.setenv("SXDEVOPS_TOKEN", "secret-value-should-never-leak")
    args = invocation(replace(config, codex_bin=sys.executable), config.data_dir, config.data_dir / "q.sock", {"model": "test", "reasoning_effort": "high"})
    assert "--ignore-user-config" in args and "--ephemeral" in args
    assert "features.shell_tool=false" in args and "features.apps=false" in args
    assert "SXDEVOPS_TOKEN" not in isolated_env(config.data_dir)
    assert "secret-value-should-never-leak" not in Redactor().clean("value: secret-value-should-never-leak")


def test_runner_requires_completed_turn_and_recovers_only_verified_answer(socket_config, monkeypatch):
    from ashen_review_bot import analysis
    async def run_command(argv, **kwargs):
        output = Path(argv[argv.index("-o") + 1])
        output.write_text("有证据的回答")
        return json.dumps({"type": "turn.completed"})
    monkeypatch.setattr(analysis, "command", run_command)
    config = replace(socket_config, codex_bin=sys.executable)
    analyst = Analyst(config)
    job = {"message_id": "om_test", "attempts": 1, "prompt": "测试", "execution": {"model": "test", "reasoning_effort": "high"}}
    answer, report = asyncio.run(analyst.run(job))
    assert analyst.recover_completed(job) == (answer, report)
    report.write_text("partial")
    assert analyst.recover_completed(job) is None


def test_analysis_failure_does_not_stop_other_queue_jobs(config):
    class FakeAnalyst:
        async def run(self, job, context):
            if job["prompt"] == "fail":
                raise ProcessFailure("没有权限")
            service.stop.set()
            return "success", config.data_dir / "answer.md"
    service = Service(config, analyst=FakeAnalyst())
    service.accept(message("fail", "om_fail"))
    service.accept(message("success", "om_success"))
    asyncio.run(service.analysis_worker())
    assert [row[0] for row in service.store.db.execute("SELECT state FROM analysis_jobs ORDER BY created")] == ["failed", "completed"]
    assert service.store.db.execute("SELECT count(*) FROM publications").fetchone()[0] == 0


def test_feishu_ndjson_manifest_and_attachment_coordinates(config, monkeypatch):
    from ashen_review_bot import query_tools
    calls = []
    async def exported(argv, **kwargs):
        calls.append(argv)
        output = Path(kwargs["cwd"]) / argv[argv.index("--output") + 1]
        output.write_text(json.dumps({"record_id": "rec123", "编号": "PAVO-BUG-0234", "附件": [{"file_token": "file123"}]}))
        return json.dumps({"manifest_version": "v1", "format": "ndjson", "records_count": 1, "has_more": False, "record_file": str(output)})
    monkeypatch.setattr(query_tools, "command", exported)
    tools = QueryTools(config, config.data_dir)
    args = {"base_token": "base123", "table_id": "tbl123", "view_id": "view123", "keyword": "$(touch unwanted)", "search_fields": ["编号"], "fields": ["编号", "附件"]}
    result = asyncio.run(tools.call("feishu_records", args))
    data = json.loads(result[0].text)
    assert data["records"][0]["编号"] == "PAVO-BUG-0234"
    assert data["manifest"]["has_more"] is False and "record_file" not in data["manifest"]
    assert ("base123", "tbl123", "rec123", "file123") in tools.attachments
    assert "$(touch unwanted)" in calls[0] and not (config.data_dir / "unwanted").exists()
    assert calls[0][-2:] == ["--as", "user"]


def test_incomplete_turn_file_is_never_reported_completed(socket_config, monkeypatch):
    from ashen_review_bot import analysis
    async def interrupted(argv, **kwargs):
        Path(argv[argv.index("-o") + 1]).write_text("partial answer")
        return json.dumps({"type": "turn.failed"})
    monkeypatch.setattr(analysis, "command", interrupted)
    analyst = Analyst(replace(socket_config, codex_bin=sys.executable))
    job = {"message_id": "om_incomplete", "attempts": 1, "prompt": "问题", "execution": {"model": "test"}}
    with pytest.raises(ProcessFailure, match="未确认"):
        asyncio.run(analyst.run(job))
    assert analyst.recover_completed(job) is None


@pytest.mark.parametrize('suffix', ['，ultra', ',ultra', ' ，ultra', '；ULTRA。', '; ultra!', '：ultra', '\nultra', '，推理强度：ultra。', ',effort=ULTRA!'])
def test_question_punctuation_effort_reaches_actual_execution(config, suffix):
    prompt='https://cnb.cool/example/team/agnes_core/-/pulls/1311 这个pr是什么问题，怎么彻底解决 给个方案'
    service=Service(config)
    service.accept(message(prompt + suffix))
    row=service.store.db.execute('SELECT prompt,requested_effort FROM analysis_jobs').fetchone()
    assert row['prompt'] == prompt and row['requested_effort'] == 'ultra'
    queued=service.store.db.execute("SELECT body FROM outbox WHERE stage='analysis-queued'").fetchone()[0]
    assert '计划推理强度：ultra' in queued
    job=service.store.claim_analysis(lambda: {'model':'test','reasoning_effort':'high'},2)
    assert job['execution']['reasoning_effort'] == 'ultra'
    args=invocation(replace(config,codex_bin=sys.executable),config.data_dir,config.data_dir/'q.sock',job['execution'])
    assert 'model_reasoning_effort="ultra"' in args


@pytest.mark.parametrize('prompt', ['解释 ultra 这个参数有什么区别', '如何使用ultra', 'https://example.test/ultra', 'high 和 ultra 的区别是什么'])
def test_effort_words_in_question_are_not_settings(config, prompt):
    parsed=parse_event(message(prompt),config)
    assert isinstance(parsed,AnalysisRequest)
    assert parsed.prompt == prompt and parsed.reasoning_effort is None


def test_invalid_explicit_punctuation_effort_is_rejected(config):
    from ashen_review_bot.events import InvalidRequest
    assert isinstance(parse_event(message('分析这个问题，推理强度：medium。'),config),InvalidRequest)


def test_explicit_analysis_rerun_preserves_old_reply_and_uses_new_effort(config):
    service=Service(config)
    service.accept(message('分析问题'))
    store=service.store
    old=store.claim_analysis(lambda: {'model':'test'},2)
    with pytest.raises(ValueError,match='先确认停止'):
        store.restart_analysis(old['message_id'],'ultra')
    store.complete_analysis(old,'high 的回答',config.data_dir/'old.md')
    store.restart_analysis(old['message_id'],'ultra','分析问题')
    new=store.claim_analysis(lambda: {'model':'test'},2)
    assert new['attempts']==2 and new['execution']['reasoning_effort']=='ultra'
    store.fail_analysis(old,'旧尝试迟到的错误')
    store.complete_analysis(old,'旧尝试迟到的回答',config.data_dir/'old.md')
    assert store.db.execute('SELECT state FROM analysis_jobs').fetchone()[0]=='running'
    store.complete_analysis(new,'ultra 的回答',config.data_dir/'new.md')
    replies={r['stage']:r['body'] for r in store.db.execute('SELECT stage,body FROM outbox')}
    assert 'high 的回答' in replies['analysis-result-001']
    assert '推理强度：high' in replies['analysis-result-001']
    assert 'ultra 的回答' in replies['analysis-result-001-attempt-2']
    assert '推理强度：ultra' in replies['analysis-started-attempt-2']
    assert '推理强度：ultra' in replies['analysis-result-001-attempt-2']
    assert not any('迟到' in body for body in replies.values())
