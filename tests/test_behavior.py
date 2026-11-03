import asyncio
from dataclasses import replace
import json
from pathlib import Path
import time

import pytest

from ashen_review_bot.config import Config
from ashen_review_bot.events import parse_event, parse_url
from ashen_review_bot.process import ProcessFailure, command
from ashen_review_bot.service import EventStream, Lock, Service
from ashen_review_bot.store import Store, delivery_key

URL = "https://cnb.cool/example/team/agnes_core/-/pulls/1131"


@pytest.fixture
def config(tmp_path):
    return Config("cli_test", "oc_group", "ou_bot", "example/team/agnes_core", tmp_path / "source", tmp_path)


def event(**updates):
    return {"type": "im.message.receive_v1", "chat_type": "group", "chat_id": "oc_group",
            "sender_type": "user", "sender_id": "ou_human", "message_type": "text", "message_id": "om_123",
            "event_id": "delivery1", "mentions": [{"id": "ou_bot", "name": "阿审", "key": "@_user_1"}],
            "content": f"@阿审 请 review {URL}", **updates}


@pytest.mark.parametrize("change", [
    {"chat_id": "oc_other"}, {"chat_type": "p2p"}, {"sender_type": "bot"},
    {"sender_id": "ou_bot"}, {"mentions": []}, {"mentions": [{"id": "ou_other", "name": "阿审"}]},
    {"message_type": "interactive"}, {"message_id": None},
    {"type": "other"}, {"mentions": "ou_bot"}, {"content": {"text": "review"}},
])
def test_reject_untrusted_event(config, change):
    assert parse_event(event(**change), config) is None


def test_parse_flat_event_preserves_shell_text_as_request_data(config):
    request = parse_event(event(content=f"@阿审 审查 {URL} $(touch /tmp/pwned)"), config)
    assert request.number == 1131
    assert request.url == URL
    assert not hasattr(request, "content")
    assert request.review_message == f"审查 {URL} $(touch /tmp/pwned)"
    assert request.review_notes == "$(touch /tmp/pwned)"


@pytest.mark.parametrize("url", [URL + "?token=x", URL + "#diff", URL.replace("https:", "http:"),
                                 URL.replace("cnb.cool", "user@cnb.cool"), URL.replace("1131", "0"), URL + "/evil"])
def test_url_validation(config, url):
    with pytest.raises(ValueError):
        parse_url(url, config.allowed_repo)


def test_message_id_dedup_is_durable(config):
    path = config.data_dir / "test.sqlite"
    store = Store(path)
    assert store.enqueue(parse_event(event(), config), 20)
    store.db.close()
    store = Store(path)
    assert not store.enqueue(parse_event(event(event_id="different-delivery"), config), 20)
    assert store.db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
    assert store.db.execute("SELECT count(*) FROM outbox").fetchone()[0] == 1


def test_queue_bound_and_persistent_rejection(config):
    store = Store(config.data_dir / "test.sqlite")
    store.enqueue(parse_event(event(), config), 1)
    store.enqueue(parse_event(event(message_id="om_456", content=f"review {URL.replace('1131', '1132')}"), config), 1)
    assert store.db.execute("SELECT state FROM jobs WHERE message_id='om_456'").fetchone()[0] == "rejected"


def test_recovery_and_completed_job_never_reruns(config):
    store = Store(config.data_dir / "test.sqlite")
    store.enqueue(parse_event(event(), config), 20)
    job = store.claim()
    store.complete(job, {"verdict": "建议合入", "summary": "test", "base_sha": "a"*40, "head_sha": "b"*40}, config.data_dir / "report.md")
    store.recover(2)
    assert store.claim() is None
    assert store.db.execute("SELECT state FROM jobs").fetchone()[0] == "completed"
    assert store.db.execute("SELECT count(*) FROM outbox WHERE stage='report'").fetchone()[0] == 1


def test_interrupted_review_has_bounded_retries(config):
    store = Store(config.data_dir / "test.sqlite")
    store.enqueue(parse_event(event(), config), 20)
    store.claim()
    store.recover(2)
    store.db.execute("UPDATE jobs SET next_at=0")
    store.db.commit()
    job = store.claim()
    assert job["attempts"] == 2
    store.recover(2)
    assert store.claim() is None
    assert store.db.execute("SELECT state FROM jobs").fetchone()[0] == "failed"


