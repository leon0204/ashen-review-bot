"""Read-only answers from durable job state; no Codex calls or new review jobs."""
import json
import time

from .review import Reviewer
from .runtime import codex_settings, group_model_label
from .conversation import conversation_reply
from .retry import attempt_limit

PHASES = {
    "preparing": "准备隔离工作区", "acquiring": "获取 PR 信息与评论",
    "fetching": "获取并核对代码版本", "codex": "审查代码",
    "continuing": "同一会话继续审查", "validating": "核验审查结果与 PR 版本",
    "waiting_stability": "等待 PR 分支稳定（尚未启动 Codex）",
}


def read_object(path):
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def duration(seconds):
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    return f"{minutes} 分 {seconds} 秒" if minutes else f"{seconds} 秒"


def configured_model(store, job=None, chat_id=None):
    try:
        settings = codex_settings()
        effort = job.get("requested_effort") if job is not None else store.default_effort(chat_id)
        if effort:
            settings["reasoning_effort"] = effort
        return group_model_label(settings)
    except (OSError, ValueError):
        return "暂时无法读取模型配置"


def query_reply(query, config, store):
    if query.kind in ("greeting", "help"):
        return conversation_reply(query.kind, config, private=query.chat_id != config.chat_id)
    if ((query.chat_id == config.chat_id or config.private_user_allowed(query.sender_id))
            and (query.kind == "deploy_progress" or query.kind == "progress" and query.reply_to and not query.number and not query.url)):
        deployment = store.deployment_for_query(query)
        if deployment:
            from .deploy_progress import deployment_summary
            return deployment_summary(deployment)
        if query.kind == "deploy_progress":
            return ("阿审：未找到你在本会话中这条消息对应的发布记录。" if query.reply_to else
                    "阿审：你在本会话还没有构建部署记录，发「" + ("@阿审 " if query.chat_id == config.chat_id else "") + "cicd」打开表单。")
    analysis = store.analysis_for_query(query)
    if analysis and (query.reply_to or analysis["state"] in ("running", "queued") or query.kind == "progress"):
        from .analysis import Analyst
        state = analysis["state"]
        labels = {"queued": "排队中", "running": "查询分析中", "completed": "回答完成", "failed": "未完成", "rejected": "队列已满"}
        lines = ["阿审：你的查询任务 · " + labels[state]]
        lines.append(("计划调用模型：" + configured_model(store, analysis)) if state == "queued" else ("调用模型：" + group_model_label(analysis["execution"])))
        if state == "running":
            phase = read_object(Analyst(config).run_path(analysis) / "phase.json")
            label = "读取资料" if phase.get("phase") == "querying" else "分析与组织回答"
            lines += ["当前阶段：" + label, "已运行：" + duration(time.time() - phase.get("started", analysis["updated"]))]
        if state == "completed":
            deliveries = store.db.execute("SELECT state FROM outbox WHERE message_id=? AND stage LIKE 'analysis-result-%'", (analysis["message_id"],)).fetchall()
            lines.append("完整回答已回复原消息。" if deliveries and all(r[0] == "sent" for r in deliveries) else "完整回答正在发送，尚未全部确认。")
        if analysis.get("error"):
            lines.append("原因：" + analysis["error"])
        return "\n".join(lines)
    if query.number is None:
        active = store.db.execute("SELECT number,url FROM jobs WHERE chat_id=? AND state IN ('running','queued') ORDER BY CASE state WHEN 'running' THEN 0 ELSE 1 END,created", (query.chat_id,)).fetchall()
        if len(active) > 1:
            from dataclasses import replace
            lines = [f"阿审：当前有 {len(active)} 个 PR 任务，最多并发审查 {config.max_concurrent_reviews} 个。"]
            for row in active[:5]:
                lines.append(query_reply(replace(query, number=row[0], url=row[1]), config, store))
            if len(active) > 5:
                lines.append(f"另有 {len(active) - 5} 个任务，可指定 PR 编号查询。")
            return "\n\n".join(lines)
    if query.number and not query.url:
        urls = store.db.execute("SELECT DISTINCT url FROM jobs WHERE number=? AND chat_id=? AND state!='merged'", (query.number, query.chat_id)).fetchall()
        if len(urls) > 1:
            return f"阿审：多个仓库都有 PR #{query.number} 的审查记录，请附完整 PR 链接查询。"
    job = store.query_job(query.number, query.url, query.chat_id)
    if query.kind == "model":
        if job and job["state"] == "running":
            return (f"阿审：当前正在审查 PR #{job['number']}。\n调用模型：{group_model_label(job['execution'])}"
                    + "\n后续新请求配置：" + configured_model(store, chat_id=query.chat_id))
        if query.number:
            if not job:
                return f"阿审：未找到 PR #{query.number} 的审查记录。"
            if job["state"] == "queued":
                return f"阿审：PR #{job['number']} 正在排队。\n计划调用模型：" + configured_model(store, job)
            return f"阿审：PR #{job['number']} 当前没有正在运行的审查。\n最近一次调用模型：{group_model_label(job['execution'])}"
        return "阿审：当前没有正在运行的审查。\n后续新请求配置模型：" + configured_model(store, chat_id=query.chat_id)
    if not job:
        return (f"阿审：未找到 PR #{query.number} 的审查记录。" if query.number else
                "阿审：当前没有审查任务。\n后续新请求配置模型：" + configured_model(store, chat_id=query.chat_id))

    state = job["state"]
    run = Reviewer(config).run_path(job)
    phase = read_object(run / "phase.json")
    labels = {"queued": "等待重试" if job["attempts"] else "排队中", "running": "审查中",
              "completed": "审查完成", "failed": "审查未完成，已停止", "rejected": "队列已满，未受理"}
    lines = [f"阿审：PR #{job['number']} · {labels[state]}"]
    lines.append(job["url"])
    requests = store.db.execute("SELECT count(*) FROM requests WHERE job_id=?", (job["message_id"],)).fetchone()[0]
    if requests > 1:
        lines.append(f"已合并 {requests} 条请求，共用本次审查。")
    if state == "queued":
        model = configured_model(store, job)
        ahead = store.db.execute("SELECT count(*) FROM jobs WHERE state='running' OR (state='queued' AND created<?)", (job["created"],)).fetchone()[0]
        lines += ["下一次审查配置模型：" + model, f"前方任务：{ahead} 个"]
        if store.get("paused", False):
            lines.append("服务已暂停领取新任务。")
        elif job["next_at"] > time.time():
            lines.append(f"预计 {max(1, int(job['next_at'] - time.time()))} 秒后可重试。")
    else:
        lines.append("调用模型：" + group_model_label(job["execution"]))
    if state == "running":
        lines += ["当前阶段：" + ("核对已有完整报告的版本" if job.get("reuse_from") else PHASES.get(phase.get("phase"), "准备审查")),
                  f"当前尝试：第 {job['attempts']}/{attempt_limit(config, job.get('error'))} 次；本次已运行 {duration(time.time() - phase.get('started', job['updated']))}"]
        if phase.get("phase") == "waiting_stability":
            lines.append(f"版本已连续稳定 {phase.get('stable_seconds', 0)}/{phase.get('required_stable_seconds', config.version_stable_seconds)} 秒；最长等待 10 分钟。")
        if phase.get("pass_number", 1) > 1:
            lines.append(f"当前会话第 {phase['pass_number']} 轮（正在续审）。")
    elif state in ("completed", "failed"):
        lines.append(f"请求总耗时：{duration(job['updated'] - job['created'])}；共尝试 {job['attempts']} 次")

    total = phase.get("total_files")
    if total is None and job["attempts"]:
        files = read_object(run / "packet.json").get("changed_files")
        total = len(files) if isinstance(files, list) else None
    covered = phase.get("covered_files")
    if state == "completed":
        result = json.loads(job["result"])
        covered = len(set(result.get("covered_files", [])))
        lines.append(f"审查覆盖：{covered}/{total if total is not None else covered} 个变更文件")
        deliveries = store.db.execute("""SELECT o.state FROM outbox o JOIN requests r ON r.message_id=o.message_id
            WHERE r.job_id=? AND (o.stage IN ('result','report') OR o.stage LIKE 'report-part-%') AND o.state!='replaced'""", (job["message_id"],)).fetchall()
        confirmed = "报告已回复所有合并请求的原消息。" if requests > 1 else "报告已回复原审查消息。"
        lines.append(confirmed if deliveries and all(r[0] == "sent" for r in deliveries) else "报告尚未全部确认发送，请查看原审查消息。")
        publication = store.db.execute("SELECT state,result FROM publications WHERE message_id=?", (job["message_id"],)).fetchone()
        if publication:
            if publication["state"] != "done":
                lines.append("PR 评论及完成评审：正在处理，尚未确认。")
            else:
                from .publication import publication_reply
                lines.append(publication_reply(job, json.loads(publication["result"])))
    elif covered is not None and total is not None:
        prefix = "上次尝试最近回报" if state == "queued" else "最近一次回报"
        lines.append(f"{prefix}：已审 {covered}/{total} 个变更文件（非实时逐文件统计）。")
        if phase.get("checkpoint_at"):
            lines.append("覆盖数更新于 " + time.strftime("%H:%M:%S", time.localtime(phase["checkpoint_at"])) + "。")
    elif total is not None:
        lines.append(f"变更共 {total} 个文件；尚未收到本次文件覆盖回报，不能据此判断已审数量。")
    if state in ("failed", "queued") and job.get("error"):
        lines.append("最近原因：" + job["error"])
    return "\n".join(lines)
