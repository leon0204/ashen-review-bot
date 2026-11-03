"""Durable, separate queue for read-only questions and their reply context."""
import json
import time

from .runtime import group_model_label


def attempt_stage(job, name):
    return name if job["attempts"] <= 1 else f"{name}-attempt-{job['attempts']}"


class AnalysisStore:
    def init_analysis(self):
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS analysis_jobs (
          message_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, sender_id TEXT NOT NULL,
          prompt TEXT NOT NULL, parent_id TEXT, state TEXT NOT NULL DEFAULT 'queued',
          requested_effort TEXT NOT NULL, execution TEXT, attempts INTEGER NOT NULL DEFAULT 0,
          created REAL NOT NULL, updated REAL NOT NULL, result TEXT, report TEXT, error TEXT
        );
        CREATE INDEX IF NOT EXISTS analysis_state ON analysis_jobs(state,created);
        """)

    def analysis_parent(self, message_id, chat_id, sender_id):
        if not message_id:
            return None
        row = self.db.execute("""SELECT a.* FROM analysis_jobs a WHERE a.chat_id=? AND a.sender_id=?
            AND (a.message_id=? OR a.message_id IN (SELECT message_id FROM outbox WHERE sent_id=?))
            ORDER BY a.created DESC LIMIT 1""", (chat_id, sender_id, message_id, message_id)).fetchone()
        return dict(row) if row else None

    def enqueue_analysis(self, req, maximum):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("SELECT 1 FROM outbox WHERE message_id=? UNION ALL SELECT 1 FROM analysis_jobs WHERE message_id=? UNION ALL SELECT 1 FROM requests WHERE message_id=?", (req.message_id,) * 3).fetchone():
                return False
            parent = self.analysis_parent(req.reply_to, req.chat_id, req.sender_id)
            count = self.db.execute("SELECT count(*) FROM analysis_jobs WHERE state IN ('queued','running')").fetchone()[0]
            state = "rejected" if count >= maximum else "queued"
            effort = req.reasoning_effort or self.default_effort(req.chat_id)
            now = time.time()
            self.db.execute("""INSERT INTO analysis_jobs(message_id,chat_id,sender_id,prompt,parent_id,state,requested_effort,created,updated)
                VALUES (?,?,?,?,?,?,?,?,?)""", (req.message_id, req.chat_id, req.sender_id, req.prompt,
                    parent["message_id"] if parent else None, state, effort, now, now))
            body = (f"阿审：已收到，正在排队查询分析，完成后回复本条消息。\n计划推理强度：{effort}"
                    if state == "queued" else "阿审：查询队列已满，请稍后重新发送。")
            self.notice(req.message_id, "analysis-queued", body)
        return True

    def claim_analysis(self, settings_factory, maximum_running):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.get("paused", False):
                return None
            if self.db.execute("SELECT count(*) FROM analysis_jobs WHERE state='running'").fetchone()[0] >= maximum_running:
                return None
            row = self.db.execute("""SELECT a.* FROM analysis_jobs a WHERE a.state='queued'
                AND NOT EXISTS (SELECT 1 FROM analysis_jobs p WHERE p.message_id=a.parent_id AND p.state IN ('queued','running'))
                ORDER BY a.created LIMIT 1""").fetchone()
            if not row:
                return None
            settings = {**settings_factory(), "reasoning_effort": row["requested_effort"]}
            self.db.execute("UPDATE analysis_jobs SET state='running',attempts=attempts+1,execution=?,updated=? WHERE message_id=?", (json.dumps(settings), time.time(), row["message_id"]))
            job = dict(self.db.execute("SELECT * FROM analysis_jobs WHERE message_id=?", (row["message_id"],)).fetchone())
            job["execution"] = settings
            self.notice(job["message_id"], attempt_stage(job, "analysis-started"), "阿审：开始查询分析。\n调用模型：" + group_model_label(settings) + "\n可回复本条消息并 @阿审 查询进度。")
            return job

    def restart_analysis(self, message_id, effort, prompt=None):
        """Only an explicitly requested rerun may replace a finished attempt."""
        if effort not in ("high", "xhigh", "ultra"):
            raise ValueError("unsupported reasoning effort")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT * FROM analysis_jobs WHERE message_id=?", (message_id,)).fetchone()
            if not row or row["state"] not in ("completed", "failed"):
                raise ValueError("仅能重跑已结束的查询；运行中的查询必须先确认停止")
            self.db.execute("""UPDATE analysis_jobs SET state='queued',requested_effort=?,execution=NULL,
                prompt=?,result=NULL,report=NULL,error=NULL,updated=? WHERE message_id=?""",
                (effort, row["prompt"] if prompt is None else prompt, time.time(), message_id))
            self.notice(message_id, f"analysis-requeued-attempt-{row['attempts'] + 1}",
                        f"阿审：已按你的要求重新排队查询分析，完成后回复本条消息。\n计划推理强度：{effort}")

    def analysis_context(self, job):
        context, visited, mid = [], set(), job.get("parent_id")
        while mid and mid not in visited and len(context) < 6:
            visited.add(mid)
            row = self.db.execute("SELECT * FROM analysis_jobs WHERE message_id=? AND chat_id=? AND sender_id=?", (mid, job["chat_id"], job["sender_id"])).fetchone()
            if not row:
                break
            if row["state"] == "completed":
                context.append({"question": row["prompt"], "answer": row["result"]})
            mid = row["parent_id"]
        return list(reversed(context))

    def complete_analysis(self, job, answer, report):
        with self.db:
            changed = self.db.execute("UPDATE analysis_jobs SET state='completed',result=?,report=?,error=NULL,updated=? WHERE message_id=? AND attempts=? AND state='running'", (answer, str(report), time.time(), job["message_id"], job["attempts"])).rowcount
            if not changed:
                return
            header = "阿审：查询分析完成。\n调用模型：" + group_model_label(job.get("execution"))
            parts = [answer[n:n + 3500] for n in range(0, len(answer), 3500)]
            for index, part in enumerate(parts, 1):
                label = header if index == 1 else "阿审：查询分析结果（续）"
                if len(parts) > 1:
                    label += f"\n第 {index}/{len(parts)} 段"
                self.notice(job["message_id"], attempt_stage(job, f"analysis-result-{index:03}"), label + "\n\n" + part)

    def fail_analysis(self, job, reason):
        with self.db:
            changed = self.db.execute("UPDATE analysis_jobs SET state='failed',error=?,updated=? WHERE message_id=? AND attempts=? AND state='running'", (reason, time.time(), job["message_id"], job["attempts"])).rowcount
            if not changed:
                return
            self.notice(job["message_id"], attempt_stage(job, "analysis-failed"), f"阿审：本次查询分析未完成：{reason}。可重新 @我发送问题。\n调用模型：" + group_model_label(job.get("execution")))

    def analysis_for_query(self, query):
        if query.number is not None or query.kind not in ("progress", "model"):
            return None
        parent = self.analysis_parent(query.reply_to, query.chat_id, query.sender_id)
        if parent:
            return parent
        row = self.db.execute("""SELECT * FROM analysis_jobs WHERE chat_id=? AND sender_id=?
            ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END,created DESC LIMIT 1""", (query.chat_id, query.sender_id)).fetchone()
        return dict(row) if row else None