def test_outbox_crash_window_and_one_hour_expiry(config):
    store = Store(config.data_dir / "test.sqlite")
    store.enqueue(parse_event(event(), config), 20)
    first = store.next_delivery(5)
    store.recover(2)
    again = store.next_delivery(5)
    assert delivery_key(first) == delivery_key(again)
    store.delivery_failed(again, "timeout")
    store.db.execute("UPDATE outbox SET first_try=?,next_at=0", (time.time() - 3601,))
    store.db.commit()
    assert store.next_delivery(5) is None
    assert store.db.execute("SELECT state FROM outbox").fetchone()[0] == "uncertain"


def test_outbox_limits_retries_and_keeps_order(config):
    store = Store(config.data_dir / "test.sqlite")
    store.enqueue(parse_event(event(), config), 20)
    store.claim()
    item = store.next_delivery(1)
    assert item["stage"] == "queued"
    store.delivery_failed(item, "network")
    assert store.next_delivery(1) is None  # started cannot overtake pending queued
    store.db.execute("UPDATE outbox SET next_at=0")
    store.db.commit()
    assert store.next_delivery(1) is None  # exceeded retry count, explicitly uncertain
    assert store.next_delivery(1)["stage"] == "started"


def test_process_never_interprets_shell():
    async def check():
        assert await command(["/bin/echo", "$(echo injection)"]) == "$(echo injection)\n"
    asyncio.run(check())


def test_process_timeout_terminates(config):
    async def check():
        with pytest.raises(TimeoutError):
            await command(["/bin/sleep", "20"], timeout=0.1)
    asyncio.run(check())


def test_single_instance_lock(config):
    with Lock(config.data_dir / "lock"):
        with pytest.raises(ProcessFailure):
            with Lock(config.data_dir / "lock"):
                pass


def fake_cli(config, body):
    path = config.data_dir / "fake-lark"
    import sys
    path.write_text(f"#!{sys.executable}\n" + body)
    path.chmod(0o700)
    return replace(config, lark_bin=str(path), ready_timeout=1)


def test_event_ready_stdin_and_concurrent_drains(config):
    config = fake_cli(config, """import sys,json
print('[event] ready event_key=im.message.receive_v1',file=sys.stderr,flush=True)
for n in range(300):
 print('diagnostic '*1000,file=sys.stderr,flush=True)
print(json.dumps({'message_id':'om_123'}),flush=True)
sys.stdin.read()
""")
    async def check():
        health, received = [], []
        stream = EventStream(config, received.append, health.append)
        task = asyncio.create_task(stream.consume())
        deadline = time.monotonic() + 5
        while not received and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert received == [{"message_id": "om_123"}]
        assert "ready" in health
        assert stream.process.returncode is None  # stdin has not reached EOF
        proc = stream.process
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert proc.returncode is not None
    asyncio.run(check())


def test_event_requires_ready(config):
    config = fake_cli(config, "import time\ntime.sleep(20)\n")
    async def check():
        with pytest.raises(ProcessFailure, match="ready"):
            await EventStream(config, lambda _: None, lambda _: None).consume()
    asyncio.run(check())


def test_worker_does_not_block_event_ingestion_and_is_sequential(config):
    class Reviewer:
        active = 0
        max_active = 0
        async def run(self, job):
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            await asyncio.sleep(0.1)
            self.active -= 1
            return {"verdict": "建议合入", "summary": "test", "base_sha": "a"*40, "head_sha": "b"*40}, config.data_dir / "report.md"
    async def check():
        reviewer = Reviewer()
        svc = Service(config, reviewer=reviewer)
        svc.accept(event())
        task = asyncio.create_task(svc.worker())
        await asyncio.sleep(0.02)
        svc.accept(event(message_id="om_456", content=f"review {URL.replace('1131', '1132')}"))
        assert svc.store.db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 2
        await asyncio.sleep(0.3)
        svc.stop.set()
        await task
        assert reviewer.max_active == 1
        assert svc.store.db.execute("SELECT count(*) FROM jobs WHERE state='completed'").fetchone()[0] == 2
    asyncio.run(check())


def valid_result():
    return {"base_sha": "a"*40, "head_sha": "b"*40, "verdict": "建议合入", "summary": "ok", "report": "report"*30,
            "review_complete": True, "covered_files": ["file.py"]}


@pytest.mark.parametrize("change", [{"review_complete": False}, {"covered_files": []},
                                     {"head_sha": "c"*40}, {"report": " \n"}])
