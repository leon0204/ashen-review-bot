"""lark-cli 1.0.91 的扁平 im.message.receive_v1 schema。"""
from dataclasses import dataclass
import re
from urllib.parse import urlsplit

from .conversation import conversation_kind


@dataclass(frozen=True)
class Request:
    message_id: str
    chat_id: str
    sender_id: str
    url: str
    number: int
    reasoning_effort: str | None = None
    review_message: str = ""
    review_notes: str = ""


@dataclass(frozen=True)
class ApprovalRequest:
    message_id: str
    chat_id: str
    sender_id: str
    url: str
    number: int


@dataclass(frozen=True)
class Query:
    message_id: str
    chat_id: str
    sender_id: str
    kind: str
    number: int | None = None
    reply_to: str | None = None
    url: str | None = None


@dataclass(frozen=True)
class AnalysisRequest:
    message_id: str
    chat_id: str
    sender_id: str
    prompt: str
    reasoning_effort: str | None = None
    reply_to: str | None = None


@dataclass(frozen=True)
class EffortCommand:
    message_id: str
    chat_id: str
    sender_id: str
    reasoning_effort: str


@dataclass(frozen=True)
class InvalidRequest:
    message_id: str
    chat_id: str
    sender_id: str
    reason: str


@dataclass(frozen=True)
class DeploymentRequest:
    message_id: str
    chat_id: str
    sender_id: str
    mode: str = "build_deploy"


EFFORT_HELP = "阿审：审查设置无效或存在冲突，请只选择一个有效设置。本条请求未执行。"
MISSING_PR_HELP = "阿审：要帮你 review 代码吗？请 @我并附上完整 PR 链接，我就可以开始审查。"
URL_PATTERN = r"https?://[^\s<>\[\]（）。，！；\"']+"


def requested_effort(text):
    explicit = re.findall(r"(?i)(?:推理强度|reasoning_effort|effort)\s*[:：=]?\s*([a-z0-9_-]+)", text)
    named = re.findall(r"(?i)(?<![a-z0-9_-])(high|xhigh|ultra)(?![a-z0-9_-])", text)
    values = {value.lower() for value in explicit + named}
    if any(value not in ("high", "xhigh", "ultra") for value in values) or len(values) > 1:
        raise ValueError(EFFORT_HELP)
    if re.search(r"(?i)推理强度|reasoning_effort|\beffort\b", text) and not explicit:
        raise ValueError(EFFORT_HELP)
    return next(iter(values), None)


def parse_url(url: str, allowed_repo) -> tuple[str, int]:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != "cnb.cool" or parsed.query or parsed.fragment:
        raise ValueError("仅接受允许仓库的 HTTPS CNB PR 完整链接")
    match = re.fullmatch(r"/([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)/-/pulls/([1-9][0-9]*)(?:/diff)?/?", parsed.path)
    allowed = {allowed_repo} if isinstance(allowed_repo, str) else set(allowed_repo)
    if not match or match[1] not in allowed or any(p in (".", "..") for p in match[1].split("/")):
        raise ValueError("仓库或 PR 路径不在允许范围")
    return f"https://cnb.cool/{match[1]}/-/pulls/{int(match[2])}", int(match[2])


def review_notes(prompt, urls):
    """Separate task notes for queue matching; always forward the full message too."""
    notes = prompt
    for url in sorted(urls, key=len, reverse=True):
        notes = notes.replace(url, "")
    notes = notes.strip(" \t\r\n,，。!！")
    notes = re.sub(r"(?i)^(?:(?:hi|hello|请|帮我|帮忙|麻烦|你好)[，,\s]*)*(?:review|reiview|reveiw|reivew|reviwe|审查|审阅)(?![a-z])", "", notes)
    # Only remove explicit strength controls at the end, not words inside prose.
    notes = re.sub(r"(?i)(?:^|[\s,，;；:：])(?:(?:推理强度|reasoning_effort|effort)\s*[:：=]?\s*)?(?:high|xhigh|ultra)[\s,，;；。.!！?？]*$", "", notes)
    return notes.strip(" \t\r\n,，;；:：。.!！?？")


