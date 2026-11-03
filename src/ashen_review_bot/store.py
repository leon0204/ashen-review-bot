import hashlib
import json
from pathlib import Path
import sqlite3
import time

from .runtime import effort_label, group_model_label
from .analysis_store import AnalysisStore
from .approval_store import ApprovalStore
from .deploy_store import DeployStore


class Store(AnalysisStore, ApprovalStore, DeployStore):
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS jobs (
          message_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, sender_id TEXT NOT NULL,
          url TEXT NOT NULL, number INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
          attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
          created REAL NOT NULL, updated REAL NOT NULL, report TEXT, result TEXT, error TEXT
        );
        CREATE TABLE IF NOT EXISTS outbox (
          id INTEGER PRIMARY KEY, message_id TEXT NOT NULL, stage TEXT NOT NULL,
          kind TEXT NOT NULL, body TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
          attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
          first_try REAL, sent_id TEXT, error TEXT,
          UNIQUE(message_id,stage)
        );
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS message_routes (
          message_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, sender_id TEXT NOT NULL,
          chat_type TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS publications (
          message_id TEXT PRIMARY KEY, state TEXT NOT NULL DEFAULT 'pending',
          result TEXT, updated REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS requests (
          message_id TEXT PRIMARY KEY, job_id TEXT NOT NULL,
          chat_id TEXT NOT NULL, sender_id TEXT NOT NULL, created REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS requests_job ON requests(job_id);
        CREATE INDEX IF NOT EXISTS jobs_scope_state ON jobs(chat_id,url,state,created);
        """)
        if "execution" not in {row[1] for row in self.db.execute("PRAGMA table_info(jobs)")}:
            self.db.execute("ALTER TABLE jobs ADD COLUMN execution TEXT")
        if "requested_effort" not in {row[1] for row in self.db.execute("PRAGMA table_info(jobs)")}:
            self.db.execute("ALTER TABLE jobs ADD COLUMN requested_effort TEXT")
        if "reuse_from" not in {row[1] for row in self.db.execute("PRAGMA table_info(jobs)")}:
            self.db.execute("ALTER TABLE jobs ADD COLUMN reuse_from TEXT")
        for field in ("review_message", "review_notes"):
            if field not in {row[1] for row in self.db.execute("PRAGMA table_info(jobs)")}:
                self.db.execute(f"ALTER TABLE jobs ADD COLUMN {field} TEXT NOT NULL DEFAULT ''")
        self.db.execute("""INSERT OR IGNORE INTO requests(message_id,job_id,chat_id,sender_id,created)
            SELECT message_id,message_id,chat_id,sender_id,created FROM jobs""")
        self.db.commit()
        self.init_analysis()
        self.init_approvals()
        self.init_deployments()

    def set(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, json.dumps(value)))

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def notice(self, mid, stage, body, kind="text"):
        self.db.execute("INSERT OR IGNORE INTO outbox(message_id,stage,kind,body) VALUES (?,?,?,?)", (mid, stage, kind, body))

    def register_route(self, req, chat_type):
        route = (req.message_id, req.chat_id, req.sender_id, chat_type)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO message_routes VALUES (?,?,?,?)", route)
            row = self.db.execute("SELECT * FROM message_routes WHERE message_id=?", (req.message_id,)).fetchone()
            return tuple(row) == route

    def effort_key(self, chat_id):
        group = getattr(self, "group_chat_id", None)
        return f"default_reasoning_effort:{chat_id}" if group and chat_id != group else "default_reasoning_effort"

    def default_effort(self, chat_id=None):
        return self.get(self.effort_key(chat_id) if chat_id else "default_reasoning_effort", "high")

    def broadcast(self, job_id, stage, body, kind="text"):
        for row in self.db.execute("SELECT message_id FROM requests WHERE job_id=? ORDER BY created,message_id", (job_id,)).fetchall():
            self.notice(row[0], stage, body, kind)

    def replay(self, job_id, message_id, completed=False):
        # Copy evidence-backed replies, never another request's admission notice or @ alert.
        for row in self.db.execute("SELECT stage,kind,body,state FROM outbox WHERE message_id=? ORDER BY id", (job_id,)).fetchall():
            stage = row["stage"]
            if completed:
                allowed = stage in ("result", "report", "publication") or stage.startswith("report-part-")
            else:
                allowed = stage.startswith(("started", "failure-"))
            if allowed and row["state"] != "replaced":
                self.notice(message_id, stage, row["body"], row["kind"])

    def enqueue(self, req, maximum, publish=False, approve=False, coalesce_seconds=60):
        now = time.time()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("SELECT 1 FROM requests WHERE message_id=? UNION ALL SELECT 1 FROM analysis_jobs WHERE message_id=? UNION ALL SELECT 1 FROM outbox WHERE message_id=?", (req.message_id,) * 3).fetchone():
                return False
            active = self.db.execute("""SELECT * FROM jobs WHERE chat_id=? AND url=? AND review_notes=? AND state IN ('queued','running')
                ORDER BY CASE state WHEN 'running' THEN 0 ELSE 1 END,created LIMIT 1""", (req.chat_id, req.url, req.review_notes)).fetchone()
            if active:
                self.db.execute("INSERT INTO requests VALUES (?,?,?,?,?)", (req.message_id, active["message_id"], req.chat_id, req.sender_id, now))
                settings = active["execution"] or {"reasoning_effort": active["requested_effort"]}
                self.notice(req.message_id, "queued", f"阿审：PR #{req.number} 已有审查，本次请求已合并，沿用该轮设置。完成后会回复本条消息；PR 报告只发布一次。\n沿用本轮推理强度：{effort_label(settings)}")
                self.replay(active["message_id"], req.message_id)
                return True
            # Notes apply only to this run. Never reuse a completed report with notes,
            # including for a later plain request that did not opt into those notes.
            recent = None if req.review_notes else self.db.execute("""SELECT message_id FROM jobs
                WHERE chat_id=? AND url=? AND review_notes='' AND state='completed' AND created>=?
                ORDER BY created DESC LIMIT 1""", (req.chat_id, req.url, now - coalesce_seconds)).fetchone()
            count = self.db.execute("SELECT count(*) FROM jobs WHERE state IN ('queued','running')").fetchone()[0]
            state = "rejected" if count >= maximum else "queued"
            effort = req.reasoning_effort or self.default_effort(req.chat_id)
            self.db.execute("""INSERT INTO jobs(message_id,chat_id,sender_id,url,number,state,created,updated,requested_effort,reuse_from,review_message,review_notes)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (req.message_id, req.chat_id, req.sender_id, req.url, req.number, state, now, now, effort, recent[0] if recent else None, req.review_message, req.review_notes))
            self.db.execute("INSERT INTO requests VALUES (?,?,?,?,?)", (req.message_id, req.message_id, req.chat_id, req.sender_id, now))
            mode = ("完整审查后评论到 PR 并回复本条消息。" + ("结论为「建议合入」时完成通过评审。" if approve else "不自动提交通过评审。")) if publish else "只分析，完成后在这里回复报告。"
            body = (f"阿审：PR #{req.number} 在合并窗口内已有完成结果，正在排队核对版本；版本一致则直接回复已有报告，代码更新则重新审查。"
                    if recent else f"阿审：已排队审查 PR #{req.number}。{mode}")
            if req.review_notes:
                body += "\n已保存本条消息的完整审查要求，仅本轮生效；将重新审查，不复用旧报告。同 PR 正在审查时会等待其结束。"
            body += f"\n{'如需重新审查，计划推理强度' if recent else '计划推理强度'}：{effort}"
            body += "\n" + req.url
            self.notice(req.message_id, "queued", "阿审：队列已满，请稍后重新发送请求。" if state == "rejected" else body)
        return True

    def claim(self, settings_factory=None, maximum_running=None):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if maximum_running is not None and self.db.execute("SELECT count(*) FROM jobs WHERE state='running'").fetchone()[0] >= maximum_running:
                return None
            row = self.db.execute("""SELECT j.* FROM jobs j WHERE j.state='queued' AND j.next_at<=?
                AND NOT EXISTS (SELECT 1 FROM jobs active WHERE active.state='running' AND active.url=j.url)
                ORDER BY j.created LIMIT 1""", (time.time(),)).fetchone()
            if row:
                settings = settings_factory() if settings_factory else {}
                if row["requested_effort"]:
                    settings = {**settings, "reasoning_effort": row["requested_effort"]}
                self.db.execute("UPDATE jobs SET state='running',attempts=attempts+1,updated=?,execution=? WHERE message_id=?", (time.time(), json.dumps(settings), row["message_id"]))
                job = dict(self.db.execute("SELECT * FROM jobs WHERE message_id=?", (row["message_id"],)).fetchone())
                job["execution"] = settings
                if not job["reuse_from"]:
                    self.started(job)
                return job

    def started(self, job):
        settings = json.loads(job["execution"]) if isinstance(job.get("execution"), str) else job.get("execution")
        stage = "started" if job["attempts"] == 1 else f"started-{job['attempts']}"
        self.broadcast(job["message_id"], stage, f"阿审：开始审查 PR #{job['number']}，正在核对精确 base/head 版本。\n调用模型：{group_model_label(settings)}\n可 @阿审 查询进度 PR #{job['number']}。")

    def fresh_review(self, job):
        with self.db:
            self.db.execute("UPDATE jobs SET reuse_from=NULL WHERE message_id=?", (job["message_id"],))
            job["reuse_from"] = None
            self.started(job)

    def reuse_completed(self, job, source):
        if job.get("review_notes") or source.get("review_notes"):
            return False
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.db.execute("SELECT 1 FROM jobs WHERE message_id=? AND state='completed' AND result=? AND review_notes=''", (source["message_id"], source["result"])).fetchone():
                return False
            recipients = [row[0] for row in self.db.execute("SELECT message_id FROM requests WHERE job_id=?", (job["message_id"],))]
            self.db.execute("UPDATE requests SET job_id=? WHERE job_id=?", (source["message_id"], job["message_id"]))
            self.db.execute("UPDATE jobs SET state='merged',updated=? WHERE message_id=?", (time.time(), job["message_id"]))
            for mid in recipients:
                self.notice(mid, "reused", f"阿审：PR #{job['number']} 的 base/head 与已完成审查一致，已合并并复用完整报告。\n原审查调用模型：{group_model_label(source['execution'])}")
                self.replay(source["message_id"], mid, completed=True)
            return True

    def query_job(self, number=None, url=None, chat_id=None):
        where, args = ("WHERE state!='merged' AND url=?", (url,)) if url else ("WHERE state!='merged' AND number=?", (number,)) if number else ("WHERE state!='merged'", ())
        if chat_id:
            where += " AND chat_id=?"
            args += (chat_id,)
        row = self.db.execute(f"""SELECT * FROM jobs {where}
            ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END,
            created DESC LIMIT 1""", args).fetchone()
        if row:
            job = dict(row)
            job["execution"] = json.loads(job["execution"]) if job["execution"] else None
            return job

    def answer_query(self, message_id, body):
        with self.db:
            if self.db.execute("SELECT 1 FROM analysis_jobs WHERE message_id=? UNION ALL SELECT 1 FROM requests WHERE message_id=? UNION ALL SELECT 1 FROM outbox WHERE message_id=?", (message_id,) * 3).fetchone():
                return
            self.notice(message_id, "query", body)

    def configure_effort(self, req):
        if req.reasoning_effort not in ("high", "xhigh", "ultra"):
            raise ValueError("unsupported reasoning effort")
        with self.db:
            if self.db.execute("SELECT 1 FROM outbox WHERE message_id=? UNION ALL SELECT 1 FROM analysis_jobs WHERE message_id=? UNION ALL SELECT 1 FROM requests WHERE message_id=?", (req.message_id,) * 3).fetchone():
                return
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (self.effort_key(req.chat_id), json.dumps(req.reasoning_effort)))
            self.notice(req.message_id, "settings", f"阿审：后续新审查的默认推理强度已设为 {req.reasoning_effort}。已排队、正在审查及其续审/重试保持原设置。")

    def recover(self, maximum):
        for row in self.db.execute("SELECT * FROM jobs WHERE state='running'").fetchall():
            self.fail(dict(row), "服务中断；未提交完成结果", maximum)
        with self.db:
            # Reuse the same idempotency key inside the server's one-hour window.
            self.db.execute("UPDATE outbox SET state='pending' WHERE state='sending'")
            self.db.execute("UPDATE publications SET state='pending' WHERE state='running'")
            # Keep write checkpoints; the parent reconciles them without repeating unknown writes.
            self.db.execute("UPDATE approvals SET state='queued' WHERE state='running'")

    def fail(self, job, reason, maximum, retryable=True, retry_note=""):
        retry = retryable and job["attempts"] < maximum
        with self.db:
            self.db.execute("UPDATE jobs SET state=?,error=?,next_at=?,updated=? WHERE message_id=?",
                            ("queued" if retry else "failed", reason, time.time() + 30, time.time(), job["message_id"]))
            stage = f"failure-{job['attempts']}"
            continuation = retry_note or "30 秒后继续处理"
            self.broadcast(job["message_id"], stage, f"阿审：PR #{job['number']} 审查未完成：{reason}。" + (f"{continuation}（第 {job['attempts'] + 1}/{maximum} 次尝试），无需重复发送请求。" if retry else "已停止自动重试，可查看本机状态处理。") + f"\n本次推理强度：{effort_label(job.get('execution'))}")

    def complete(self, job, result, report, publish=False, attribution=None):
        with self.db:
            self.db.execute("UPDATE jobs SET state='completed',result=?,report=?,error=NULL,updated=? WHERE message_id=?",
                            (json.dumps(result, ensure_ascii=False), str(report), time.time(), job["message_id"]))
            publishing = "PR 评论和完成评审的结果将在核验后另行回复；不会自动合并。" if publish else "仅分析，未评论、批准或合并 PR。"
            summary = (f"阿审：PR #{job['number']} 审查完成\n代码层面建议：{result['verdict']}\n{result['summary']}\n"
                       f"调用模型：{group_model_label(job.get('execution'))}\n"
                       f"base: {result['base_sha']}\nhead: {result['head_sha']}\n完整报告见附件。{publishing}")
            self.broadcast(job["message_id"], "result", summary)
            self.broadcast(job["message_id"], "report", str(report), "file")
            if attribution and attribution.get("findings"):
                from .attribution import group_alert
                self.notice(job["message_id"], "risk-authors", json.dumps(group_alert(job, attribution), ensure_ascii=False), "risk_mentions")
            if publish:
                self.db.execute("INSERT OR IGNORE INTO publications(message_id,updated) VALUES (?,?)", (job["message_id"], time.time()))

    def next_publication(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("SELECT 1 FROM approvals WHERE state='running'").fetchone():
                return None
            row = self.db.execute("SELECT j.* FROM jobs j JOIN publications p USING(message_id) WHERE p.state='pending' AND j.state='completed' ORDER BY j.created LIMIT 1").fetchone()
            if row:
                self.db.execute("UPDATE publications SET state='running',updated=? WHERE message_id=?", (time.time(), row["message_id"]))
                return dict(row)

    def publication_done(self, job, result, body):
        with self.db:
            self.db.execute("UPDATE publications SET state='done',result=?,updated=? WHERE message_id=?", (json.dumps(result, ensure_ascii=False), time.time(), job["message_id"]))
            self.broadcast(job["message_id"], "publication", body)

    def next_delivery(self, maximum):
        with self.db:
            row = self.db.execute("""SELECT o.* FROM outbox o WHERE o.state='pending' AND o.next_at<=?
                AND NOT EXISTS (SELECT 1 FROM outbox older WHERE older.message_id=o.message_id
                  AND older.id<o.id AND older.state IN ('pending','sending'))
                ORDER BY o.id LIMIT 1""", (time.time(),)).fetchone()
            if not row:
                return None
            if row["attempts"] >= maximum or (row["first_try"] and time.time() - row["first_try"] > 3300):
                self.db.execute("UPDATE outbox SET state='uncertain',error='发送重试已停止；避免超过幂等窗口重复发送' WHERE id=?", (row["id"],))
                return None
            self.db.execute("UPDATE outbox SET state='sending',attempts=attempts+1,first_try=coalesce(first_try,?) WHERE id=?", (time.time(), row["id"]))
            item = dict(self.db.execute("SELECT * FROM outbox WHERE id=?", (row["id"],)).fetchone())
            route = self.db.execute("SELECT chat_id,sender_id,chat_type FROM message_routes WHERE message_id=?", (item["message_id"],)).fetchone()
            if route:
                item.update(dict(route))
            return item

    def delivered(self, item, message_id):
        with self.db:
            self.db.execute("UPDATE outbox SET state='sent',sent_id=?,error=NULL WHERE id=?", (message_id, item["id"]))

    def delivery_failed(self, item, reason, permanent=False):
        with self.db:
            self.db.execute("UPDATE outbox SET state=?,error=?,next_at=? WHERE id=?",
                            ("blocked" if permanent else "pending", reason, time.time() + min(2 ** item["attempts"], 60), item["id"]))

    def report_as_text(self, item):
        """Only after an explicit upload-scope failure, never after an ambiguous send timeout."""
        report = Path(item["body"]).read_text()
        parts = [report[n:n + 3500] for n in range(0, len(report), 3500)]
        with self.db:
            self.db.execute("UPDATE outbox SET state='replaced',error='附件权限不足，改为分段报告' WHERE id=?", (item["id"],))
            for index, body in enumerate(parts, 1):
                self.notice(item["message_id"], f"report-part-{index:03}", f"阿审：完整报告 {index}/{len(parts)}（附件权限不足，改用文字）\n\n{body}")

    def summary(self):
        return {"health": self.get("health", {}), "paused": self.get("paused", False),
                "upgrade": self.get("upgrade"),
                "scheduled_pr": self.get("scheduled_pr"),
                "scheduled_pr_pending": self.get("scheduled_pr_pending"),
                "scheduled_pr_last_created": self.get("scheduled_pr_last_created"),
                "credential_page": self.get("credential_page"),
                "credential_notice": self.get("credential_notice"),
                "jobs": [dict(r) for r in self.db.execute("SELECT message_id,number,state,attempts,report,error FROM jobs ORDER BY created DESC LIMIT 10")],
                "analysis_jobs": [dict(r) for r in self.db.execute("SELECT message_id,state,attempts,report,error FROM analysis_jobs ORDER BY created DESC LIMIT 10")],
                "approvals": [dict(r) for r in self.db.execute("SELECT message_id,url,state,result FROM approvals ORDER BY created DESC LIMIT 10")],
                "deployments": [dict(r) for r in self.db.execute("SELECT message_id,state,revision,updated FROM deploy_jobs ORDER BY created DESC LIMIT 10")],
                "delivery": [dict(r) for r in self.db.execute("SELECT state,count(*) AS count FROM outbox GROUP BY state")]}


def delivery_key(item):
    return hashlib.sha256(f"ashen:{item['message_id']}:{item['stage']}".encode()).hexdigest()[:48]