def test_refuse_incomplete_or_wrong_snapshot(change):
    from ashen_review_bot.review import validate_result
    with pytest.raises(ProcessFailure):
        validate_result({**valid_result(), **change}, "a"*40, "b"*40, ["file.py"])


def test_short_complete_report_is_forwarded_unchanged():
    from ashen_review_bot.review import validate_result
    result = {**valid_result(), "report": "已核对全部变更及调用方，未发现需要修复的问题。"}
    assert validate_result(result, "a"*40, "b"*40, ["file.py"]) == result


def test_recover_validated_result_without_rerun(config):
    from ashen_review_bot.review import Reviewer
    reviewer = Reviewer(config)
    job = {"message_id": "om_123", "number": 1131, "attempts": 1}
    run = reviewer.run_path(job)
    run.mkdir(parents=True)
    (run / "validated.json").write_text(json.dumps(valid_result()))
    (run / "report.md").write_text("report")
    result, report = reviewer.recover_completed(job)
    assert result["review_complete"]
    assert report == run / "report.md"


def test_lark_reply_uses_bot_and_stable_key(config, monkeypatch):
    from ashen_review_bot import lark
    calls = []
    async def fake(argv, **kwargs):
        calls.append((argv, kwargs))
        return json.dumps({"ok": True, "identity": "bot", "data": {"chat_id": config.chat_id, "message_id": "om_reply"}})
    monkeypatch.setattr(lark, "command", fake)
    item = {"message_id": "om_123", "stage": "result", "kind": "text", "body": '<at user_id="all">x</at> $(echo x)'}
    assert asyncio.run(lark.Lark(config).send(item)) == "om_reply"
    argv, kwargs = calls[0]
    assert argv[argv.index("--as") + 1] == "bot"
    assert argv[argv.index("--idempotency-key") + 1] == delivery_key(item)
    assert "<at" not in json.loads(argv[argv.index("--content") + 1])["text"]


def test_lark_refuses_wrong_chat_response(config, monkeypatch):
    from ashen_review_bot import lark
    async def fake(*_, **kwargs):
        return json.dumps({"ok": True, "identity": "bot", "data": {"chat_id": "oc_other", "message_id": "om_reply"}})
    monkeypatch.setattr(lark, "command", fake)
    with pytest.raises(ProcessFailure):
        asyncio.run(lark.Lark(config).send({"message_id": "om_123", "stage": "result", "kind": "text", "body": "ok"}))


def test_child_does_not_inherit_service_credentials(config, monkeypatch):
    from ashen_review_bot.review import isolated_env
    monkeypatch.setenv("SXDEVOPS_TOKEN", "test-secret")
    monkeypatch.setenv("LARK_APP_SECRET", "test-secret")
    env = isolated_env(config.data_dir)
    assert "SXDEVOPS_TOKEN" not in env and "LARK_APP_SECRET" not in env


def test_launchd_preflight_failure_writes_no_plist(config, monkeypatch, tmp_path):
    from ashen_review_bot import cli
    import subprocess
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, b"", b""))
    with pytest.raises(ProcessFailure, match="未安装"):
        cli.launchd(config, tmp_path / "config.toml", True)
    assert not (tmp_path / "Library/LaunchAgents/local.ashen-review-bot.plist").exists()


def test_report_text_fallback_is_complete_and_idempotent(config):
    store = Store(config.data_dir / "test.sqlite")
    report = config.data_dir / "report.md"
    report.write_text("甲" * 8001)
    with store.db:
        store.notice("om_123", "report", str(report), "file")
    item = store.next_delivery(5)
    store.report_as_text(item)
    store.report_as_text(item)
    rows = store.db.execute("SELECT body FROM outbox WHERE stage LIKE 'report-part-%' ORDER BY stage").fetchall()
    assert len(rows) == 3
    assert "".join(r[0].split("\n\n", 1)[1] for r in rows) == report.read_text()


