"""User-authorized local storage of the teammate's PR credential only."""
import json
import os
import tempfile
import tomllib

from .process import ProcessFailure


def read(config):
    path = config.scheduled_pr_credentials_file
    if not path or not path.exists():
        return None
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, ValueError):
        raise ProcessFailure("本机提单凭据配置无法读取，请通过页面重新填写") from None
    token = data.get("sxdevops_mcp_token")
    if data.get("username") != config.scheduled_pr_author or not isinstance(token, str) or not token or any(ord(c) < 33 or ord(c) > 126 for c in token):
        raise ProcessFailure("本机提单凭据配置无效，请通过页面重新填写")
    return data


def save(config, token, *, enabled=True):
    path = config.scheduled_pr_credentials_file
    if not path:
        return
    content = (f"username = {json.dumps(config.scheduled_pr_author)}\n"
               f"enabled = {'true' if enabled else 'false'}\n"
               f"sxdevops_mcp_token = {json.dumps(token)}\n")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".pr-credentials-", delete=False) as file:
            temporary = file.name
            os.fchmod(file.fileno(), 0o600)
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def load(config):
    if os.environ.get(config.scheduled_pr_token_env):
        return True
    data = read(config)
    if data and data.get("enabled", True):
        os.environ[config.scheduled_pr_token_env] = data["sxdevops_mcp_token"]
        return True
    return False


def invalidate(config, rejected_token):
    data = read(config)
    if data and data["sxdevops_mcp_token"] == rejected_token:
        save(config, rejected_token, enabled=False)
