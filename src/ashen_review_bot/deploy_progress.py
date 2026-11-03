"""Private deployment status from durable checkpoints, without executing a new job."""
import time

from .deploy_catalog import ENVIRONMENTS

LABELS = {"catalog_queued": "准备表单", "catalog_loading": "读取分支和服务", "services_loading": "读取服务选项",
          "services_queued": "准备服务选项", "form": "等待提交", "choose_branch": "等待提交", "queued": "已受理，排队中",
          "preflight": "检查 CNB 和 Arbess", "build_intent": "正在提交构建，等待构建链接", "building": "构建中",
          "built": "镜像已就绪", "deploy_intent": "正在提交部署", "deploying": "部署中", "completed": "全部完成",
          "failed": "已停止", "unknown": "结果待核对，已停止", "expired": "表单已过期", "pending": "尚未执行",
          "image_supplied": "指定镜像，等待部署"}


def deployment_summary(job):
    data = job["data"]
    only = data.get("mode") == "deploy_only"
    phase = "检查 Arbess 和部署参数" if only and job["state"] == "preflight" else LABELS.get(job["state"], "待核对")
    lines = ["阿审：" + ("仅部署" if only else "构建部署") + " · " + phase]
    if data.get("branch"):
        lines.append("分支：" + data["branch"])
    if data.get("environment") in ENVIRONMENTS:
        lines.append("环境：" + ENVIRONMENTS[data["environment"]][0])
    lines.append("最近更新：" + time.strftime("%H:%M:%S", time.localtime(job["updated"])))
    results = data.get("results") or [{"service": s, "state": "pending"} for s in data.get("selected_services", [])]
    for result in results:
        label = "构建成功，尚未部署" if result.get("state") == "built" else LABELS.get(result.get("state"), "待核对")
        lines.append(result["service"] + " · " + label)
    tags = {r["image_tag"] for r in results if r.get("image_tag")}
    if only and data.get("image_tag"):
        tags.add(data["image_tag"])
    for tag in sorted(tags):
        lines.append("镜像 tag：" + tag)
    urls = dict.fromkeys(r.get("child_build_url") or r.get("build_url") for r in results)
    for url in urls:
        if url:
            lines.append("构建：" + url)
    for result in results:
        if result.get("deploy_run"):
            lines.append(f"部署 {result['service']}：#{result['deploy_run']} {result.get('deploy_url', '')}")
    if data.get("error"):
        lines.append("原因：" + data["error"])
    return "\n".join(lines)
