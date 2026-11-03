"""Publish an explicit human confirmation through the parent's registered CNB MCP."""
import asyncio
import hashlib
import json
import time

from . import cnb
from .attribution import load_identity_records
from .events import parse_url
from .process import ProcessFailure
from .publication import verified_approval


def requester_identity(config, sender_id, members):
    records = load_identity_records(config.identity_map)
    matching = [record for record in records if record.get("lark_open_id") == sender_id]
    identities = {(r.get("name", ""), r.get("cnb_username", "")) for r in matching}
    if len(identities) != 1:
        raise ProcessFailure("发起人的飞书与 CNB 身份映射缺失或有冲突，未提交通过评审；请先补充已核验的身份映射")
    name, username = identities.pop()
    if not name or not username or members.get(sender_id) != name:
        raise ProcessFailure("发起人的群成员身份或 CNB 账号未通过核验，未提交通过评审")
    if any(r.get("cnb_username") == username and r.get("lark_open_id") != sender_id for r in records):
        raise ProcessFailure("CNB 账号对应多名成员，未提交通过评审")
    return {"name": name, "cnb_username": username, "lark_open_id": sender_id}


def confirmation_body(job, actor, snapshot):
    marker = hashlib.sha256(job["message_id"].encode()).hexdigest()
    return (f"@{actor['cnb_username']} 已确认上述无阻断事件，允许通过合并。\n\n"
            "本次为人工确认，未重新运行自动代码审查。\n\n"
            f"base: `{snapshot['base_sha']}`\nhead: `{snapshot['head_sha']}`\n\n"
            f"<!-- ashen-manual-approval request={marker} -->")


