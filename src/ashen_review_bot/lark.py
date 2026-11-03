import json
import os
import re
from pathlib import Path

from .process import command, ProcessFailure
from .store import delivery_key


def environment():
    return {**os.environ, "LARKSUITE_CLI_NO_UPDATE_NOTIFIER": "1", "LARKSUITE_CLI_NO_SKILLS_NOTIFIER": "1"}


class Lark:
    def __init__(self, config):
        self.config = config

    async def identity(self):
        raw = await command([self.config.lark_bin, "whoami", "--as", "bot"], env=environment())
        result = json.loads(raw)
        if result.get("appId") != self.config.app_id or result.get("identity") != "bot" or not result.get("available"):
            raise ProcessFailure("当前 lark-cli 应用/机器人身份与配置不符")
        return {"app_id": result["appId"], "identity": result["identity"]}

    async def members(self):
        raw = await command([self.config.lark_bin, "im", "+chat-members-list", "--as", "user",
                             "--chat-id", self.config.chat_id, "--member-types", "user", "--page-all",
                             "--page-limit", "10", "--format", "json"], env=environment(), timeout=60)
        result = json.loads(raw)
        data = result.get("data", {})
        if result.get("ok") is not True or result.get("identity") != "user" or data.get("chat_id") != self.config.chat_id:
            raise ProcessFailure("群成员身份或群范围无法核验")
        if data.get("has_more") or data.get("truncations"):
            raise ProcessFailure("群成员列表不完整，暂不发送成员提醒")
        return {item["member_id"]: item["name"] for item in data.get("users", [])
                if re.fullmatch(r"ou_[A-Za-z0-9]+", str(item.get("member_id", ""))) and isinstance(item.get("name"), str)}

    async def credential_notice(self, url, key):
        members = await self.members()
        target = self.config.credential_contact_id
        if members.get(target) != self.config.credential_contact_name:
            raise ProcessFailure("填写提醒的成员身份未通过群成员核对")
        content = {"zh_cn": {"title": "阿审 · 定时 PR 需要填写 Token", "content": [
            [{"tag": "at", "user_id": target}, {"tag": "text", "text": " 请打开本机页面，填写你自己的 SXDevOps MCP Token："}],
            [{"tag": "a", "text": "打开 Token 填写页", "href": url}],
            [{"tag": "text", "text": f"{self.config.pr_routes_label} 定时提单已暂停。填写并验证成功后自动恢复每 {self.config.pr_interval_label}检查；已有 PR 或无变更时跳过。"}],
            [{"tag": "text", "text": "请在可访问该机器内网地址的电脑上打开。Token 填在页面里即可，不要回复到群里。本次缺失只提醒一次。"}],
        ]}}
        result = json.loads(await command([self.config.lark_bin, "im", "+messages-send", "--as", "bot",
            "--chat-id", self.config.chat_id, "--msg-type", "post", "--content", json.dumps(content, ensure_ascii=False),
            "--idempotency-key", key], env=environment(), timeout=60))
        data = result.get("data", {})
        if result.get("ok") is not True or result.get("identity") != "bot" or data.get("chat_id") != self.config.chat_id or not data.get("message_id"):
            raise ProcessFailure("群提醒发送结果无法确认")
        return data["message_id"]

    async def credential_notice_readback(self, message_id, url):
        result = json.loads(await command([self.config.lark_bin, "im", "+messages-mget", "--as", "user",
            "--message-ids", message_id, "--no-reactions", "--json"], env=environment(), timeout=60))
        if result.get("ok") is not True:
            raise ProcessFailure("群提醒回读失败")
        for message in result.get("data", {}).get("messages", []):
            if (message.get("message_id") == message_id and message.get("chat_id") == self.config.chat_id
                    and not message.get("deleted") and url in json.dumps(message.get("content"), ensure_ascii=False)):
                return True
        raise ProcessFailure("群提醒回读未找到对应填写链接")

    async def send(self, item):
        target = item.get("chat_id", self.config.chat_id)
        private = item.get("chat_type") == "p2p"
        if private:
            if (not self.config.private_user_allowed(item.get("sender_id"))
                    or not isinstance(target, str) or not re.fullmatch(r"oc_[A-Za-z0-9]+", target)
                    or target == self.config.chat_id or item["kind"] == "risk_mentions"):
                raise ProcessFailure("私聊回复目标未获授权")
        elif target != self.config.chat_id:
            raise ProcessFailure("回复目标不在允许范围")
        argv = [self.config.lark_bin, "im", "+messages-reply", "--as", "bot",
                "--message-id", item["message_id"], "--idempotency-key", delivery_key(item)]
        cwd = self.config.data_dir
        if item["kind"] == "file":
            path = Path(item["body"]).resolve()
            if self.config.data_dir not in path.parents or not path.is_file():
                raise ProcessFailure("报告附件不在数据目录内")
            cwd = path.parent
            argv += ["--file", "./" + path.name]
        elif item["kind"] == "deploy_card":
            if not self.config.deployment_route_allowed(item):
                raise ProcessFailure("发布表单的原会话未获授权")
            argv += ["--msg-type", "interactive", "--content", item["body"]]
        elif item["kind"] == "risk_mentions":
            value = json.loads(item["body"])
            allowed = set(value["verified_user_ids"])
            if any(not re.fullmatch(r"ou_[A-Za-z0-9]+", user_id) for user_id in allowed):
                raise ProcessFailure("提醒中包含未经核验的成员 ID")
            content = value["content"]
            for row in content:
                for node in row:
                    if node.get("tag") == "at":
                        if set(node) != {"tag", "user_id"} or node["user_id"] not in allowed:
                            raise ProcessFailure("提醒包含未授权的 @")
                    elif node.get("tag") == "text" and set(node) == {"tag", "text"}:
                        node["text"] = node["text"].replace("<at", "&lt;at")
                    else:
                        raise ProcessFailure("提醒包含不支持的消息元素")
            argv += ["--msg-type", "post", "--content", json.dumps({"zh_cn": {"title": "代码风险提醒", "content": content}}, ensure_ascii=False)]
        else:
            # Plain text avoids automatic remote Markdown image downloading and mentions.
            argv += ["--content", json.dumps({"text": item["body"].replace("<at", "&lt;at")}, ensure_ascii=False)]
        result = json.loads(await command(argv, cwd=cwd, env=environment(), timeout=60))
        if result.get("ok") is not True or result.get("identity") != "bot":
            raise ProcessFailure("飞书返回非成功机器人信封")
        data = result.get("data", {})
        if data.get("chat_id") != target or not data.get("message_id"):
            raise ProcessFailure("飞书回复目标或消息 ID 无法核验")
        return data["message_id"]
