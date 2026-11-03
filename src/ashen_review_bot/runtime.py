"""Only non-secret model settings are captured for each review attempt."""
import json
import os
from pathlib import Path
import shutil
import tomllib

from .process import ProcessFailure

CODEX_ENTRYPOINTS = (
    "/opt/homebrew/bin/codex",
    "/Applications/ChatGPT.app/Contents/Resources/codex",
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
)


def codex_binary(configured):
    """Resolve each invocation so an app update cannot strand a running service."""
    executable = shutil.which(os.path.expanduser(str(configured)))
    if executable:
        return executable
    # Preserve custom installation choices. Only known standard entrypoints
    # may fall back to another installed Codex executable.
    if str(configured) == "codex" or str(configured) in CODEX_ENTRYPOINTS:
        for candidate in ("codex", *CODEX_ENTRYPOINTS):
            executable = shutil.which(candidate)
            if executable:
                return executable
    raise ProcessFailure("找不到可用的 Codex CLI：程序不存在或链接失效，请检查 codex_bin 配置及本机安装")


def codex_settings():
    path = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))) / "config.toml"
    values = tomllib.loads(path.read_text()) if path.exists() else {}
    settings = {}
    if isinstance(values.get("model"), str):
        settings["model"] = values["model"]
    if values.get("model_reasoning_effort") in ("low", "medium", "high", "xhigh", "max", "ultra"):
        settings["reasoning_effort"] = values["model_reasoning_effort"]
    return settings


def codex_preferences(settings=None):
    settings = codex_settings() if settings is None else settings
    args = []
    if settings.get("model"):
        args += ["--model", settings["model"]]
    if settings.get("reasoning_effort"):
        args += ["-c", "model_reasoning_effort=" + json.dumps(settings["reasoning_effort"])]
    return args


def model_label(settings):
    if settings is None:
        return "未记录（旧任务）"
    return settings.get("model", "Codex 默认（未显式指定）")


def effort_label(settings):
    if isinstance(settings, str):
        settings = json.loads(settings)
    return (settings or {}).get("reasoning_effort") or "未记录"


def group_model_label(settings):
    """Group replies may show effort; PR comments keep using model_label."""
    if isinstance(settings, str):
        settings = json.loads(settings)
    return f"{model_label(settings)}\n推理强度：{effort_label(settings)}"
