from dataclasses import dataclass, replace
from pathlib import Path
import json
import re
import tomllib
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Config:
    app_id: str
    chat_id: str
    bot_open_id: str
    allowed_repo: str
    source_repo: Path
    data_dir: Path
    lark_bin: str = "/opt/homebrew/bin/lark-cli"
    codex_bin: str = "codex"
    mcp_server: str = "agnes-cnb"
    review_timeout: int = 1800
    max_attempts: int = 2
    send_attempts: int = 5
    ready_timeout: int = 45
    max_queue: int = 20
    auto_comment: bool = False
    auto_approve: bool = False
    notify_risk_authors: bool = False
    identity_map: Path | None = None
    max_concurrent_reviews: int = 2
    coalesce_seconds: int = 60
    analysis_timeout: int = 1800
    max_concurrent_analyses: int = 2
    scheduled_pr_enabled: bool = False
    scheduled_pr_head: str = "feat-ca"
    scheduled_pr_base: str = "pavo-dev"
    scheduled_pr_author: str = "example-author"
    scheduled_pr_interval: int = 180
    scheduled_pr_routes: list[dict[str, str]] | None = None
    scheduled_pr_token_env: str = "ASHEN_PR_SXDEVOPS_TOKEN"
    scheduled_pr_credentials_file: Path | None = None
    credential_page_enabled: bool = False
    credential_page_host: str = "0.0.0.0"
    credential_page_port: int = 8766
    credential_page_public_url: str = ""
    credential_contact_id: str = ""
    credential_contact_name: str = "示例用户甲"
    credential_notify_group: bool = True
    version_max_attempts: int = 5
    version_stable_seconds: int = 120
    review_repositories: dict[str, Path] | None = None
    manual_approval_enabled: bool = False
    private_user_id: str = ""
    deployment_enabled: bool = False
    deployment_browser_login_saved: bool = False

    def private_user_allowed(self, user_id):
        if not isinstance(user_id, str) or not re.fullmatch(r"ou_[A-Za-z0-9]+", user_id) or user_id == self.bot_open_id:
            return False
        if self.private_user_id and user_id == self.private_user_id:
            return True
        # Read the explicit local allowlist per event/send, so future grants need no restart.
        try:
            records = json.loads((self.data_dir / "private-users.json").read_text())
        except (OSError, ValueError):
            return False
        if (not isinstance(records, list) or any(not isinstance(r, dict) or set(r) != {"name", "open_id"}
                or not isinstance(r["name"], str) or not isinstance(r["open_id"], str)
                or not re.fullmatch(r"ou_[A-Za-z0-9]+", r["open_id"]) or r["open_id"] == self.bot_open_id for r in records)):
            return False
        return any(r["open_id"] == user_id for r in records)

    def deployment_route_allowed(self, route):
        """Authorize a persisted conversation without extending private access."""
        user_id, chat_id = route.get("sender_id"), route.get("chat_id")
        if (not isinstance(user_id, str) or not re.fullmatch(r"ou_[A-Za-z0-9]+", user_id)
                or user_id == self.bot_open_id or not isinstance(chat_id, str)
                or not re.fullmatch(r"oc_[A-Za-z0-9]+", chat_id)):
            return False
        if route.get("chat_type") == "group":
            return chat_id == self.chat_id
        return (route.get("chat_type") == "p2p" and chat_id != self.chat_id
                and self.private_user_allowed(user_id))

    @property
    def repositories(self):
        return {self.allowed_repo: self.source_repo, **(self.review_repositories or {})}

    def for_url(self, url):
        from .events import parse_url
        canonical, _ = parse_url(url, self.repositories)
        repo = canonical.removeprefix("https://cnb.cool/").split("/-/pulls/")[0]
        return replace(self, allowed_repo=repo, source_repo=self.repositories[repo])

    @property
    def pr_routes(self):
        if self.scheduled_pr_routes is None:
            return ((self.scheduled_pr_head, self.scheduled_pr_base),)
        return tuple((route["head"], route["base"]) for route in self.scheduled_pr_routes)

    @property
    def pr_routes_label(self):
        return "；".join(f"{head} → {base}" for head, base in self.pr_routes)

    @property
    def pr_interval_label(self):
        seconds = self.scheduled_pr_interval
        return f"{seconds // 60} 分钟" if seconds % 60 == 0 else f"{seconds} 秒"

    @classmethod
    def load(cls, path: Path):
        path = path.resolve()
        values = tomllib.loads(path.read_text())
        for key in ("source_repo", "data_dir"):
            values[key] = (path.parent / Path(values[key]).expanduser()).resolve()
        if "review_repositories" in values:
            repositories = values["review_repositories"]
            if not isinstance(repositories, dict) or any(not isinstance(v, str) for v in repositories.values()):
                raise ValueError("review_repositories 必须是仓库路径到本地源码目录的映射")
            values["review_repositories"] = {repo: (path.parent / Path(source).expanduser()).resolve()
                                              for repo, source in repositories.items()}
        if values.get("identity_map"):
            values["identity_map"] = (path.parent / Path(values["identity_map"]).expanduser()).resolve()
        if values.get("scheduled_pr_credentials_file"):
            values["scheduled_pr_credentials_file"] = (path.parent / Path(values["scheduled_pr_credentials_file"]).expanduser()).resolve()
        config = cls(**values)
        if type(config.deployment_enabled) is not bool or type(config.deployment_browser_login_saved) is not bool:
            raise ValueError("部署开关必须为布尔值")
        if config.deployment_enabled and not config.private_user_id:
            raise ValueError("构建部署必须配置已核验的 private_user_id")
        if not isinstance(config.private_user_id, str) or (config.private_user_id and
                (not re.fullmatch(r"ou_[A-Za-z0-9]+", config.private_user_id) or config.private_user_id == config.bot_open_id)):
            raise ValueError("private_user_id 必须是已核验的个人 open_id，留空关闭私聊")
        config.validate_schedule()
        if any(not isinstance(getattr(config, key), bool) for key in ("auto_comment", "auto_approve", "notify_risk_authors", "manual_approval_enabled")):
            raise ValueError("auto_comment/auto_approve/notify_risk_authors/manual_approval_enabled 必须为布尔值")
        if config.auto_approve and not config.auto_comment:
            raise ValueError("自动完成评审必须先启用报告评论")
        if config.data_dir == config.source_repo or config.source_repo in config.data_dir.parents:
            raise ValueError("data_dir 必须位于被审查仓库外")
        from .events import parse_url
        for repo, source in config.repositories.items():
            parse_url(f"https://cnb.cool/{repo}/-/pulls/1", repo)
            if source == config.data_dir or source in config.data_dir.parents:
                raise ValueError("data_dir 必须位于所有被审查仓库外")
        if config.review_repositories and config.review_repositories.get(config.allowed_repo, config.source_repo) != config.source_repo:
            raise ValueError("默认仓库的源码目录不能被 review_repositories 覆盖")
        if not config.bot_open_id.startswith("ou_") or not config.chat_id.startswith("oc_"):
            raise ValueError("需要经核对的 bot_open_id 和 chat_id")
        for key in ("review_timeout", "max_attempts", "version_max_attempts", "version_stable_seconds", "send_attempts", "ready_timeout", "max_queue", "max_concurrent_reviews", "coalesce_seconds", "analysis_timeout", "max_concurrent_analyses"):
            if type(getattr(config, key)) is not int or getattr(config, key) < 1:
                raise ValueError(f"{key} 必须大于零")
        if config.version_stable_seconds >= 600:
            raise ValueError("version_stable_seconds 必须小于 600 秒的稳定等待上限")
        config.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        config.data_dir.chmod(0o700)
        return config

    def validate_schedule(self):
        if type(self.credential_page_enabled) is not bool:
            raise ValueError("credential_page_enabled 必须为布尔值")
        if type(self.credential_notify_group) is not bool:
            raise ValueError("credential_notify_group 必须为布尔值")
        if self.scheduled_pr_credentials_file and self.data_dir not in self.scheduled_pr_credentials_file.resolve().parents:
            raise ValueError("提单凭据配置必须位于本项目数据目录内")
        if type(self.credential_page_port) is not int or not 1 <= self.credential_page_port <= 65535:
            raise ValueError("credential_page_port 必须为有效端口")
        if self.credential_page_enabled and not re.fullmatch(r"ou_[A-Za-z0-9]+", self.credential_contact_id):
            raise ValueError("填写页需要已核验的 credential_contact_id")
        if self.credential_page_public_url:
            url = urlsplit(self.credential_page_public_url)
            if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password or url.query or url.fragment or url.path not in ("", "/"):
                raise ValueError("credential_page_public_url 只能是无凭据的 HTTP(S) 地址和端口")
        if type(self.scheduled_pr_enabled) is not bool:
            raise ValueError("scheduled_pr_enabled 必须为布尔值")
        if type(self.scheduled_pr_interval) is not int or self.scheduled_pr_interval < 60:
            raise ValueError("scheduled_pr_interval 必须是至少 60 秒的整数")
        if self.scheduled_pr_routes is not None:
            if (not isinstance(self.scheduled_pr_routes, list) or not self.scheduled_pr_routes
                    or any(not isinstance(route, dict) or set(route) != {"head", "base"} for route in self.scheduled_pr_routes)):
                raise ValueError("scheduled_pr_routes 必须是非空的 head/base 列表")
        for branch in [self.scheduled_pr_head, self.scheduled_pr_base, *(branch for route in self.pr_routes for branch in route)]:
            if (not isinstance(branch, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", branch)
                    or any(s in branch for s in ("..", "//", "/.", ".lock")) or branch.endswith(("/", "."))):
                raise ValueError("定时 PR 分支名不合法")
        if self.scheduled_pr_head == self.scheduled_pr_base:
            raise ValueError("定时 PR 源分支与目标分支不能相同")
        if any(head == base for head, base in self.pr_routes) or len(set(self.pr_routes)) != len(self.pr_routes):
            raise ValueError("定时 PR 规则不能重复，源分支与目标分支不能相同")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.scheduled_pr_token_env):
            raise ValueError("scheduled_pr_token_env 必须是环境变量名，不是 Token")
        if not self.scheduled_pr_author.strip():
            raise ValueError("需要指定定时 PR 的 CNB 用户名")