class ManualApprover:
    def __init__(self, config, store, lark):
        self.config, self.store, self.lark = config, store, lark

    async def run(self, job):
        state = json.loads(job["result"])
        if state.get("finished"):
            return state
        state.setdefault("comment", "not_posted")
        state.setdefault("approval", "not_submitted")

        def save():
            state["updated"] = time.time()
            self.store.save_approval(job, state)

        try:
            if not self.config.manual_approval_enabled:
                raise ProcessFailure("未启用群内人工确认通过功能")
            if job["chat_id"] != self.config.chat_id:
                raise ProcessFailure("人工确认请求不属于允许群")
            config = self.config.for_url(job["url"])
            url, number = parse_url(job["url"], config.allowed_repo)
            if url != job["url"] or number != job["number"]:
                raise ProcessFailure("人工确认目标不匹配")
            context = {key: job[key] for key in ("message_id", "chat_id", "sender_id", "url", "number")}
            if state.get("context", context) != context:
                raise ProcessFailure("人工确认记录与原请求不一致")
            state["context"] = context
            async with asyncio.timeout(240):
                actor = requester_identity(config, job["sender_id"], await self.lark.members())
                if state.get("actor", actor) != actor:
                    raise ProcessFailure("发起人的身份映射已变化，请重新确认")
                state["actor"] = actor
                async with cnb.session(config, required_tools=cnb.READ_TOOLS | cnb.PUBLICATION_TOOLS) as sess:
                    async def fresh():
                        pull = cnb.validate(await cnb.call(sess, "cnb_get_pull", {"repo": config.allowed_repo, "number": number}), config, number)
                        if pull["state"] != "open":
                            raise ProcessFailure("PR 已关闭或合并，停止人工确认通过")
                        current = {f"{side}_sha": pull[side]["sha"] for side in ("base", "head")}
                        if state.get("snapshot", current) != current:
                            raise ProcessFailure("PR 的 base/head 已变化，停止后续操作；请核对新版本后重新发送 pass 或 lgtm")
                        return current

                    snapshot = await fresh()
                    if "snapshot" not in state:
                        state["snapshot"] = snapshot
                        save()  # This request can never silently approve a later version.
                    body = confirmation_body(job, actor, snapshot)
                    comments = await cnb.comments_for(sess, config, number)
                    same = [c for c in comments if c.get("body") == body and c.get("id") is not None]
                    if len(same) > 1:
                        state["comment"] = "unknown"
                        raise ProcessFailure("发现多条相同确认评论，停止自动提交通过评审")
                    if same:
                        state.update(comment="posted", comment_id=str(same[0]["id"]))
                        save()
                    elif state["comment"] in ("sending", "unknown", "posted"):
                        state["comment"] = "unknown"
                        raise ProcessFailure("上次确认评论结果无法回读，未重复写入或提交通过评审")
                    else:
                        await fresh()
                        state["comment"] = "sending"
                        save()  # Durable intent before every non-idempotent write.
                        returned_id = None
                        try:
                            response = await cnb.call(sess, "cnb_create_pull_comment",
                                {"repo": config.allowed_repo, "number": number, "body": body}, publication=True)
                            if isinstance(response, dict) and response.get("id") is not None:
                                returned_id = str(response["id"])
                        except Exception:
                            pass  # A timeout can still have written; only read back now.
                        comments = await cnb.comments_for(sess, config, number)
                        found = [c for c in comments if c.get("body") == body and c.get("id") is not None
                                 and (returned_id is None or str(c["id"]) == returned_id)]
                        if len(found) != 1:
                            state["comment"] = "unknown"
                            raise ProcessFailure("确认评论未得到唯一回读，未提交通过评审；不会自动重复评论")
                        state.update(comment="posted", comment_id=str(found[0]["id"]))
                        save()

                    await fresh()
                    if state["approval"] in ("sending", "unknown"):
                        state["approval"] = "unknown"
                        raise ProcessFailure("上次通过评审的结果未确认，停止自动重复提交")
                    if state["approval"] != "approved":
                        state["approval"] = "sending"
                        save()
                        response = await cnb.call(sess, "cnb_approve_pull", {
                            "repo": config.allowed_repo, "number": number, "expected_head_sha": snapshot["head_sha"],
                            "body": (f"依据 @{actor['cnb_username']} 的人工确认提交通过评审，未重新运行自动代码审查；"
                                     f"base={snapshot['base_sha']}；head={snapshot['head_sha']}；确认 comment {state['comment_id']}。"),
                        }, publication=True)
                        if not verified_approval(response, config, job, snapshot):
                            state["approval"] = ("rejected" if isinstance(response, dict) and response.get("status") == "rejected"
                                                 and response.get("post_attempted") is False else "unknown")
                            raise ProcessFailure("通过评审未得到成功回读，停止自动重复提交")
                        state.update(approval="approved", review_id=response["review_readback"]["id"])
                        save()
                        await fresh()  # The MCP guards head; also recheck base after its write.
        except asyncio.CancelledError:
            raise  # Restart uses the persisted intents and immutable version binding.
        except Exception as exc:
            state["error"] = (str(exc) if isinstance(exc, ProcessFailure) else "人工确认处理超时" if isinstance(exc, TimeoutError)
                              else f"人工确认执行异常（{type(exc).__name__}）")
            for step in ("comment", "approval"):
                if state[step] == "sending":
                    state[step] = "unknown"
        state["finished"] = True
        save()
        return state


def approval_reply(job, result):
    actor = result.get("actor", {})
    lines = [f"阿审：PR #{job['number']} 人工确认结果", job["url"]]
    if actor:
        lines.append(f"发起人：{actor['name']}（CNB @{actor['cnb_username']}）")
    lines.append("评论：" + {"posted": "已发布并回读确认", "unknown": "结果未确认，未自动重发"}.get(result.get("comment"), "未发布"))
    lines.append("评审：" + {"approved": "已提交通过评审并回读确认", "unknown": "结果未确认，未自动重复提交",
                            "rejected": "平台未接受通过评审"}.get(result.get("approval"), "未提交通过评审"))
    if result.get("snapshot"):
        lines.append("确认版本 head：" + result["snapshot"]["head_sha"])
    if result.get("error"):
        lines.append("原因：" + result["error"])
    lines.append("本次依据发起人的人工确认，未运行 review，未执行合并。")
    return "\n".join(lines)
