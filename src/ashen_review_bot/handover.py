"""One-off upgrade after reviews and queued group replies have drained."""
import argparse
import json
import time

from .cli import log_setup, start
from .config import Config
from .process import ProcessFailure
from .service import Lock
from .store import Store
from .retry import STABILITY_WAIT_TIMEOUT


def claim_idle(store, expected_pid):
    """Check and pause atomically so a new job cannot be claimed during handover."""
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        health = store.get("health", {})
        if health.get("pid") != expected_pid or health.get("listener") == "stopped" or store.get("stop_requested", False):
            raise ProcessFailure("服务已由其他操作停止或更换，取消自动加载")
        if time.time() - health.get("heartbeat", 0) > 10:
            raise ProcessFailure("服务心跳过期，取消自动加载")
        if any(store.get(key, False) for key in ("scheduled_pr_running", "credential_submission_running", "credential_notice_running")):
            return None
        if store.db.execute("SELECT 1 FROM jobs WHERE state IN ('running','queued') LIMIT 1").fetchone():
            return None
        if store.db.execute("SELECT 1 FROM analysis_jobs WHERE state IN ('running','queued') LIMIT 1").fetchone():
            return None
        if store.db.execute("SELECT 1 FROM approvals WHERE state IN ('running','queued') LIMIT 1").fetchone():
            return None
        if store.deployment_busy():
            return None
        if store.db.execute("SELECT 1 FROM outbox WHERE state IN ('pending','sending') LIMIT 1").fetchone():
            return None
        if store.db.execute("SELECT 1 FROM publications WHERE state IN ('pending','running') LIMIT 1").fetchone():
            return None
        prior_pause = store.get("paused", False)
        for key in ("paused", "stop_requested"):
            store.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, "true"))
        return {"prior_pause": prior_pause}


def run(config, config_path, expected_pid, include_message_ids=()):
    store = Store(config.data_dir / "queue.sqlite3")
    with Lock(config.data_dir / "handover.lock"):
        current = sorted(set(include_message_ids) | {row[0] for row in store.db.execute("SELECT message_id FROM jobs WHERE state IN ('running','queued')")})
        store.set("upgrade", {"state": "waiting_for_idle", "old_pid": expected_pid, "started": time.time()})
        stopped_by_us = False
        prior_pause = False
        try:
            deadline = time.monotonic() + (config.review_timeout + STABILITY_WAIT_TIMEOUT) * max(config.max_attempts, config.version_max_attempts) + 120
            while True:
                idle = claim_idle(store, expected_pid)
                if idle is not None:
                    prior_pause = idle["prior_pause"]
                    stopped_by_us = True
                    break
                if time.monotonic() >= deadline:
                    raise ProcessFailure("等待空闲超过期限，未重启服务")
                time.sleep(1)
            store.set("upgrade", {"state": "loading", "old_pid": expected_pid, "started": time.time()})
            stop_deadline = time.monotonic() + 30
            while store.get("health", {}).get("listener") != "stopped":
                if time.monotonic() >= stop_deadline:
                    raise ProcessFailure("旧服务未停止，未启动第二个服务")
                time.sleep(0.2)
            if config.auto_comment:
                with store.db:
                    for mid in current:
                        store.db.execute("""INSERT OR IGNORE INTO publications(message_id,updated)
                            SELECT message_id,? FROM jobs WHERE message_id=? AND state='completed'""", (time.time(), mid))
            result = start(config, config_path)
            store.set("paused", prior_pause)
            if not result.get("ready"):
                raise ProcessFailure("新版进程已启动，但监听尚未确认 ready")
            store.set("upgrade", {"state": "ready", "old_pid": expected_pid, "new_pid": result["started"], "updated": time.time()})
            with store.db:
                for mid in current:
                    if store.db.execute("SELECT 1 FROM jobs WHERE message_id=?", (mid,)).fetchone():
                        store.notice(mid, "upgrade", "阿审：本轮审查与原群回复结束后，新版已加载。完整报告会同步到 PR；只有「建议合入」才提交通过评审，发布状态另行回群。")
            return result
        except Exception as exc:
            if stopped_by_us:
                store.set("paused", prior_pause)
            store.set("upgrade", {"state": "failed", "old_pid": expected_pid, "error": str(exc) if isinstance(exc, ProcessFailure) else type(exc).__name__, "updated": time.time()})
            raise


def main():
    from pathlib import Path
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--expected-pid", type=int, required=True)
    parser.add_argument("--include-message-id", action="append", default=[])
    args = parser.parse_args()
    config = Config.load(args.config)
    log_setup(config)
    try:
        print(json.dumps(run(config, args.config, args.expected_pid, args.include_message_id)), flush=True)
    except Exception as exc:
        print(json.dumps({"error": str(exc) if isinstance(exc, ProcessFailure) else type(exc).__name__}), flush=True)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
