import argparse
import asyncio
import getpass
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import plistlib
import shlex
import subprocess
import sys
import time

from .config import Config
from .events import parse_url
from .lark import Lark
from .process import ProcessFailure
from .review import Reviewer
from .service import Lock, Service
from .store import Store

LABEL = "local.ashen-review-bot"


def log_setup(config):
    handler = RotatingFileHandler(config.data_dir / "service.log", maxBytes=2_000_000, backupCount=3)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger = logging.getLogger("ashen")
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    logger.addHandler(logging.StreamHandler())
    # Third-party HTTP/MCP libraries must never log request headers or URLs.
    logging.getLogger("httpx").setLevel(logging.CRITICAL)
    logging.getLogger("mcp").setLevel(logging.CRITICAL)


async def doctor(config, *, bot_only=False):
    from .cnb import snapshot
    result = {"lark": await Lark(config).identity()}
    if bot_only:
        return result
    pull, comments = await snapshot(config, 1131, comments=True)
    result["cnb_mcp"] = {"verified": True, "number": pull["number"], "head": pull["head"]["sha"], "comments": len(comments)}
    return result


async def review_once(config, url):
    config = config.for_url(url)
    url, number = parse_url(url, config.allowed_repo)
    with Lock(config.data_dir / "review.lock"):
        job = {"message_id": f"local-{time.time_ns()}", "number": number, "url": url, "attempts": 1}
        result, report = await Reviewer(config).run(job)
        return {"verdict": result["verdict"], "report": str(report), "head": result["head_sha"]}


def prompt_pr_tokens(config):
    if not sys.stdin.isatty():
        raise ProcessFailure("请在本机交互终端输入提单 Token")
    from .cnb import registered_transport
    transport = asyncio.run(registered_transport(config))
    approval_env = transport.get("bearer_token_env_var")
    if approval_env == config.scheduled_pr_token_env:
        raise ProcessFailure("提单与审批必须使用不同的环境变量")
    # A regular Terminal may not inherit the Codex app's existing credential.
    if approval_env and not os.environ.get(approval_env):
        value = getpass.getpass("当前终端缺少审批凭据，请输入你本人的 SXDevOps MCP Token（不显示）：").strip()
        if not value:
            raise ProcessFailure("未输入原审批凭据，现有服务未停止")
        os.environ[approval_env] = value
    value = getpass.getpass(f"{config.scheduled_pr_author} 的 SXDevOps MCP Token（输入不显示）：").strip()
    if not value:
        raise ProcessFailure("未输入组员 Token")
    os.environ[config.scheduled_pr_token_env] = value


async def reload_preflight(config, store, check_creator=False):
    # Do not stop a working service only to discover its credentials were lost.
    await doctor(config)
    if check_creator:
        from .scheduled_pr import ScheduledPR
        await ScheduledPR(config, store).verify_connection()


def start(config, config_path):
    # Detached parent keeps the event child's stdin alive; no shell/nohup.
    with Lock(config.data_dir / "service.lock"):
        pass
    root = Path(__file__).resolve().parents[2]
    with (config.data_dir / "daemon.log").open("ab") as output:
        proc = subprocess.Popen([str(root / ".venv/bin/ashen"), "--config", str(config_path.resolve()), "serve"],
                                cwd=root, env=os.environ.copy(), stdin=subprocess.DEVNULL,
                                stdout=output, stderr=output, start_new_session=True)
    store = Store(config.data_dir / "queue.sqlite3")
    deadline = time.monotonic() + config.ready_timeout + 5
    while time.monotonic() < deadline:
        health = store.get("health", {})
        if health.get("pid") == proc.pid and health.get("listener") == "ready":
            return {"started": proc.pid, "ready": True, "data_dir": str(config.data_dir)}
        if proc.poll() is not None:
            raise ProcessFailure(f"服务启动退出码 {proc.returncode}；查看 {config.data_dir / 'service.log'}")
        time.sleep(0.1)  # Poll the persisted stderr marker, not a guessed startup delay.
    return {"started": proc.pid, "ready": False, "note": "尚未收到 ready；请查看 status，监听会继续重连"}


