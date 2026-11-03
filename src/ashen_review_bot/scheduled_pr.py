"""Periodic PR creation in the parent service, using a separate MCP identity."""
import asyncio
from dataclasses import replace
import hashlib
import json
import logging
import os
import re
import time
import uuid

from . import cnb, credentials
from .process import ProcessFailure, command
from .review import git, verify_independent

log = logging.getLogger("ashen")


class ScheduledPR:
    def __init__(self, config, store, *, state_key="scheduled_pr"):
        config.validate_schedule()
        self.config, self.store = config, store
        self.state_key = state_key
        self.pending_key = state_key + "_pending"
        self.last_created_key = state_key + "_last_created"

    @property
    def scope(self):
        c = self.config
        return {"repo": c.allowed_repo, "head": c.scheduled_pr_head,
                "base": c.scheduled_pr_base, "author": c.scheduled_pr_author}

    def result(self, state, **extra):
        return {**self.scope, "state": state, "checked_at": time.time(), **extra}

    def matches(self, pull):
        return all(pull.get(side, {}).get("repo", {}).get("path") == self.config.allowed_repo
                   and pull[side].get("ref") == "refs/heads/" + self.scope[side]
                   for side in ("head", "base"))

    async def pulls(self, sess, state="open"):
        found = []
        seen = set()
        for page in range(1, 101):
            data = await cnb.call(sess, "cnb_list_pulls", {"repo": self.config.allowed_repo,
                "state": state, "page": page, "per_page": 100, "sort": "created", "direction": "desc"}, scheduled=True)
            if not isinstance(data, list) or any(not isinstance(p, dict) for p in data):
                raise ProcessFailure("CNB PR 列表结构不支持，未创建 PR")
            # The registered proxy may cap pages below per_page (currently 10).
            # Only an empty page proves exhaustion; a short page does not.
            if not data:
                return found
            unseen = [p for p in data if str(p.get("number")) not in seen]
            if not unseen:
                raise ProcessFailure("CNB PR 分页未推进，未创建 PR")
            seen.update(str(p.get("number")) for p in data)
            found.extend(p for p in unseen if self.matches(p))
        raise ProcessFailure("CNB PR 分页未完成，未创建 PR")

    async def get_pull(self, sess, number):
        pull = await cnb.call(sess, "cnb_get_pull", {"repo": self.config.allowed_repo,
                                                  "number": int(number)}, scheduled=True)
        return cnb.validate(pull, self.config, int(number))

    def receipt(self, state, pull):
        number = int(pull["number"])
        return self.result(state, number=number, url=f"https://cnb.cool/{self.config.allowed_repo}/-/pulls/{number}",
                           actual_author=pull.get("author", {}).get("username"))

    async def existing(self, sess):
        for listed in await self.pulls(sess):
            pull = await self.get_pull(sess, listed["number"])
            if pull.get("state") == "open" and self.matches(pull):
                return self.receipt("existing", pull)
        return None

    async def versions(self):
        # Read authoritative branch refs without touching the development checkout.
        refs = {side: "refs/heads/" + self.scope[side] for side in ("head", "base")}
        output = await command(["git", "-c", "core.hooksPath=/dev/null", "ls-remote", "--refs",
                                f"https://cnb.cool/{self.config.allowed_repo}.git", *refs.values()],
                               env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, timeout=60)
        mapping = dict((ref, sha) for sha, ref in (line.split() for line in output.splitlines()))
        if any(not re.fullmatch(r"[0-9a-f]{40}", mapping.get(ref, "")) for ref in refs.values()):
            raise ProcessFailure("定时 PR 源分支或目标分支不存在，未创建 PR")
        return {side: mapping[ref] for side, ref in refs.items()}

    async def changes(self):
        versions = await self.versions()
        if versions["base"] == versions["head"]:
            return versions, False
        repo = self.config.data_dir / "scheduled-pr.git"
        if not repo.exists():
            # A bare copy has independent Git objects and no developer working tree.
            await command(["git", "-c", "core.hooksPath=/dev/null", "clone", "--bare", "--no-hardlinks",
                           "--dissociate", "--", str(self.config.source_repo), str(repo)], timeout=300)
        await verify_independent(repo)
        await git(repo, "fetch", "--atomic", "--no-write-fetch-head", "--no-tags", "--no-prune",
                  f"https://cnb.cool/{self.config.allowed_repo}.git",
                  f"+refs/heads/{self.scope['base']}:refs/ashen-schedule/base",
                  f"+refs/heads/{self.scope['head']}:refs/ashen-schedule/head")
        fetched = {side: (await git(repo, "rev-parse", f"refs/ashen-schedule/{side}")).strip()
                   for side in ("head", "base")}
        if fetched != versions:
            raise ProcessFailure("检查期间分支版本变化，下轮重新检查")
        if not (await git(repo, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z",
                          versions["base"], versions["head"])):
            return versions, False
        diff = await git(repo, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z",
                         f"{versions['base']}...{versions['head']}")
        return versions, bool(diff)

    async def reconcile(self, sess, pending):
        if pending["scope"] != self.scope:
            return self.result("unknown", error="有旧配置的创建结果待核对，未再次创建 PR")
        if pending.get("number"):
            candidates = [await self.get_pull(sess, pending["number"])]
        else:
            candidates = [p for p in await self.pulls(sess, "all") if pending["marker"] in (p.get("body") or "")]
            candidates = [await self.get_pull(sess, p["number"]) for p in candidates]
        if len(candidates) != 1:
            return self.result("unknown", error="上次创建结果未确认；只继续回读，不重复创建")
        pull = candidates[0]
        if (not self.matches(pull) or pending["marker"] not in (pull.get("body") or "")
                or pull.get("author", {}).get("username") != self.config.scheduled_pr_author):
            return self.receipt("unknown", pull) | {"error": "PR 作者或内容与提单配置不符，已停止创建"}
        if any(pull[side]["sha"] != pending["versions"][side] for side in ("base", "head")):
            return self.receipt("unknown", pull) | {"error": "创建后版本发生变化，需要人工核对该 PR"}
        result = self.receipt("created", pull)
        # Record the successful receipt with the intent removal in one transaction.
        with self.store.db:
            self.store.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (self.last_created_key, json.dumps(result)))
            self.store.db.execute("DELETE FROM meta WHERE key=?", (self.pending_key,))
        return result

    async def verify_connection(self, token=None):
        """Read only: validate the teammate's MCP credential before changing service."""
        async with asyncio.timeout(120):
            async with cnb.session(self.config, token_env=self.config.scheduled_pr_token_env,
                                   token_value=token,
                                   required_tools=cnb.SCHEDULE_TOOLS) as sess:
                await self.pulls(sess)

    async def check(self, *, dry_run=False):
        from .service import Lock
        with Lock(self.config.data_dir / "scheduled-pr.lock"):
            async with asyncio.timeout(480):
                return await self._check(dry_run=dry_run)

    async def _check(self, *, dry_run=False):
        c = self.config
        if not dry_run and not os.environ.get(c.scheduled_pr_token_env):
            return self.result("missing_credential", error=f"缺少组员环境变量 {c.scheduled_pr_token_env}")
        async with cnb.session(c, token_env=None if dry_run else c.scheduled_pr_token_env,
                               required_tools=cnb.SCHEDULE_READ_TOOLS if dry_run else cnb.SCHEDULE_TOOLS) as sess:
            pending = self.store.get(self.pending_key)
            if pending:
                if dry_run:
                    return self.result("unknown", error="上次创建结果待回读，未再次创建")
                return await self.reconcile(sess, pending)
            existing = await self.existing(sess)
            if existing:
                return existing
        # Git acquisition can take minutes; don't keep an idle MCP stream open.
        versions, changed = await self.changes()
        if not changed:
            return self.result("no_changes", versions=versions)
        if dry_run:
            return self.result("would_create", versions=versions)
        async with cnb.session(c, token_env=c.scheduled_pr_token_env, required_tools=cnb.SCHEDULE_TOOLS) as sess:
            # A second list closes the long Git-fetch window; CNB handles any final race.
            existing = await self.existing(sess)
            if existing:
                return existing
            if await self.versions() != versions:
                return self.result("branches_changed", error="分支版本变化，下轮重新检查")
            pending = {"scope": self.scope, "versions": versions, "attempted_at": time.time(),
                       "marker": f"<!-- ashen-scheduled-pr:{uuid.uuid4()} -->"}
            self.store.set(self.pending_key, pending)
            try:
                created = await cnb.call(sess, "cnb_create_pull", {"repo": c.allowed_repo,
                    "head": c.scheduled_pr_head, "base": c.scheduled_pr_base,
                    "title": f"chore: sync {c.scheduled_pr_head} into {c.scheduled_pr_base}",
                    "body": f"此pr由阿审robot创建\n\n定时同步 {c.scheduled_pr_head} → {c.scheduled_pr_base}。\n\n"
                            f"创建前源版本：{versions['head']}\n目标版本：{versions['base']}\n\n{pending['marker']}"}, scheduled=True)
                if isinstance(created, dict) and int(created.get("number", 0)) > 0:
                    pending["number"] = int(created["number"])
                    self.store.set(self.pending_key, pending)
            except Exception as exc:
                # Even a transport error might follow a successful write. Never repost.
                log.warning("scheduled_pr_create_unconfirmed type=%s", type(exc).__name__)
            return await self.reconcile(sess, pending)

    async def run(self, stop):
        self.store.set("scheduled_pr_running", False)
        while not stop.is_set():
            state = self.store.get("scheduled_pr", {})
            if (self.config.scheduled_pr_enabled and not self.store.get("paused", False)
                    and not self.store.get("stop_requested", False)
                    and time.time() >= state.get("next_check_at", 0)):
                # Coordinate admission with the handover transaction in another process.
                with self.store.db:
                    self.store.db.execute("BEGIN IMMEDIATE")
                    admitted = not self.store.get("paused", False) and not self.store.get("stop_requested", False)
                    if admitted:
                        self.store.db.execute("INSERT OR REPLACE INTO meta VALUES ('scheduled_pr_running','true')")
                if not admitted:
                    continue
                next_at = time.time() + self.config.scheduled_pr_interval
                checked_token = os.environ.get(self.config.scheduled_pr_token_env)
                try:
                    try:
                        result = await self.check()
                    except Exception as exc:
                        if cnb.credential_failure(exc):
                            if os.environ.get(self.config.scheduled_pr_token_env) == checked_token:
                                os.environ.pop(self.config.scheduled_pr_token_env, None)
                                try:
                                    credentials.invalidate(self.config, checked_token)
                                except Exception as error:
                                    log.warning("creator_credential_invalidate_failed type=%s", type(error).__name__)
                            result = self.result("missing_credential", error="组员 Token 已失效或无权限，请重新填写")
                        else:
                            result = self.result("unknown" if self.store.get(self.pending_key) else "error",
                                                 error=str(exc) if isinstance(exc, ProcessFailure) else type(exc).__name__)
                    self.store.set("scheduled_pr", {**result, "next_check_at": next_at})
                    log.info("scheduled_pr_checked state=%s number=%s", result["state"], result.get("number"))
                finally:
                    self.store.set("scheduled_pr_running", False)
            try:
                await asyncio.wait_for(stop.wait(), timeout=1)
            except TimeoutError:
                pass