def test_full_service_lifecycle_and_restart_do_not_repeat(config):
    payload = json.dumps(event())
    config = fake_cli(config, f"""import sys
print('[event] ready event_key=im.message.receive_v1',file=sys.stderr,flush=True)
print({payload!r},flush=True)
print({payload!r},flush=True)
sys.stdin.read()
""")
    class Reviewer:
        calls = 0
        def recover_completed(self, job):
            return None
        async def run(self, job):
            self.calls += 1
            report = config.data_dir / "report.md"
            report.write_text("test report")
            return valid_result(), report
    class Lark:
        stages = []
        async def identity(self):
            return {"app_id": config.app_id, "identity": "bot"}
        async def send(self, item):
            self.stages.append(item["stage"])
            return "om_receipt"
    async def check():
        reviewer, lark = Reviewer(), Lark()
        svc = Service(config, reviewer=reviewer, lark=lark)
        task = asyncio.create_task(svc.run())
        deadline = time.monotonic() + 4
        while len(lark.stages) < 4 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert lark.stages == ["queued", "started", "result", "report"]
        svc.store.set("stop_requested", True)
        await asyncio.wait_for(task, 3)
        assert svc.store.get("health")["listener"] == "stopped"
        svc2 = Service(config, reviewer=reviewer, lark=lark)
        task2 = asyncio.create_task(svc2.run())
        await asyncio.sleep(0.2)
        svc2.stop.set()
        await asyncio.wait_for(task2, 3)
        assert reviewer.calls == 1
        assert len(lark.stages) == 4
    asyncio.run(check())


def test_codex_preserves_model_effort_without_copying_other_config(tmp_path, monkeypatch):
    from ashen_review_bot.review import codex_preferences
    (tmp_path / "config.toml").write_text('model = "gpt-6-astra"\nmodel_reasoning_effort = "xhigh"\n[private]\nsecret = "do-not-copy"\n')
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    assert codex_preferences() == ["--model", "gpt-6-astra", "-c", 'model_reasoning_effort="xhigh"']


@pytest.mark.parametrize("content,kind,number", [
    ("@阿审 查询进度", "progress", None),
    ("@阿审 查询进度 PR #1131", "progress", 1131),
    (f"@阿审 review 进度 {URL}", "progress", 1131),
    ("@阿审 当前模型", "model", None),
    ("@阿审 查询模型 #1131", "model", 1131),
])
def test_parse_queries(config, content, kind, number):
    from ashen_review_bot.events import Query
    query = parse_event(event(content=content), config)
    assert isinstance(query, Query)
    assert (query.kind, query.number) == (kind, number)


@pytest.mark.parametrize("change", [
    {"chat_id": "oc_other"}, {"mentions": []}, {"sender_type": "bot"},
    {"message_id": None},
])
def test_queries_keep_same_scope_boundary(config, change):
    assert parse_event(event(**{"content": "@阿审 查询进度", **change}), config) is None


def test_query_dedup_survives_restart_without_enqueuing_review(config):
    svc = Service(config)
    request = event(content="@阿审 查询进度")
    svc.accept(request)
    svc.store.db.close()
    svc = Service(config)
    svc.accept(request)
    assert svc.store.db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    rows = svc.store.db.execute("SELECT * FROM outbox").fetchall()
    assert len(rows) == 1 and rows[0]["stage"] == "query"
    assert rows[0]["message_id"] == request["message_id"]


def test_model_snapshot_stays_with_running_attempt(config, monkeypatch):
    from ashen_review_bot.runtime import codex_preferences, codex_settings
    from ashen_review_bot.progress import query_reply
    monkeypatch.setenv("CODEX_HOME", str(config.data_dir))
    path = config.data_dir / "config.toml"
    path.write_text('model="model-first"\nmodel_reasoning_effort="xhigh"\n')
    store = Store(config.data_dir / "test.sqlite")
    store.enqueue(parse_event(event(), config), 20)
    job = store.claim(codex_settings)
    path.write_text('model="model-later"\nmodel_reasoning_effort="low"\n')
    query = parse_event(event(content="@阿审 当前模型"), config)
    answer = query_reply(query, config, store)
    current = answer.split("后续新请求配置")[0]
    assert "model-first" in current and "推理强度：high" in current and "xhigh" not in current and "model-later" not in current
    assert codex_preferences(job["execution"]) == ["--model", "model-first", "-c", 'model_reasoning_effort="high"']
    store.fail(job, "temporary", 2)
    with store.db:
        store.db.execute("UPDATE jobs SET next_at=0")
    job = store.claim(codex_settings)
    assert job["execution"]["model"] == "model-later"
    assert "model-later" in store.db.execute("SELECT body FROM outbox WHERE stage='started-2'").fetchone()[0]


