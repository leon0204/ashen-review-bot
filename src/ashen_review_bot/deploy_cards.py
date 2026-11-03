"""Card 2.0: editable branch and multi-service deployment in one form."""
from .deploy_catalog import REPO, ENVIRONMENTS, MODES

FORM_VERSION = 3
BRANCH_LIMIT = 30


def text(value):
    return {"tag": "plain_text", "content": value}


def md(value):
    return {"tag": "markdown", "content": value}


def button(name, label, primary=False):
    return {"tag": "button", "name": name, "text": text(label), "form_action_type": "submit",
            "type": "primary_filled" if primary else "default", "width": "fill"}


def select(name, choices, placeholder, initial=None, *, multiple=False):
    result = {"tag": "multi_select_static" if multiple else "select_static", "name": name,
              "width": "fill", "placeholder": text(placeholder),
              "options": [{"text": text(label), "value": value} for value, label in choices]}
    # Final submission validates fields; refresh works before the form is complete.
    if initial:
        result["selected_values" if multiple else "initial_option"] = initial
    return result


def column(elements, weight=1, *, background=None):
    result = {"tag": "column", "width": "weighted", "weight": weight, "vertical_spacing": "8px",
              "vertical_align": "center", "elements": elements}
    if background:
        result.update(background_style=background, padding="12px")
    return result


def columns(*items):
    return {"tag": "column_set", "flex_mode": "none", "horizontal_spacing": "8px", "columns": list(items)}


def deployment_card(branch, sha, services, *, branches=None, query="pavo", total=None,
                    selected_services=None, environment=None, silent=True, hint="", mode="build_deploy", image_tag=""):
    branches = branches if branches is not None else [branch]
    total = len(branches) if total is None else total
    selected_services = selected_services or []
    branch_fields = [
        md("**构建分支** · 仅构建并部署使用，提交前可更换"),
        select("branch", [(b, b) for b in branches], "选择分支", branch),
        columns(column([{"tag": "input", "name": "branch_query", "default_value": query,
                         "placeholder": text("输入分支关键词"), "max_length": 100, "width": "fill"}], 3),
                column([button("refresh", "刷新选项")], 1)),
        md(f"<font color='grey'>匹配 {total} 个分支，最多显示 {BRANCH_LIMIT} 个；刷新会保留仍适用的选择。</font>")]
    targets = [md("**服务** · 可选择多个"),
               select("selected_services", [(s, s) for s in services], "选择要发布的服务", selected_services, multiple=True),
               md("**目标环境**"),
               select("environment", [(key, value[0]) for key, value in ENVIRONMENTS.items()], "选择部署环境", environment)]
    actions = [
        {"tag": "checker", "name": "silent", "checked": silent,
         "text": text("静默执行 · 隐藏浏览器，关键进度仍会在本会话通知"),
         "checked_style": {"show_strikethrough": False, "opacity": 1}},
        button("deploy", "提交发布", True)]
    mode_fields = [md("**发布方式**"), select("mode", list(MODES.items()), "选择发布方式", mode),
                   md("**镜像 tag** · 仅部署时必填，多个服务共用"),
                   {"tag": "input", "name": "image_tag", "default_value": image_tag, "max_length": 128,
                    "placeholder": text("如 pavo-dev-完整提交号；仅填 tag，不含服务名和冒号"), "width": "fill"},
                   md("<font color='grey'>仅部署直接使用填写的 tag，不构建、不使用分支；构建并部署会生成新镜像。</font>")]
    elements = [
        columns(column([md("**agnes_core**"), md("<font color='grey'>" + REPO + "</font>")], background="blue-50")),
        {"tag": "form", "name": "deployment", "vertical_spacing": "12px", "elements": [
            columns(column(mode_fields, background="blue-50")),
            columns(column(branch_fields, background="grey-50")),
            columns(column(targets)), columns(column(actions))]},
        md("<font color='grey'>仅发起人可提交。服务逐个部署，关键进度和结果发送到本会话。仅部署由 Arbess 检查镜像。表单 30 分钟内有效。</font>")]
    if hint:
        elements[0]["columns"][0]["elements"].append(md("<font color='grey'>" + hint + "</font>"))
    return {"schema": "2.0", "config": {"update_multi": True, "enable_forward": False, "width_mode": "default"},
            "header": {"title": text("阿审 · 服务发布"), "subtitle": text("构建新镜像，或直接部署已有镜像"),
                       "template": "wathet", "icon": {"tag": "standard_icon", "token": "file-form_colorful"}},
            "body": {"direction": "vertical", "vertical_spacing": "12px", "padding": "12px", "elements": elements}}