class ScheduledPRs(ScheduledPR):
    """One serial loop; each branch pair has its own durable write receipt."""
    def __init__(self, config, store):
        super().__init__(config, store)
        self.routes = []
        for head, base in config.pr_routes:
            route_config = replace(config, scheduled_pr_head=head, scheduled_pr_base=base, scheduled_pr_routes=None)
            scope = [config.allowed_repo, head, base, config.scheduled_pr_author]
            key = "scheduled_pr_route:" + hashlib.sha256(json.dumps(scope).encode()).hexdigest()[:24]
            self.routes.append(ScheduledPR(route_config, store, state_key=key))

    def migrate_legacy(self):
        # Preserve unknown writes before switching from the old single-pair loop.
        with self.store.db:
            for key in ("scheduled_pr", "scheduled_pr_pending", "scheduled_pr_last_created"):
                data = self.store.get(key)
                if not data or data.get("routes"):
                    continue
                scope = data.get("scope", data)
                route = next((r for r in self.routes if all(scope.get(k) == v for k, v in r.scope.items())), None)
                if route is None:
                    if key == "scheduled_pr_pending":
                        raise ProcessFailure("旧提单结果未确认且不在新规则中，未启用新提单")
                    continue
                target = route.state_key + key.removeprefix("scheduled_pr")
                previous = self.store.get(target)
                if key == "scheduled_pr_pending" and previous and previous != data:
                    raise ProcessFailure("旧提单记录与新记录冲突，未启用新提单")
                if previous is None:
                    self.store.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (target, json.dumps(data)))
                if key != "scheduled_pr":
                    self.store.db.execute("DELETE FROM meta WHERE key=?", (key,))

    def result(self, state, **extra):
        routes = [{**self.store.get(route.state_key, route.result("waiting")),
                   "pending": self.store.get(route.pending_key),
                   "last_created": self.store.get(route.last_created_key)} for route in self.routes]
        return {"repo": self.config.allowed_repo, "author": self.config.scheduled_pr_author,
                "interval_seconds": self.config.scheduled_pr_interval,
                "state": state, "checked_at": time.time(), "routes": routes, **extra}

    async def check(self, *, dry_run=False):
        self.migrate_legacy()
        results = []
        for route in self.routes:
            try:
                result = await route.check(dry_run=dry_run)
            except Exception as exc:
                if cnb.credential_failure(exc):
                    if not dry_run:
                        self.store.set(route.state_key, route.result("missing_credential"))
                    raise
                result = route.result("unknown" if self.store.get(route.pending_key) else "error",
                                      error=str(exc) if isinstance(exc, ProcessFailure) else type(exc).__name__)
            results.append(result)
            if not dry_run:
                self.store.set(route.state_key, result)
        state = "missing_credential" if all(r["state"] == "missing_credential" for r in results) else "checked"
        return self.result(state, **({"routes": results} if dry_run else {}))

    async def run(self, stop):
        self.migrate_legacy()
        self.store.set("scheduled_pr", {**self.result("waiting"), "next_check_at": 0})
        await super().run(stop)