def test_progress_uses_checkpoint_not_fake_live_percentage(config):
    from ashen_review_bot.progress import query_reply
    from ashen_review_bot.review import Reviewer
    store = Store(config.data_dir / "test.sqlite")
    store.enqueue(parse_event(event(), config), 20)
    job = store.claim(lambda: {"model": "model-test", "reasoning_effort": "high"})
    reviewer = Reviewer(config)
    run = reviewer.run_path(job)
    run.mkdir(parents=True)
    reviewer.phase(job, "codex", started=time.time() - 125, total_files=145)
    query = parse_event(event(content="@阿审 查询进度"), config)
    answer = query_reply(query, config, store)
    assert "145" in answer and "尚未收到本次文件覆盖回报" in answer
    assert "推理强度：high" in answer
    assert "0/145" not in answer and "2 分" in answer
    reviewer.phase(job, "continuing", covered_files=87, checkpoint_at=time.time(), pass_number=2)
    answer = query_reply(query, config, store)
    assert "87/145" in answer and "非实时逐文件统计" in answer and "第 2 轮" in answer
    # Reading during an incomplete legacy write cannot take down the event listener.
    (run / "phase.json").write_text('{"phase":')
    assert "准备审查" in query_reply(query, config, store)


def test_progress_queued_failed_completed_and_delivery(config):
    from ashen_review_bot.progress import query_reply
    store = Store(config.data_dir / "test.sqlite")
    store.enqueue(parse_event(event(), config), 20)
    query = parse_event(event(content="@阿审 查询进度 PR #1131"), config)
    store.set("paused", True)
    assert "暂停" in query_reply(query, config, store)
    job = store.claim()
    store.fail(job, "审查超时", 1)
    assert "审查未完成，已停止" in query_reply(query, config, store)
    assert "审查超时" in query_reply(query, config, store)
    store.complete(job, valid_result(), config.data_dir / "report.md")
    assert "尚未全部确认发送" in query_reply(query, config, store)
    with store.db:
        store.db.execute("UPDATE outbox SET state='sent'")
    assert "报告已回复原审查消息" in query_reply(query, config, store)
    assert "1/1" in query_reply(query, config, store)


def test_query_prefers_running_and_explicit_number_is_respected(config):
    from ashen_review_bot.progress import query_reply
    store = Store(config.data_dir / "test.sqlite")
    store.enqueue(parse_event(event(), config), 20)
    store.claim()
    store.enqueue(parse_event(event(message_id="om_new", content=f"review {URL.replace('1131', '1132')}"), config), 20)
    query = parse_event(event(content="查询进度"), config)
    assert "PR #1131" in query_reply(query, config, store)
    query = parse_event(event(content="查询进度 PR #1132"), config)
    assert "PR #1132 · 排队中" in query_reply(query, config, store)
    assert "前方任务：1 个" in query_reply(query, config, store)
    query = parse_event(event(content="查询进度 PR #9999"), config)
    assert "未找到" in query_reply(query, config, store)


def test_queries_answer_during_review_without_interrupting_it(config):
    class Reviewer:
        calls = 0
        async def run(self, job):
            self.calls += 1
            await asyncio.sleep(0.15)
            return valid_result(), config.data_dir / "report.md"
    class Lark:
        sent = []
        async def send(self, item):
            self.sent.append(item)
            return "om_receipt"
    async def check():
        reviewer, lark = Reviewer(), Lark()
        svc = Service(config, reviewer=reviewer, lark=lark)
        svc.accept(event())
        worker = asyncio.create_task(svc.worker())
        sender = asyncio.create_task(svc.sender())
        await asyncio.sleep(0.03)
        svc.accept(event(message_id="om_query", content="@阿审 查询进度"))
        svc.accept(event(message_id="om_query", content="@阿审 查询进度"))
        await asyncio.sleep(0.6)
        svc.stop.set()
        await asyncio.gather(worker, sender)
        queries = [item for item in lark.sent if item["stage"] == "query"]
        assert len(queries) == 1 and queries[0]["message_id"] == "om_query"
        assert "审查中" in queries[0]["body"]
        assert reviewer.calls == 1
        assert svc.store.query_job()["state"] == "completed"
    asyncio.run(check())


@pytest.mark.parametrize("suffix,expected", [("推理强度 ultra", "ultra"), ("xhigh", "xhigh"), ("effort=ULTRA", "ultra"), ("high", "high"), ("", "high")])
def test_review_request_can_select_effort(config, suffix, expected):
    req = parse_event(event(content=f"@阿审 review {URL} {suffix}"), config)
    store = Store(config.data_dir / "test.sqlite")
    store.enqueue(req, 20)
    job = store.claim(lambda: {"model": "gpt-6-astra", "reasoning_effort": "xhigh"})
    assert job["execution"]["reasoning_effort"] == expected
    bodies = {row[0]: row[1] for row in store.db.execute("SELECT stage,body FROM outbox")}
    assert f"计划推理强度：{expected}" in bodies["queued"]
    assert f"推理强度：{expected}" in bodies["started"]