def parse_event(event: dict, config) -> Request | ApprovalRequest | Query | AnalysisRequest | EffortCommand | InvalidRequest | None:
    if not isinstance(event, dict) or event.get("type") != "im.message.receive_v1":
        return None
    chat_id = event.get("chat_id")
    private = event.get("chat_type") == "p2p"
    if private:
        if (not config.private_user_allowed(event.get("sender_id"))
                or not isinstance(chat_id, str) or not re.fullmatch(r"oc_[A-Za-z0-9]+", chat_id)
                or chat_id == config.chat_id):
            return None
    elif chat_id != config.chat_id or event.get("chat_type") != "group":
        return None
    if event.get("sender_type") != "user" or event.get("sender_id") == config.bot_open_id:
        return None
    if not re.fullmatch(r"ou_[A-Za-z0-9]+", str(event.get("sender_id", ""))):
        return None
    mentions = event.get("mentions") if isinstance(event.get("mentions"), list) else []
    if not private and not any(isinstance(m, dict) and m.get("id") == config.bot_open_id for m in mentions):
        return None
    if event.get("message_type") not in ("text", "post"):
        return None
    content = event.get("content")
    if not isinstance(content, str) or len(content) > 20000:
        return None
    mid = event.get("message_id", "")
    if not isinstance(mid, str) or not re.fullmatch(r"om_[A-Za-z0-9]+", mid):
        return None
    prompt = content
    for mention in mentions:
        if isinstance(mention, dict) and mention.get("id") == config.bot_open_id:
            for name in (mention.get("key"), "@" + str(mention.get("name", ""))):
                if isinstance(name, str) and len(name) > 1:
                    prompt = prompt.replace(name, "")
    prompt = prompt.strip()
    deploy_command = prompt.strip("。.!！ ").casefold()
    if deploy_command in ("cicd", "ci/cd", "构建部署", "构建并部署", "部署服务", "发布服务", "发布表单", "deploy", "仅部署", "只部署", "部署已有镜像"):
        return DeploymentRequest(mid, chat_id, event["sender_id"],
                                 "deploy_only" if deploy_command in ("deploy", "仅部署", "只部署", "部署已有镜像") else "build_deploy")
    if not prompt:
        return Query(mid, chat_id, event["sender_id"], "help")
    reply_to = event.get("reply_to") or event.get("root_id")
    if not isinstance(reply_to, str) or not re.fullmatch(r"om_[A-Za-z0-9]+", reply_to):
        reply_to = None
    if (re.fullmatch(r"(?i)(?:(?:查询|查看)\s*)?(?:构建部署|构建|部署|发布)\s*(?:进度|状态|status)[。.!！?？\s]*", prompt)
            or re.fullmatch(r"(?i)(?:cicd|ci/cd|deploy)\s+status[。.!！?？\s]*", prompt)):
        return Query(mid, chat_id, event["sender_id"], "deploy_progress", reply_to=reply_to)
    # Do not accept "review" occurring only in a URL.
    request_text = re.sub(URL_PATTERN, "", content)
    command_text = re.sub(URL_PATTERN, "", prompt).strip(" \t\r\n，。!！")
    urls = set(re.findall(URL_PATTERN, content))
    urls = {u.rstrip(").,;!") for u in urls}
    def invalid_target():
        return InvalidRequest(mid, chat_id, event["sender_id"],
                              "阿审：未受理这条请求。请提供一个已支持仓库的 HTTPS CNB PR 链接（支持 /diff，不带查询参数或 #片段）。\n"
                              + "支持仓库：" + "、".join(config.repositories) + "。不同 PR 请分开发送。")
    # An exact, explicit human command is the only path that can skip review.
    # Quoted prose, negation, other mentions and review notes cannot authorize it.
    if command_text.strip(" \t\r\n,，。.!！").casefold() in ("pass", "lgtm", "确认通过"):
        if private:
            return InvalidRequest(mid, chat_id, event["sender_id"], "阿审：人工确认通过仅在已配置的群内接受真正 @我的命令；私聊未执行通过评审。")
        if not urls:
            return InvalidRequest(mid, chat_id, event["sender_id"],
                                  "阿审：请发送「@阿审 <完整 PR 链接> pass」，也支持 lgtm 或「确认通过」。此命令按发起人的人工确认评论并提交通过评审，不重新 review，不执行合并。")
        try:
            targets = {parse_url(url, config.repositories) for url in urls}
        except ValueError:
            return invalid_target()
        if len(targets) != 1:
            return invalid_target()
        url, number = targets.pop()
        return ApprovalRequest(mid, chat_id, event["sender_id"], url, number)
    suffix = r"(?:\s*(?:PR\s*#?\s*|#)[1-9][0-9]*)?"
    query_text = re.sub(r"(?i)^(?:(?:hi|hello|你好)[，,\s]+)?(?:(?:review|reiview|reveiw|reivew|reviwe)\s+)?", "", command_text)
    kind = ("progress" if re.fullmatch(r"(?i)(?:(?:查询|查看|请|帮我)\s*)?(?:(?:review|PR|审查|查询分析|查询|分析)\s*)?(?:进度|status)" + suffix, query_text) else
            "model" if re.fullmatch(r"(?i)(?:当前模型|查询模型|查看模型|什么模型|哪个模型|模型信息|查询推理强度|当前推理强度)" + suffix, query_text) else None)
    if kind:
        numbers = {int(n) for n in re.findall(r"(?i)(?:PR\s*#?\s*|#)([1-9][0-9]*)\b", request_text)}
        query_url = None
        if urls:
            try:
                targets = {parse_url(url, config.repositories) for url in urls}
            except ValueError:
                return invalid_target()
            if len(targets) != 1:
                return invalid_target()
            query_url, number = targets.pop()
            numbers.add(number)
        if len(numbers) > 1:
            return invalid_target()
        return Query(mid, chat_id, event["sender_id"], kind, next(iter(numbers), None), reply_to, query_url)
    if not urls and re.fullmatch(r"(?i)(?:设置|切换|使用)?\s*(?:推理强度|reasoning_effort|effort).*", command_text):
        try:
            effort = requested_effort(command_text)
        except ValueError:
            return InvalidRequest(mid, chat_id, event["sender_id"], EFFORT_HELP)
        if effort:
            return EffortCommand(mid, chat_id, event["sender_id"], effort)
    if not urls:
        kind = conversation_kind(command_text)
        if kind:
            return Query(mid, chat_id, event["sender_id"], kind)
    # Other prose remains read-only; only review or the exact approval command writes CNB.
    review_command = re.match(r"(?i)^(?:(?:hi|hello|请|帮我|帮忙|麻烦|你好)[，,\s]*)*(?:review|reiview|reveiw|reivew|reviwe|审查|审阅)(?![a-z])", command_text)
    bare_review = re.fullmatch(r"(?i)(?:(?:请|帮我|帮忙|麻烦)\s*)?(?:review|reiview|reveiw|reivew|reviwe|审查|审阅)(?:\s+(?:high|xhigh|ultra|推理强度\s*\S+|effort[=: ]\S+))*", command_text)
    if not review_command or (not urls and not bare_review):
        # General prose may discuss 'high' or 'effort'; only an explicit suffix is a setting.
        match = re.search(
            r"(?i)(?:^|[\s,，;；:：])(?:(?:推理强度|reasoning_effort|effort)\s*[:：=]?\s*([a-z0-9_-]+)|(high|xhigh|ultra))"
            r"[\s,，;；。.!！?？]*$", prompt)
        effort = next((v.lower() for v in match.groups() if v), None) if match else None
        if effort and effort not in ("high", "xhigh", "ultra"):
            return InvalidRequest(mid, chat_id, event["sender_id"], EFFORT_HELP)
        if match:
            prompt = prompt[:match.start()].rstrip(" \t\r\n,，;；:：")
        if not prompt:
            return Query(mid, chat_id, event["sender_id"], "help")
        return AnalysisRequest(mid, chat_id, event["sender_id"], prompt, effort, reply_to)
    if not urls:
        try:
            requested_effort(request_text)
        except ValueError:
            return InvalidRequest(mid, chat_id, event["sender_id"], EFFORT_HELP)
        return InvalidRequest(mid, chat_id, event["sender_id"], MISSING_PR_HELP)
    targets = {}
    for candidate in urls:
        try:
            url, number = parse_url(candidate, config.repositories)
            targets.setdefault((url, number), set()).add(candidate)
        except ValueError:
            continue
    if len(targets) != 1:
        return invalid_target()
    (url, number), supplied_urls = next(iter(targets.items()))
    try:
        effort = requested_effort(request_text)
    except ValueError:
        return InvalidRequest(mid, chat_id, event["sender_id"], EFFORT_HELP)
    return Request(mid, chat_id, event["sender_id"], url, number, effort, prompt, review_notes(prompt, supplied_urls))