def launchd(config, config_path, install, *, next_login=False):
    target = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
    domain = f"gui/{os.getuid()}"
    if not install:
        subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
        if target.exists():
            # Only remove the plist we own; never delete run data.
            data = plistlib.loads(target.read_bytes())
            if data.get("Label") != LABEL:
                raise ValueError("launchd 文件不属于本服务")
            target.unlink()
        return {"uninstalled": str(target), "data_retained": str(config.data_dir)}
    root = Path(__file__).resolve().parents[2]
    clean_env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME") if k in os.environ}
    clean_env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    check = shlex.join([str(root / ".venv/bin/ashen"), "--config", str(config_path.resolve()), "doctor"])
    if config.credential_page_enabled:
        check += " --bot-only"
    preflight = subprocess.run(["/bin/zsh", "-lc", check], capture_output=True, env=clean_env, timeout=150)
    if preflight.returncode:
        raise ProcessFailure("launchd 独立登录环境未通过 doctor；未安装。请先确认 lark-cli 机器人身份和所需凭据")
    invocation = shlex.join([str(root / ".venv/bin/ashen"), "--config", str(config_path.resolve()), "serve"])
    value = {"Label": LABEL, "ProgramArguments": ["/bin/zsh", "-lc", "exec " + invocation],
             "WorkingDirectory": str(root), "RunAtLoad": True,
             "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 30,
             "StandardOutPath": str(config.data_dir / "launchd.stdout.log"),
             "StandardErrorPath": str(config.data_dir / "launchd.stderr.log"),
             "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"}}
    if target.exists() and plistlib.loads(target.read_bytes()) != value:
        raise ValueError("已有不同 launchd 配置；先卸载旧配置再安装")
    # Keep generated service configuration inside the explicit data directory.
    saved = config.data_dir / f"{LABEL}.plist"
    saved.write_bytes(plistlib.dumps(value))
    saved.chmod(0o600)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        target.symlink_to(saved.resolve())
    if next_login:
        return {"installed": str(target), "label": LABEL, "starts_at": "next_login", "current_service_unchanged": True}
    result = subprocess.run(["launchctl", "bootstrap", domain, str(target)], capture_output=True)
    if result.returncode:
        raise ProcessFailure(f"launchctl bootstrap 退出码 {result.returncode}；可用 launchctl print 查看是否已加载")
    return {"installed": str(target), "label": LABEL}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="阿审：飞书 PR 审查服务")
    parser.add_argument("--config", type=Path, default=Path("config.example.toml"))
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("serve", "start", "reload", "doctor", "status", "stop", "pause", "resume", "pr-check", "deploy-login", "install-launchd", "uninstall-launchd"):
        sub = commands.add_parser(name)
        if name in ("serve", "start", "reload"):
            sub.add_argument("--prompt-pr-token", action="store_true", help="交互输入组员 SXDevOps MCP Token，仅放入运行环境")
        if name == "doctor":
            sub.add_argument("--bot-only", action="store_true", help="仅核对机器人身份，允许缺 CNB 凭据时启动填写页")
        if name == "install-launchd":
            sub.add_argument("--next-login", action="store_true", help="安装下次登录启动，不打断当前服务")
    review = commands.add_parser("review-once", help="真实独立审查，但不发群消息")
    review.add_argument("url")
    analysis = commands.add_parser("analyze-once", help="真实查询分析验证，保存回答，不发群消息或修改远端资料")
    analysis.add_argument("prompt")
    analysis.add_argument("--effort", choices=("high", "xhigh", "ultra"), default="high")
    retry = commands.add_parser("retry", help="仅重排未达到最大次数的失败审查")
    retry.add_argument("message_id")
    args = parser.parse_args()
    try:
        config = Config.load(args.config)
        if getattr(args, "prompt_pr_token", False):
            prompt_pr_tokens(config)
        log_setup(config)
        store = Store(config.data_dir / "queue.sqlite3")
        if args.action == "reload" or getattr(args, "prompt_pr_token", False):
            asyncio.run(reload_preflight(config, store, getattr(args, "prompt_pr_token", False)))
        if args.action == "deploy-login":
            from .deploy_browser import login_browser
            asyncio.run(login_browser(config))
            result = {"browser_login": "window_closed", "note": "登录是否有效由部署前只读检查确认"}
        elif args.action == "serve":
            asyncio.run(Service(config, store).run())
            return
        elif args.action == "start":
            result = start(config, args.config)
        elif args.action == "reload":
            health = store.get("health", {})
            if health.get("listener") != "stopped" and time.time() - health.get("heartbeat", 0) < 10:
                from .handover import run
                print("等待现有审查、回复和发布结束后加载新版。", file=sys.stderr, flush=True)
                result = run(config, args.config, health["pid"])
            else:
                result = start(config, args.config)
        elif args.action == "pr-check":
            from .scheduled_pr import ScheduledPRs
            result = asyncio.run(ScheduledPRs(config, store).check(dry_run=True))
            result["dry_run"] = True
        elif args.action == "doctor":
            result = asyncio.run(doctor(config, bot_only=args.bot_only))
        elif args.action == "review-once":
            result = asyncio.run(review_once(config, args.url))
        elif args.action == "analyze-once":
            from .analysis import Analyst
            from .runtime import codex_settings
            job = {"message_id": f"local-analysis-{time.time_ns()}", "attempts": 1, "prompt": args.prompt,
                   "execution": {**codex_settings(), "reasoning_effort": args.effort}}
            answer, report = asyncio.run(Analyst(config).run(job))
            result = {"answer": answer, "report": str(report)}
        elif args.action == "status":
            result = store.summary()
            health = result["health"]
            result["alive"] = health.get("listener") != "stopped" and time.time() - health.get("heartbeat", 0) < 10
        elif args.action in ("pause", "resume", "stop"):
            store.set("stop_requested" if args.action == "stop" else "paused", args.action != "resume")
            result = {"requested": args.action}
        elif args.action == "retry":
            from .retry import attempt_limit
            with store.db:
                row = store.db.execute("SELECT error FROM jobs WHERE message_id=?", (args.message_id,)).fetchone()
                maximum = attempt_limit(config, row["error"] if row else None)
                count = store.db.execute("UPDATE jobs SET state='queued',next_at=0 WHERE message_id=? AND state='failed' AND attempts<?",
                                         (args.message_id, maximum)).rowcount
            result = {"requeued": bool(count)}
        else:
            result = launchd(config, args.config, args.action == "install-launchd", next_login=getattr(args, "next_login", False))
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (Exception, KeyboardInterrupt) as exc:
        safe = str(exc) if isinstance(exc, (ValueError, ProcessFailure)) else type(exc).__name__
        print(json.dumps({"ok": False, "error": safe}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
