"""Durable form ownership and a single deployment queue; ambiguous writes never replay."""
from contextlib import contextmanager
import hashlib
import json
import re
import time

from .deploy_catalog import ENVIRONMENTS, MODES, valid_branch, valid_image_tag
from .deploy_cards import FORM_VERSION
from .deploy_progress import deployment_summary

ACTIVE = ("catalog_queued", "catalog_loading", "services_queued", "services_loading", "queued",
          "preflight", "build_intent", "building", "built", "deploy_intent", "deploying")


class DeployStore:
    @contextmanager
    def deployment_transaction(self):
        if self.db.in_transaction:
            yield
        else:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                yield

    def init_deployments(self):
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS deploy_jobs (
          message_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, sender_id TEXT NOT NULL,
          state TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
          data TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS deploy_events (event_id TEXT PRIMARY KEY);
        """)

    def deployment(self, message_id):
        row = self.db.execute("SELECT * FROM deploy_jobs WHERE message_id=?", (message_id,)).fetchone()
        if row:
            result = dict(row)
            result["data"] = json.loads(result["data"])
            return result

    def deployment_authorized(self, job, config):
        route = self.db.execute("SELECT * FROM message_routes WHERE message_id=?", (job["message_id"],)).fetchone()
        return bool(route and route["chat_id"] == job["chat_id"] and route["sender_id"] == job["sender_id"]
                    and config.deployment_route_allowed(dict(route)))

    def enqueue_deployment(self, req, maximum):
        with self.deployment_transaction():
            if self.db.execute("SELECT 1 FROM outbox WHERE message_id=? UNION ALL SELECT 1 FROM deploy_jobs WHERE message_id=?", (req.message_id,) * 2).fetchone():
                return False
            count = self.db.execute("SELECT count(*) FROM deploy_jobs WHERE state NOT IN ('completed','failed','unknown','expired') AND updated>?", (time.time() - 1800,)).fetchone()[0]
            if count >= maximum:
                self.notice(req.message_id, "deploy-rejected", "阿审：发布请求过多，请稍后再发「cicd」。")
                return False
            now = time.time()
            self.db.execute("INSERT INTO deploy_jobs VALUES (?,?,?,'catalog_queued',0,?,?,?)",
                            (req.message_id, req.chat_id, req.sender_id, json.dumps({"query": "pavo", "mode": req.mode}), now, now))
            return True

    def deployment_state(self, job, state, **data):
        job["data"].update(data)
        job["state"] = state
        job["updated"] = time.time()
        with self.deployment_transaction():
            self.db.execute("UPDATE deploy_jobs SET state=?,data=?,updated=? WHERE message_id=?",
                            (state, json.dumps(job["data"], ensure_ascii=False), job["updated"], job["message_id"]))
            if state in ("queued", "build_intent", "building", "built", "deploy_intent"):
                service = job["data"].get("active_service") if state == "deploy_intent" else None
                self.deployment_notice(job, state + ("-" + service if service else ""),
                                       deployment_summary(job) + ("\n我会在关键节点向本会话通知进度。" if state == "queued" else ""))

    def deployment_notice(self, job, key, body):
        with self.deployment_transaction():
            for index, start in enumerate(range(0, len(body), 3500)):
                self.notice(job["message_id"], f"deploy-progress-{key}-{index}", body[start:start + 3500])

    def deployment_for_query(self, query):
        params = [query.chat_id, query.sender_id]
        target = ""
        if query.reply_to:
            target = " AND (d.message_id=? OR EXISTS (SELECT 1 FROM outbox o WHERE o.message_id=d.message_id AND o.sent_id=?))"
            params.extend([query.reply_to, query.reply_to])
        row = self.db.execute("SELECT d.message_id FROM deploy_jobs d WHERE d.chat_id=? AND d.sender_id=?" + target +
                              " ORDER BY d.created DESC LIMIT 1", params).fetchone()
        return self.deployment(row[0]) if row else None

    def deployment_form(self, job, state, card, **data):
        job["revision"] += 1
        with self.deployment_transaction():
            self.deployment_state(job, state, **data, form_version=FORM_VERSION, form_expires=time.time() + 1800)
            self.db.execute("UPDATE deploy_jobs SET revision=? WHERE message_id=?", (job["revision"], job["message_id"]))
            self.notice(job["message_id"], f"deploy-form-{job['revision']}", json.dumps(card, ensure_ascii=False), "deploy_card")

    def deployment_finished(self, job, state, reason=""):
        with self.deployment_transaction():
            self.deployment_state(job, state, error=reason)
            data = job["data"]
            only = data.get("mode") == "deploy_only"
            label = ("部署完成" if only else "构建和部署完成") if state == "completed" else ("本次部署未完成" if only else "本次构建部署未完成")
            lines = ["阿审：" + label]
            for key, name in (("branch", "分支"), ("environment", "环境")):
                if data.get(key):
                    lines.append(f"{name}：{ENVIRONMENTS[data[key]][0] if key == 'environment' else data[key]}")
            if reason:
                lines.append("原因：" + reason)
            results = data.get("results") or ([data] if data.get("service") else [])
            labels = {"pending": "未执行", "preflight": "预检查", "build_intent": "构建结果未确认",
                      "building": "构建结果未确认", "built": "构建完成，未部署", "deploy_intent": "部署结果未确认",
                      "deploying": "部署结果未确认", "completed": "部署完成" if only else "构建和部署完成",
                      "image_supplied": "指定镜像，尚未部署"}
            for result in results:
                lines.append("\n" + result["service"] + " · " + labels.get(result.get("state", state), "未完成"))
                if result.get("image_tag"):
                    lines.append("镜像 tag：" + result["image_tag"])
                if result.get("build_url"):
                    lines.append("构建：" + result.get("child_build_url", result["build_url"]))
                if result.get("deploy_url"):
                    lines.append("部署：" + result["deploy_url"])
                if result.get("deploy_run"):
                    lines.append("执行编号：#" + str(result["deploy_run"]))
            if state == "unknown":
                lines.append("执行结果尚未确认，已停止自动重发，请先核对页面记录。")
            body = "\n".join(lines)
            for index, start in enumerate(range(0, len(body), 3500)):
                stage = "deploy-final" if index == 0 else f"deploy-final-{index:03d}"
                self.notice(job["message_id"], stage, body[start:start + 3500])

    def accept_deploy_card(self, event, config):
        if (not isinstance(event, dict) or event.get("type") != "card.action.trigger"
                or not isinstance(event.get("operator_id"), str) or event.get("host") != "im_message"
                or event.get("action_tag") != "button"):
            return False
        owner = event["operator_id"]
        eid = event.get("event_id")
        if not isinstance(eid, str) or not 1 <= len(eid) <= 200:
            return False
        try:
            form = json.loads(event.get("form_value", ""))
        except (ValueError, TypeError):
            return False
        if not isinstance(form, dict):
            return False
        with self.deployment_transaction():
            row = self.db.execute("""SELECT d.message_id FROM deploy_jobs d JOIN outbox o USING(message_id)
                WHERE o.sent_id=? AND o.kind='deploy_card' AND o.state='sent'
                  AND o.stage='deploy-form-' || d.revision AND d.chat_id=? AND d.sender_id=?""",
                (event.get("message_id"), event.get("chat_id"), owner)).fetchone()
            if not row or self.db.execute("SELECT 1 FROM deploy_events WHERE event_id=?", (eid,)).fetchone():
                return False
            job = self.deployment(row[0])
            if not self.deployment_authorized(job, config) or job["state"] not in ("choose_branch", "form"):
                return False
            self.db.execute("INSERT INTO deploy_events VALUES (?)", (eid,))
            if time.time() > job["data"].get("form_expires", 0):
                self.deployment_finished(job, "expired", "表单已过期，请重新发送「cicd」或「deploy」。")
                return True
            action = event.get("action_name")
            data = job["data"]
            branch = form.get("branch")
            selected = form.get("selected_services", [])
            if selected is None:
                selected = []
            env, silent = form.get("environment"), form.get("silent")
            mode = form.get("mode")
            tag = form.get("image_tag", "")
            tag = tag.strip() if isinstance(tag, str) else tag
            query = form.get("branch_query", data.get("query", ""))
            branch_valid = valid_branch(branch) and branch in data.get("shown_branches", []) and branch in data.get("branches", {})
            valid = (job["state"] == "form" and data.get("form_version") == FORM_VERSION
                     and isinstance(mode, str) and mode in MODES and (mode == "deploy_only" or branch_valid)
                     and isinstance(tag, str) and len(tag) <= 128
                     and isinstance(selected, list) and len(selected) <= 64
                     and all(isinstance(s, str) and re.fullmatch(r"kw-[a-z0-9-]+-service", s)
                             and s in data.get("services", []) for s in selected)
                     and len(selected) == len(set(selected)) and type(silent) is bool
                     and isinstance(query, str) and len(query) <= 100
                     and (env is None or env == "" or isinstance(env, str) and env in ENVIRONMENTS))
            if valid and action in ("refresh", "deploy") and (action == "refresh" or selected and env in ENVIRONMENTS):
                if action == "deploy" and mode == "deploy_only" and not valid_image_tag(tag):
                    self.notice(job["message_id"], "deploy-invalid-" + hashlib.sha256(eid.encode()).hexdigest()[:12],
                                "阿审：仅部署需要填写有效镜像 tag（最多 128 位字母、数字、下划线、点和短横线）；不要填写服务名、冒号或完整镜像地址。未执行部署。")
                    return False
                updates = dict(branch=branch if branch_valid else data.get("branch"),
                               sha=data["branches"][branch] if branch_valid else data.get("sha"), selected_services=selected,
                               environment=env or None, silent=silent, query=query.strip(), mode=mode, image_tag=tag)
                if action == "deploy":
                    updates["submitted"] = time.time()
                    if mode == "deploy_only":
                        updates.update(branch=None, sha=None)
                    else:
                        updates["image_tag"] = ""
                self.deployment_state(job, "catalog_queued" if action == "refresh" else "queued", **updates)
                return True
            self.notice(job["message_id"], "deploy-invalid-" + hashlib.sha256(eid.encode()).hexdigest()[:12], "阿审：表单参数不完整或不在允许选项中，未开始构建，请重新选择后提交。")
            return False

    def claim_deployment(self):
        with self.deployment_transaction():
            if self.get("paused", False):
                return None
            row = self.db.execute("SELECT message_id FROM deploy_jobs WHERE state IN ('catalog_queued','services_queued','queued') ORDER BY updated LIMIT 1").fetchone()
            if row:
                job = self.deployment(row[0])
                self.deployment_state(job, {"catalog_queued": "catalog_loading", "services_queued": "services_loading", "queued": "preflight"}[job["state"]])
                return job

    def recover_deployments(self):
        # No automatic replay of a build or click whose outcome is uncertain.
        for row in self.db.execute("SELECT message_id FROM deploy_jobs").fetchall():
            job = self.deployment(row[0])
            state = job["state"]
            if state in ("choose_branch", "form") and job["data"].get("form_version") != FORM_VERSION:
                # Upgrade only unexpired drafts; old card revisions never authorize the new form.
                self.deployment_state(job, "catalog_queued" if job["data"].get("form_expires", 0) > time.time() else "expired")
            elif state in ("catalog_loading", "services_loading", "preflight"):
                self.deployment_state(job, {"catalog_loading": "catalog_queued", "services_loading": "services_queued", "preflight": "queued"}[state])
            elif state in ("build_intent", "building", "built", "deploy_intent", "deploying"):
                self.deployment_finished(job, "unknown", "服务在执行期间中断；未重复触发构建或部署。")

    def deployment_busy(self):
        return bool(self.db.execute("SELECT 1 FROM deploy_jobs WHERE state IN (" + ",".join("?" for _ in ACTIVE) + ") LIMIT 1", ACTIVE).fetchone())
