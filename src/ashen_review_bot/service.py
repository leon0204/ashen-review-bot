import asyncio
import fcntl
import json
import logging
import os
import signal
import time

from .events import AnalysisRequest, ApprovalRequest, DeploymentRequest, EffortCommand, InvalidRequest, Query, parse_event
from .deployment import Deployment
from .manual_approval import ManualApprover, approval_reply
from .analysis import Analyst
from .lark import Lark, environment
from .process import ProcessFailure, terminate
from .review import Reviewer, validate_result
from .retry import PRReviewStopped, attempt_limit, version_changed
from . import cnb
from . import credentials
from .progress import query_reply
from .publication import Publisher, publication_reply
from .runtime import codex_settings
from .store import Store
from .attribution import RiskAttributor, findings_from
from .scheduled_pr import ScheduledPRs
from .credential_page import CredentialPage

log = logging.getLogger("ashen")
READY = "[event] ready event_key=im.message.receive_v1"


class Lock:
    def __init__(self, path, shared=False):
        self.path = path
        self.shared = shared

    def __enter__(self):
        self.file = self.path.open("a+")
        try:
            fcntl.flock(self.file, (fcntl.LOCK_SH if self.shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError:
            self.file.close()
            raise ProcessFailure("同一数据目录已有服务或独立审查正在运行") from None
        return self

    def __exit__(self, *_):
        self.file.close()


class EventStream:
    def __init__(self, config, on_event, on_health, event_key="im.message.receive_v1"):
        self.config, self.on_event, self.on_health = config, on_event, on_health
        self.event_key = event_key
        self.process = None

    async def consume(self):
        ready = asyncio.Event()
        proc = self.process = await asyncio.create_subprocess_exec(
            self.config.lark_bin, "event", "consume", self.event_key, "--as", "bot",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=environment(), start_new_session=True, limit=2 * 1024 * 1024,
        )
        # Keep proc.stdin open throughout the unbounded subscription.
        async def stdout():
            async for line in proc.stdout:
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError):
                    self.on_health("event_bad_json")
                    continue
                self.on_event(event)  # Only validates and commits SQLite, never awaits a review.

        async def stderr():
            async for raw in proc.stderr:
                line = raw.decode(errors="replace").strip()
                if line.startswith("[event] ready event_key=" + self.event_key):
                    ready.set()
                    self.on_health("ready")
                    log.info("event_ready")
                elif "WARN" in line or "drop" in line.lower():
                    self.on_health("event_warning")
                    log.warning("event_warning (raw CLI output omitted)")
                elif line.startswith('{'):
                    try:
                        error = json.loads(line).get("error", {})
                        self.on_health("event_error:" + str(error.get("subtype", "unknown")))
                    except ValueError:
                        pass

        readers = [asyncio.create_task(stdout()), asyncio.create_task(stderr())]
        exited = asyncio.create_task(proc.wait())
        readied = asyncio.create_task(ready.wait())
        try:
            done, _ = await asyncio.wait([readied, exited, *readers], timeout=self.config.ready_timeout, return_when=asyncio.FIRST_COMPLETED)
            if readied not in done:
                raise ProcessFailure("飞书事件流未在启动期限内返回 ready")
            done, _ = await asyncio.wait([exited, *readers], return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            raise ProcessFailure("飞书事件流已断开")
        finally:
            if proc.stdin:
                proc.stdin.close()
            await terminate(proc)
            for task in [*readers, exited, readied]:
                task.cancel()
            await asyncio.gather(*readers, exited, readied, return_exceptions=True)
            self.process = None


class Service:
    def __init__(self, config, store=None, reviewer=None, lark=None, publisher=None, attributor=None, analyst=None):
        self.config = config
        self.store = store or Store(config.data_dir / "queue.sqlite3")
        self.store.group_chat_id = config.chat_id
        self.reviewer = reviewer or Reviewer(config)
        self.lark = lark or Lark(config)
        self.manual_approver = ManualApprover(config, self.store, self.lark)
        self.publisher = publisher or Publisher(config)
        self.attributor = attributor or RiskAttributor(config, self.lark)
        self.pr_scheduler = ScheduledPRs(config, self.store)
        self.credential_page = CredentialPage(config, self.store, self.pr_scheduler, self.lark)
        self.analyst = analyst or Analyst(config)
        self.deployment = Deployment(config, self.store)
        self.stop = asyncio.Event()
        self.active = {}
        self.active_analyses = set()
        self.health = {"pid": os.getpid(), "started": time.time(), "listener": "starting", "worker": "idle",
                       "active_reviews": [], "max_concurrent_reviews": config.max_concurrent_reviews}

    def listener_health(self, state):
        self.health["listener"] = state
        self.health["listener_updated"] = time.time()
        self.save_health()

    def save_health(self):
        self.health["heartbeat"] = time.time()
        self.store.set("health", self.health)

    def accept(self, event):
        if isinstance(event, dict) and event.get("type") == "card.action.trigger":
            if self.config.deployment_enabled:
                self.store.accept_deploy_card(event, self.config)
            return
        req = parse_event(event, self.config)
        if req and not self.store.register_route(req, event["chat_type"]):
            log.warning("message_route_conflict")
            return
        if isinstance(req, DeploymentRequest):
            if self.config.deployment_enabled:
                self.store.enqueue_deployment(req, self.config.max_queue)
            else:
                self.store.answer_query(req.message_id, "阿审：构建部署功能尚未启用，请先完成本机配置。")
        elif isinstance(req, EffortCommand):
            self.store.configure_effort(req)
        elif isinstance(req, InvalidRequest):
            self.store.answer_query(req.message_id, req.reason)
            log.info("request_rejected message=%s", req.message_id)
        elif isinstance(req, ApprovalRequest):
            if not self.config.manual_approval_enabled:
                self.store.answer_query(req.message_id, "阿审：未启用群内人工确认通过功能，本条请求未执行。")
            elif self.store.enqueue_approval(req, self.config.max_queue):
                log.info("approval_queued message=%s", req.message_id)
        elif isinstance(req, Query):
            self.store.answer_query(req.message_id, query_reply(req, self.config, self.store))
            log.info("query_received kind=%s message=%s", req.kind, req.message_id)
        elif isinstance(req, AnalysisRequest):
            if self.store.enqueue_analysis(req, self.config.max_queue):
                log.info("analysis_queued message=%s", req.message_id)
        elif req and self.store.enqueue(req, self.config.max_queue, self.config.auto_comment, self.config.auto_approve, self.config.coalesce_seconds):
            log.info("queued pr=%s message=%s", req.number, req.message_id)

    async def listen(self):
        delay = 1
        while not self.stop.is_set():
            try:
                await self.lark.identity()
                self.listener_health("connecting")
                await EventStream(self.config, self.accept, self.listener_health).consume()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.listener_health("disconnected:" + type(exc).__name__)
                log.warning("listener_disconnected type=%s reconnect_seconds=%s", type(exc).__name__, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    async def analysis_worker(self):
        while not self.stop.is_set():
            job = self.store.claim_analysis(codex_settings, self.config.max_concurrent_analyses)
            if not job:
                await asyncio.sleep(0.5)
                continue
            self.active_analyses.add(job["message_id"])
            self.health["active_analyses"] = sorted(self.active_analyses)
            self.save_health()
            try:
                answer, report = await self.analyst.run(job, self.store.analysis_context(job))
                self.store.complete_analysis(job, answer, report)
                log.info("analysis_completed message=%s", job["message_id"])
            except asyncio.CancelledError:
                self.store.fail_analysis(job, "服务停止，本次查询已中断")
                raise
            except Exception as exc:
                reason = "查询超时" if isinstance(exc, TimeoutError) else str(exc) if isinstance(exc, ProcessFailure) else f"执行失败（{type(exc).__name__}）"
                self.store.fail_analysis(job, reason[:300])
                log.warning("analysis_failed message=%s type=%s", job["message_id"], type(exc).__name__)
            finally:
                self.active_analyses.discard(job["message_id"])
                self.health["active_analyses"] = sorted(self.active_analyses)
                self.save_health()

    async def listen_cards(self):
        def health(state):
            self.health["card_listener"] = state
            self.save_health()
        while not self.stop.is_set():
            try:
                await EventStream(self.config, self.accept, health, "card.action.trigger").consume()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                health("disconnected:" + type(exc).__name__)
                await asyncio.sleep(5)

    async def deploy_worker(self):
        await self.deployment.worker(self.stop)

    async def worker(self):
        while not self.stop.is_set():
            if self.store.get("paused", False):
                await asyncio.sleep(0.5)
                continue
            # Workers share the gate; the standalone review-once command remains exclusive.
            review_lock = Lock(self.config.data_dir / "review.lock", shared=True)
            try:
                review_lock.__enter__()
            except ProcessFailure:
                await asyncio.sleep(0.5)
                continue
            job = self.store.claim(codex_settings, self.config.max_concurrent_reviews)
            if not job:
                review_lock.__exit__()
                await asyncio.sleep(0.5)
                continue
            self.active[job["message_id"]] = job["number"]
            self.worker_health()
            log.info("review_started pr=%s attempt=%s", job["number"], job["attempts"])
            try:
                if job.get("reuse_from"):
                    if await self.reuse_recent(job):
                        log.info("review_reused pr=%s", job["number"])
                        continue
                    self.store.fresh_review(job)
                result, report = await self.reviewer.run(job)
                await self.complete(job, result, report)
                log.info("review_completed pr=%s", job["number"])
            except asyncio.CancelledError:
                self.store.fail(job, "服务停止，当前审查已取消", self.config.max_attempts)
                raise
            except Exception as exc:
                reason = "审查超时" if isinstance(exc, TimeoutError) else str(exc) if isinstance(exc, ProcessFailure) else f"执行失败（{type(exc).__name__}）"
                # Fail closed for state violations, never automatically repeat them.
                retryable = not isinstance(exc, PRReviewStopped) and not any(word in reason for word in ("不变量", "状态", "清理", "改变了", "不再对应 PR head", "依赖外部 Git 对象", "scope", "未注入", "not activated"))
                note = (f"30 秒后开始检查分支，base/head 连续 {self.config.version_stable_seconds} 秒不变后重新审查"
                        if version_changed(reason) else "")
                self.store.fail(job, reason[:300], attempt_limit(self.config, reason), retryable, retry_note=note)
                log.warning("review_failed pr=%s reason=%s", job["number"], reason[:300])
            finally:
                review_lock.__exit__()
                self.active.pop(job["message_id"], None)
                self.worker_health()

    def worker_health(self):
        self.health["active_reviews"] = [{"message_id": mid, "number": number} for mid, number in self.active.items()]
        self.health["worker"] = "reviewing:" + ",".join(map(str, self.active.values())) if self.active else "idle"
        self.health["max_concurrent_reviews"] = self.config.max_concurrent_reviews
        self.save_health()

    async def reuse_recent(self, job):
        if job.get("review_notes"):
            return False
        source = self.store.db.execute("SELECT * FROM jobs WHERE message_id=? AND state='completed' AND url=? AND chat_id=?",
                                       (job["reuse_from"], job["url"], job["chat_id"])).fetchone()
        if source is None:
            return False
        source = dict(source)
        if source.get("review_notes"):
            return False
        try:
            run = Reviewer(self.config).run_path(source)
            result = json.loads((run / "validated.json").read_text())
            packet = json.loads((run / "packet.json").read_text())
            validate_result(result, packet["pull"]["base"]["sha"], packet["pull"]["head"]["sha"], packet["changed_files"])
            if (json.loads(source["result"]) != result or packet["url"] != job["url"]
                    or not (run / "report.md").is_file()):
                return False
            current, _ = await cnb.snapshot(self.config.for_url(job["url"]), job["number"])
            if (current["state"] != packet["pull"]["state"]
                    or any(current[side]["sha"] != result[f"{side}_sha"] for side in ("base", "head"))):
                return False
        except Exception as exc:
            log.info("review_reuse_unavailable pr=%s type=%s", job["number"], type(exc).__name__)
            return False
        return self.store.reuse_completed(job, source)

    async def complete(self, job, result, report):
        attribution = None
        if self.config.notify_risk_authors and job.get("chat_id", self.config.chat_id) == self.config.chat_id:
            try:
                async with asyncio.timeout(180):
                    attribution = await self.attributor.run(job, result)
            except Exception as exc:
                # Attribution failures must not discard or rerun a completed code review.
                log.warning("attribution_failed pr=%s type=%s", job["number"], type(exc).__name__)
                attribution = {"findings": [{**finding, "authors": [], "unresolved": "提交者归因暂不可用，未自动 @"}
                                            for finding in findings_from(result)]}
        self.store.complete(job, result, report, self.config.auto_comment, attribution)

    async def sender(self):
        while not self.stop.is_set():
            item = self.store.next_delivery(self.config.send_attempts)
            if not item:
                await asyncio.sleep(0.5)
                continue
            try:
                sent_id = await self.lark.send(item)
                self.store.delivered(item, sent_id)
                log.info("reply_sent stage=%s message=%s", item["stage"], item["message_id"])
            except asyncio.CancelledError:
                self.store.delivery_failed(item, "发送期间服务停止，结果未知")
                raise
            except Exception as exc:
                reason = str(exc) if isinstance(exc, ProcessFailure) else type(exc).__name__
                if item["kind"] == "file" and any(code in reason for code in ("missing_scope", "app_scope_not_applied")):
                    self.store.report_as_text(item)
                else:
                    self.store.delivery_failed(item, reason[:200], permanent="退出码 10" in reason)
                log.warning("reply_failed stage=%s type=%s", item["stage"], type(exc).__name__)

    async def publish(self):
        while not self.stop.is_set():
            confirmation = self.store.claim_approval()
            if confirmation:
                try:
                    result = await self.manual_approver.run(confirmation)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # Do not discard durable write intents or guess that nothing was sent.
                    row = self.store.db.execute("SELECT result FROM approvals WHERE message_id=?", (confirmation["message_id"],)).fetchone()
                    result = json.loads(row[0])
                    result.update(error=f"人工确认处理异常（{type(exc).__name__}）；未自动重复执行", finished=True)
                    for step in ("comment", "approval"):
                        if result.get(step) == "sending":
                            result[step] = "unknown"
                self.store.approval_done(confirmation, result, approval_reply(confirmation, result))
                log.info("approval_finished message=%s approval=%s", confirmation["message_id"], result.get("approval", "not_submitted"))
                continue
            job = self.store.next_publication() if self.config.auto_comment else None
            if not job:
                await asyncio.sleep(0.5)
                continue
            try:
                result = await self.publisher.run(job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                result = {"comment": "unknown", "approval": "not_submitted", "error": str(exc) if isinstance(exc, ProcessFailure) else type(exc).__name__}
            self.store.publication_done(job, result, publication_reply(job, result))

    async def control(self):
        while not self.stop.is_set():
            self.save_health()
            if self.store.get("stop_requested", False):
                self.stop.set()
                return
            await asyncio.sleep(1)

    async def scheduled_pr(self):
        await self.pr_scheduler.run(self.stop)

    async def serve_credentials(self):
        await self.credential_page.run(self.stop)

    async def run(self):
        with Lock(self.config.data_dir / "service.lock"):
            await self.lark.identity()
            try:
                credentials.load(self.config)
            except Exception as exc:
                log.warning("creator_credential_load_failed type=%s", type(exc).__name__)
            self.store.set("stop_requested", False)
            # Close the crash window between the validated file and the SQLite commit.
            for row in self.store.db.execute("SELECT * FROM jobs WHERE state='running'").fetchall():
                job = dict(row)
                completed = self.reviewer.recover_completed(job)
                if completed:
                    await self.complete(job, *completed)
            self.store.recover(self.config.max_attempts)
            self.store.recover_deployments()
            for row in self.store.db.execute("SELECT * FROM analysis_jobs WHERE state='running'").fetchall():
                job = dict(row)
                completed = self.analyst.recover_completed(job)
                if completed:
                    self.store.complete_analysis(job, *completed)
                else:
                    self.store.fail_analysis(job, "上次服务中断，未取得完整回答")
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, self.stop.set)
            tasks = [asyncio.create_task(fn()) for fn in (self.listen, self.sender, self.publish, self.control, self.scheduled_pr, self.serve_credentials)]
            tasks += [asyncio.create_task(self.worker()) for _ in range(self.config.max_concurrent_reviews)]
            tasks += [asyncio.create_task(self.analysis_worker()) for _ in range(self.config.max_concurrent_analyses)]
            if self.config.deployment_enabled:
                tasks += [asyncio.create_task(self.listen_cards()), asyncio.create_task(self.deploy_worker())]
            waiter = asyncio.create_task(self.stop.wait())
            try:
                done, _ = await asyncio.wait([*tasks, waiter], return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                self.stop.set()
                for task in [*tasks, waiter]:
                    task.cancel()
                await asyncio.gather(*tasks, waiter, return_exceptions=True)
                self.health.update(listener="stopped", worker="stopped")
                self.save_health()
                log.info("service_stopped")
