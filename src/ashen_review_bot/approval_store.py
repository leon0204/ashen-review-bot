"""Human confirmations have their own durable queue; they are never review results."""
import json
import time


class ApprovalStore:
    def init_approvals(self):
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS approvals (
          message_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, sender_id TEXT NOT NULL,
          url TEXT NOT NULL, number INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
          created REAL NOT NULL, updated REAL NOT NULL, result TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS approvals_state ON approvals(state,created);
        """)

    def enqueue_approval(self, req, maximum):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("""SELECT 1 FROM outbox WHERE message_id=?
                UNION ALL SELECT 1 FROM approvals WHERE message_id=?
                UNION ALL SELECT 1 FROM requests WHERE message_id=?
                UNION ALL SELECT 1 FROM analysis_jobs WHERE message_id=?""", (req.message_id,) * 4).fetchone():
                return False
            count = self.db.execute("SELECT count(*) FROM approvals WHERE state IN ('queued','running')").fetchone()[0]
            now = time.time()
            state = "rejected" if count >= maximum else "queued"
            self.db.execute("""INSERT INTO approvals(message_id,chat_id,sender_id,url,number,state,created,updated)
                VALUES (?,?,?,?,?,?,?,?)""", (req.message_id, req.chat_id, req.sender_id, req.url, req.number, state, now, now))
            body = ("阿审：已收到人工确认。核验发起人身份和 PR 版本后，评论确认内容并提交通过评审。"
                    "本次不运行 review，不执行合并。\n" + req.url if state == "queued" else
                    "阿审：人工确认队列已满，本条未执行，请稍后重新发送。")
            self.notice(req.message_id, "approval-queued", body)
        return True

    def claim_approval(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.get("paused", False) or self.get("stop_requested", False):
                return None
            # Serialize all CNB publication writes, including automatic review reports.
            if (self.db.execute("SELECT 1 FROM approvals WHERE state='running'").fetchone()
                    or self.db.execute("SELECT 1 FROM publications WHERE state='running'").fetchone()):
                return None
            row = self.db.execute("SELECT * FROM approvals WHERE state='queued' ORDER BY created,message_id LIMIT 1").fetchone()
            if row:
                self.db.execute("UPDATE approvals SET state='running',updated=? WHERE message_id=?", (time.time(), row["message_id"]))
                return dict(row)

    def save_approval(self, job, result):
        with self.db:
            changed = self.db.execute("UPDATE approvals SET result=?,updated=? WHERE message_id=? AND state='running'",
                                      (json.dumps(result, ensure_ascii=False), time.time(), job["message_id"])).rowcount
            if changed != 1:
                raise RuntimeError("人工确认任务未处于运行状态")

    def approval_done(self, job, result, body):
        with self.db:
            changed = self.db.execute("UPDATE approvals SET state='done',result=?,updated=? WHERE message_id=? AND state='running'",
                                      (json.dumps(result, ensure_ascii=False), time.time(), job["message_id"])).rowcount
            if changed:
                self.notice(job["message_id"], "approval-result", body)
