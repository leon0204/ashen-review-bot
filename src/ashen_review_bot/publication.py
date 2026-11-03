"""Publish only validated reports, with durable write intents and read-back receipts."""
import asyncio
import hashlib
import json
import re
import time

from . import cnb
from .events import parse_url
from .process import ProcessFailure
from .review import Reviewer, validate_result
from .runtime import effort_label, model_label
from .attribution import load_attribution, pr_attribution

MARKER = re.compile(r"<!-- agnes-pr-risk-review head=([0-9a-f]{40})(?: supersedes=([^\s>]+))? -->")


def comment_body(result, execution, attribution=None):
    report = result["report"].strip()
    if any(match[0] != result["head_sha"] for match in MARKER.findall(report)):
        raise ProcessFailure("报告中含有不同 head 的评论标记，未发布")
    report = MARKER.sub("", report).strip()
    if re.search(r"/(?:Users|home|private/var|var/folders)/|(?i:Bearer\s+[A-Za-z0-9._-]{12,}|(?:token|secret|password)\s*[:=]\s*['\"]?[A-Za-z0-9_-]{16,})", report):
        raise ProcessFailure("报告包含本机绝对路径或疑似凭据，未发布；完整报告保留在本机")
    body = (f"## 自动审查结果\n\n代码层面建议：{result['verdict']}\n\n"
            f"调用模型：{model_label(execution)}\n\nbase: `{result['base_sha']}`\nhead: `{result['head_sha']}`\n\n{report}")
    if attribution:
        body += "\n\n" + pr_attribution(attribution)
    digest = hashlib.sha256(body.encode()).hexdigest()
    return body + (f"\n\n<!-- ashen-review-bot report={digest} -->"
                   f"\n<!-- agnes-pr-risk-review head={result['head_sha']} -->")


def active_comments(comments, head):
    marked, superseded = [], set()
    for comment in comments:
        if not isinstance(comment, dict) or not isinstance(comment.get("body"), str):
            continue
        for found_head, prior in MARKER.findall(comment["body"]):
            if found_head == head:
                marked.append(comment)
                if prior:
                    superseded.add(prior)
                break
    return [item for item in marked if str(item.get("id")) not in superseded]


def verified_approval(response, config, job, result):
    if not isinstance(response, dict):
        return False
    readback = response.get("review_readback") or {}
    return (response.get("status") == "review_submitted" and response.get("decision") == "approve"
            and response.get("repo") == config.allowed_repo and response.get("number") == job["number"]
            and all(response.get(key) == result["head_sha"] for key in
                    ("expected_head_sha", "observed_head_sha_before", "observed_head_sha_after"))
            and response.get("post_attempted") is True and response.get("race_detected") is False
            and response.get("merge_performed") is False and readback.get("state") == "approved"
            and isinstance(readback.get("id"), str) and bool(readback["id"])
            and isinstance(readback.get("reviewer_username"), str) and bool(readback["reviewer_username"]))


