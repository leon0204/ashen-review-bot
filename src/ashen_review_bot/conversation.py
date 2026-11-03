"""Local greeting/help replies; these never start a model or a review."""
import re


GREETING = r"(?:hi+|hello|hey|你好|您好|嗨|哈[喽啰]|在吗|在不在|早上好|早|中午好|下午好|晚上好)[呀啊哇呢嘛]?"
HELP = r"(?:help|帮助|功能|菜单|使用说明|你是谁|介绍一下|(?:你)?(?:能|可以)(?:干啥|做什么|做啥)|你有什么功能|怎么用|如何使用|怎么review)"


def conversation_kind(text):
    text = re.sub(r"\s+", "", text).strip("，,。.!！?？~～👋").casefold()
    if re.fullmatch(rf"(?:{GREETING}[，,！!。.]*)?{HELP}", text):
        return "help"
    if re.fullmatch(GREETING, text):
        return "greeting"
    return None


def conversation_reply(kind, config, private=False):
    if private:
        if kind == "greeting":
            return "嗨，我是阿审 👋\n已为你开放个人私聊，直接发问题即可，不需要 @。发「帮助」查看用法。"
        return ("阿审：个人私聊已开启。\n1. 直接发问题或资料链接，获取查询分析。\n"
                "2. 发「review + 完整 PR 链接」开始审查，报告回复本次私聊；已配置的 PR 评论及评审规则仍生效。\n"
                "3. 回复我的回答继续追问，发「查询进度」或「当前模型」查看状态。\n"
                "4. 请求末尾可加 high、xhigh 或 ultra；私聊强度设置与群聊独立。\n"
                + ("5. 发「cicd」打开发布表单，发「deploy」仅部署已有镜像；支持多选服务，关键节点主动通知，发「cicd status」查看进度。中文「构建部署 / 仅部署 / 部署进度」也支持。\n" if config.deployment_enabled else "") +
                "人工确认 pass/lgtm/确认通过仍仅接受已配置群里的 @命令。不会自动合并代码。")
    if kind == "greeting":
        return ("嗨，我是阿审 👋\n"
                "我可以 review PR，也能把你的查询分析问题交给 Codex，读取飞书资料、源码和日志后回复。\n"
                "直接 @我说问题；例如「帮我查询这个飞书表里的 PAVO-BUG-0234，分析问题和解决方案」。\n"
                "发「@阿审 帮助」可以查看完整用法。")
    lines = ["阿审：我主要能帮你做这些：",
             "1. 审查 PR：@阿审 review + PR 链接，可附重点、背景或忽略项及原因；完整消息交给 Codex，仅本轮生效，忽略事项在报告注明。",
             "2. 查询分析：@阿审 + 问题/资料链接，由 Codex 查询、分析并回复；可读飞书文档、多维表、源码、日志和 Trace，受已有权限限制。",
             "3. 继续追问：回复我的回答并 @我；查询任务进度也可以回复后 @我发「查询进度」。",
             "4. 查看进度与配置：@阿审 查询进度 PR #编号；@阿审 当前模型。请求末尾加 high、xhigh 或 ultra 指定强度；默认 high。",
             *(["5. 服务发布：@阿审 cicd 打开构建部署表单；@阿审 deploy 仅部署已有镜像；@阿审 cicd status 查询自己的发布进度。表单、关键进度和结果都发在本群，只有发起人能提交自己的表单。"] if config.deployment_enabled else []),
             "\n审完会把完整报告回复到群里的原请求消息。"]
    if config.auto_comment:
        lines.append("完整报告也会评论到对应 PR。")
        if config.auto_approve:
            lines.append("自动 review 流程中，只有完整审查的结论为「建议合入」、PR 版本仍一致且评论确认成功，才会自动完成通过评审。")
    if config.notify_risk_authors:
        lines.append("发现风险时，会根据相关代码的提交记录和已确认身份提醒提交者。")
    if config.manual_approval_enabled:
        lines.append("人工确认通过：@阿审 <PR 链接> pass，也支持 lgtm 或「确认通过」；英文不区分大小写，命令可放在链接前或后。核验发起人身份后，以其 CNB 账号 @ 评论确认内容并提交通过评审；不重新 review。")
    lines.append("不会自动合并代码。")
    lines.append("支持审查仓库：" + "、".join(config.repositories) + "；PR 首页和 /diff 链接都可使用。")
    lines.append("通用查询只分析和回答，不修改资料；目前未接入公共网页检索。")
    return "\n".join(lines)