@pytest.mark.parametrize("text", [f"review {URL} 推理强度 medium", f"review {URL} xhigh ultra", "推理强度 max", "推理强度", "推理强度 ultra xhigh"])
def test_invalid_effort_replies_without_running_review(config, text):
    svc = Service(config)
    svc.accept(event(content="@阿审 " + text))
    assert svc.store.db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    assert "本条请求未执行" in svc.store.db.execute("SELECT body FROM outbox").fetchone()[0]


def test_group_effort_is_durable_deduped_and_does_not_change_existing_jobs(config):
    svc = Service(config)
    svc.accept(event(content=f"@阿审 review {URL} xhigh"))
    first = svc.store.claim(lambda: {"reasoning_effort": "xhigh"})
    svc.accept(event(message_id="om_queued", content=f"review {URL.replace('1131', '1132')} xhigh"))
    update = event(message_id="om_setting", content="@_user_1 推理强度 ultra")
    svc.accept(update)
    svc.accept(event(message_id="om_after", content=f"review {URL.replace('1131', '1133')}"))
    svc.accept(event(message_id="om_newsetting", content="@阿审 推理强度 xhigh"))
    svc.accept(update)  # A delayed redelivery must not revert the newer default.
    assert svc.store.get("default_reasoning_effort") == "xhigh"
    assert first["execution"]["reasoning_effort"] == "xhigh"
    bodies = {row[0]: row[1] for row in svc.store.db.execute("SELECT message_id,body FROM outbox WHERE stage='settings'")}
    assert "默认推理强度已设为 ultra" in bodies["om_setting"]
    assert "默认推理强度已设为 xhigh" in bodies["om_newsetting"]
    rows = {r[0]: r[1] for r in svc.store.db.execute("SELECT message_id,requested_effort FROM jobs")}
    assert rows == {"om_123": "xhigh", "om_queued": "xhigh", "om_after": "ultra"}
    svc.store.fail(first, "retry", 2)
    with svc.store.db:
        svc.store.db.execute("UPDATE jobs SET next_at=0")
    retried = svc.store.claim(lambda: {"reasoning_effort": "ultra"})
    assert retried["execution"]["reasoning_effort"] == "xhigh"
    assert "推理强度：xhigh" in svc.store.db.execute("SELECT body FROM outbox WHERE message_id='om_123' AND stage='started-2'").fetchone()[0]
    svc.store.db.close()
    svc = Service(config)
    assert svc.store.get("default_reasoning_effort") == "xhigh"


@pytest.mark.parametrize("query_text", ["当前模型 PR #1131", "查询进度 PR #1131"])
def test_group_queries_show_task_effort_not_later_defaults(config, monkeypatch, query_text):
    from ashen_review_bot.progress import query_reply
    from ashen_review_bot.runtime import codex_settings
    monkeypatch.setenv("CODEX_HOME", str(config.data_dir))
    (config.data_dir / "config.toml").write_text('model="test-model"\nmodel_reasoning_effort="ultra"\n')
    store = Store(config.data_dir / "test.sqlite")
    store.enqueue(parse_event(event(content=f"review {URL} xhigh"), config), 20)
    store.set("default_reasoning_effort", "ultra")
    query = parse_event(event(content="@阿审 " + query_text), config)
    assert "推理强度：xhigh" in query_reply(query, config, store)
    job = store.claim(codex_settings)
    current = query_reply(query, config, store).split("后续新请求配置")[0]
    assert "推理强度：xhigh" in current and "ultra" not in current
    store.complete(job, valid_result(), config.data_dir / "report.md")
    assert "推理强度：xhigh" in query_reply(query, config, store)
    with store.db:
        store.db.execute("UPDATE jobs SET execution=NULL")
    legacy = query_reply(query, config, store)
    assert "推理强度：未记录" in legacy and "ultra" not in legacy


@pytest.mark.parametrize("change", [{"mentions": []}, {"chat_id": "oc_other"}, {"sender_type": "bot"}])
def test_effort_settings_keep_group_and_identity_boundary(config, change):
    svc = Service(config)
    svc.accept(event(**{"content": "@阿审 推理强度 ultra", **change}))
    assert svc.store.get("default_reasoning_effort") is None
    assert svc.store.db.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0