class Publisher:
    def __init__(self, config):
        self.config = config

    def journal_path(self, job):
        # Keep write receipts outside the Codex child's writable run workspace.
        directory = self.config.data_dir / "publications"
        directory.mkdir(exist_ok=True, mode=0o700)
        key = hashlib.sha256(f"{job['message_id']}:{job['attempts']}".encode()).hexdigest()
        return directory / f"{key}.json"

    async def run(self, job):
        scoped = self.config.for_url(job["url"])
        if scoped.allowed_repo != self.config.allowed_repo:
            return await Publisher(scoped).run(job)
        run = Reviewer(self.config).run_path(job)
        journal = self.journal_path(job)
        state = {"comment": "not_posted", "approval": "not_submitted"}

        def save():
            state["updated"] = time.time()
            temporary = journal.with_suffix(".tmp")
            temporary.write_text(json.dumps(state, ensure_ascii=False))
            temporary.replace(journal)

        try:
            if journal.exists():
                state = json.loads(journal.read_text())
                if state.get("finished"):
                    return state
            if not self.config.auto_comment:
                return {**state, "error": "未启用自动评论"}
            url, number = parse_url(job["url"], self.config.allowed_repo)
            if number != job["number"] or url != job["url"]:
                raise ProcessFailure("发布目标不匹配")
            result = json.loads((run / "validated.json").read_text())
            packet = json.loads((run / "packet.json").read_text())
            validate_result(result, packet["pull"]["base"]["sha"], packet["pull"]["head"]["sha"], packet["changed_files"])
            if packet["url"] != job["url"] or json.loads(job["result"]) != result:
                raise ProcessFailure("发布结果与已完成任务不一致")
            execution = json.loads(job["execution"]) if isinstance(job.get("execution"), str) else job.get("execution")
            attribution = load_attribution(self.config, job, result) if self.config.notify_risk_authors else None
            body = comment_body(result, execution, attribution)
            async with asyncio.timeout(240):
                async with cnb.session(self.config) as sess:
                    names = {tool.name for tool in (await sess.list_tools()).tools}

                    async def fresh():
                        pull = cnb.validate(await cnb.call(sess, "cnb_get_pull", {"repo": self.config.allowed_repo, "number": number}), self.config, number)
                        if (pull["state"] != "open" or pull["base"]["sha"] != result["base_sha"]
                                or pull["head"]["sha"] != result["head_sha"]):
                            raise ProcessFailure("PR 状态或 base/head 已变化，停止后续发布与评审操作")

                    await fresh()
                    comments = await cnb.comments_for(sess, self.config, number)
                    active = active_comments(comments, result["head_sha"])
                    same = [item for item in active if item["body"].strip() == body.strip() and item.get("id") is not None]
                    if same:
                        # Existing conclusions do not veto a new completed review.
                        # Reuse a read-back copy of this exact report when available.
                        state.update(comment="posted", comment_id=str(same[-1]["id"]))
                        save()
                    elif state.get("comment") in ("sending", "unknown", "posted"):
                        state["comment"] = "unknown"
                        raise ProcessFailure("上次评论写入结果无法回读确认，停止自动重发")
                    else:
                        if "cnb_create_pull_comment" not in names:
                            raise ProcessFailure("CNB MCP 未注册评论写工具")
                        await fresh()
                        state["comment"] = "sending"
                        save()  # Commit the write intent before issuing the non-idempotent call.
                        returned_id = None
                        try:
                            created = await cnb.call(sess, "cnb_create_pull_comment", {"repo": self.config.allowed_repo, "number": number, "body": body}, publication=True)
                            if isinstance(created, dict) and created.get("id") is not None:
                                returned_id = str(created["id"])
                        except Exception:
                            # A lost response may still have created the comment. Read; never resend.
                            pass
                        readback = await cnb.comments_for(sess, self.config, number)
                        found = [item for item in active_comments(readback, result["head_sha"])
                                 if item.get("id") is not None and item["body"].strip() == body.strip()
                                 and (returned_id is None or str(item["id"]) == returned_id)]
                        if len(found) != 1:
                            state["comment"] = "unknown"
                            raise ProcessFailure("评论发布结果未确认，已停止自动重发及通过评审")
                        state.update(comment="posted", comment_id=str(found[0]["id"]))
                        save()

                    await fresh()
                    if not self.config.auto_approve or result["verdict"] != "建议合入":
                        state["reason"] = "结论不为「建议合入」，未提交通过评审" if self.config.auto_approve else "未启用自动完成评审"
                    elif state.get("approval") in ("sending", "unknown"):
                        state["approval"] = "unknown"
                        raise ProcessFailure("上次通过评审的提交结果未确认，停止自动重复提交")
                    elif state.get("approval") != "approved":
                        if "cnb_approve_pull" not in names:
                            raise ProcessFailure("评论已发布，但 CNB MCP 未注册通过评审工具")
                        await fresh()
                        state["approval"] = "sending"
                        save()
                        response = await cnb.call(sess, "cnb_approve_pull", {
                            "repo": self.config.allowed_repo, "number": number,
                            "expected_head_sha": result["head_sha"],
                            "body": f"阿审完整审查通过；base={result['base_sha']}；head={result['head_sha']}；报告 comment {state['comment_id']}。",
                        }, publication=True)
                        if verified_approval(response, self.config, job, result):
                            state.update(approval="approved", review_id=response["review_readback"]["id"])
                        else:
                            state["approval"] = "rejected" if isinstance(response, dict) and response.get("status") == "rejected" and response.get("post_attempted") is False else "unknown"
                            raise ProcessFailure("通过评审未得到成功回读，已停止自动重复提交")
        except asyncio.CancelledError:
            raise  # The on-disk intent is reconciled on the next service startup.
        except Exception as exc:
            state["error"] = str(exc) if isinstance(exc, ProcessFailure) else f"发布执行异常（{type(exc).__name__}）"
            if state.get("comment") == "sending":
                state["comment"] = "unknown"
            if state.get("approval") == "sending":
                state["approval"] = "unknown"
        state["finished"] = True
        save()
        return state


def publication_reply(job, result):
    comment = {"posted": "已评论到 PR 并回读确认", "not_posted": "未发布到 PR", "unknown": "PR 评论结果未确认，未自动重发"}.get(result.get("comment"), "PR 评论结果未确认")
    approval = {"approved": "已完成评审（通过），并回读确认", "not_submitted": "未提交通过评审",
                "rejected": "通过评审被拒绝", "unknown": "通过评审结果未确认，未自动重复提交"}.get(result.get("approval"), "通过评审结果未确认")
    lines = [f"阿审：PR #{job['number']} 发布结果", "推理强度：" + effort_label(job.get("execution")), "报告：" + comment, "评审：" + approval]
    for key in ("reason", "error"):
        if result.get(key):
            lines.append(result[key])
    lines += ["未执行合并。", job["url"]]
    return "\n".join(lines)
