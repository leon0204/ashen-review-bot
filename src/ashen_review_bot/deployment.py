"""Editable forms and durable multi-service build → verified images → deployments."""
import asyncio
import logging
import re

from .deploy_build import CNBBrowser
from .deploy_browser import ArbessBrowser, browser_session
from .deploy_cards import BRANCH_LIMIT, deployment_card
from .deploy_catalog import Catalog, ENVIRONMENTS, MODES, REPO, valid_image_tag
from .process import ProcessFailure

log = logging.getLogger("ashen")


class Deployment:
    def __init__(self, config, store, catalog=None, builder=None):
        self.config, self.store = config, store
        self.catalog = catalog or Catalog(config)
        self.builder = builder

    async def render_form(self, job):
        data = job["data"]
        refs = await self.catalog.branches()
        matches = sorted((b for b in refs if data["query"].casefold() in b.casefold()), key=lambda b: (b != "pavo-dev", b))
        branch = data.get("branch")
        hint = ""
        if branch not in refs:
            if branch:
                hint = "原分支已不存在，已重新选择；请核对后提交。"
            branch = "pavo-dev" if "pavo-dev" in refs else next(iter(matches or sorted(refs)))
        shown = matches[:BRANCH_LIMIT]
        if branch not in shown:
            shown = [branch, *shown[:BRANCH_LIMIT - 1]]
        services = await self.catalog.services(branch, refs[branch])
        old_selected = data.get("selected_services", [])
        selected = [s for s in old_selected if s in services]
        if len(selected) != len(old_selected):
            hint = "已移除新分支不存在的服务，请核对所选服务后提交。"
        card = deployment_card(branch, refs[branch], services, branches=shown, query=data["query"], total=len(matches),
                               selected_services=selected, environment=data.get("environment"), silent=data.get("silent", True), hint=hint,
                               mode=data.get("mode", "build_deploy"), image_tag=data.get("image_tag", ""))
        self.store.deployment_form(job, "form", card, branch=branch, sha=refs[branch], services=services,
                                   branches=refs, shown_branches=shown, selected_services=selected)

    async def browser_call(self, context, operation):
        """Release completed service tabs so large batches do not accumulate browser pages."""
        before = set(getattr(context, "pages", ()))
        try:
            return await operation
        finally:
            for page in set(getattr(context, "pages", ())) - before:
                if not page.is_closed():
                    await page.close()

    async def deploy_units(self, job, context, arbess, units, results):
        for index, unit in enumerate(units):
            service = unit["data"]["service"]
            def checkpoint(state, **updates):
                unit["data"].update(updates)
                results[index].update(updates, state=state)
                self.store.deployment_state(job, state, active_service=service, results=results)
            await self.browser_call(context, arbess.run(unit, checkpoint))
            results[index]["state"] = "completed"
            self.store.deployment_state(job, "deploying", active_service=service, results=results)
            self.store.deployment_notice(job, "service-completed-" + service,
                                         f"阿审：部署完成 {index + 1}/{len(units)} · {service}\n"
                                         + "环境：" + ENVIRONMENTS[job["data"]["environment"]][0])
        self.store.deployment_finished(job, "completed")

    async def deploy_existing(self, job, selected):
        data = job["data"]
        tag = data.get("image_tag")
        if not valid_image_tag(tag) or any(service not in data.get("services", []) for service in selected):
            raise ProcessFailure("指定镜像 tag 或服务不在允许选项中，未执行部署")
        results = [{"service": service, "state": "image_supplied", "image_tag": tag,
                    "image": f"docker.cnb.cool/{REPO}/{service}:{tag}"} for service in selected]
        self.store.deployment_state(job, "preflight", results=results)
        units = [{"data": {**result, "environment": data["environment"], "silent": data["silent"]}} for result in results]
        async with browser_session(self.config, data["silent"]) as context:
            arbess = ArbessBrowser(context)
            for unit in units:
                await self.browser_call(context, arbess.preflight(unit))
            await self.deploy_units(job, context, arbess, units, results)

    async def handle(self, job):
        data = job["data"]
        if not self.store.deployment_authorized(job, self.config):
            raise ProcessFailure("发布请求的原会话或发起人未获授权")
        if job["state"] in ("catalog_loading", "services_loading"):
            await self.render_form(job)
            return
        if job["state"] != "preflight":
            raise ProcessFailure("发布队列状态不支持，未执行")
        selected = data.get("selected_services", [data["service"]] if data.get("service") else [])
        mode = data.get("mode", "build_deploy")  # persisted jobs created before modes retain their original operation
        if (not isinstance(selected, list) or not 1 <= len(selected) <= 64
                or any(not isinstance(s, str) or not re.fullmatch(r"kw-[a-z0-9-]+-service", s) for s in selected)
                or len(set(selected)) != len(selected) or data.get("environment") not in ENVIRONMENTS
                or type(data.get("silent")) is not bool or not isinstance(mode, str) or mode not in MODES):
            raise ProcessFailure("发布参数无效，未执行")
        if mode == "deploy_only":
            await self.deploy_existing(job, selected)
            return
        refs = await self.catalog.branches()
        if refs.get(data["branch"]) != data["sha"]:
            raise ProcessFailure("提交后分支已更新；请刷新表单后重新提交")
        # The branch can change in the final form; validate every selected service on that branch.
        available = await self.catalog.services(data["branch"], data["sha"])
        missing = [s for s in selected if s not in available]
        if missing:
            raise ProcessFailure("所选分支不存在这些服务：" + "、".join(missing) + "；请刷新表单后重新选择")
        results = [{"service": service, "state": "pending"} for service in selected]
        self.store.deployment_state(job, "preflight", selected_services=selected, results=results)
        units = [{"data": {"branch": data["branch"], "sha": data["sha"], "service": service,
                           "environment": data["environment"], "silent": data["silent"]}} for service in selected]

        def build_checkpoint(state, **updates):
            images = updates.pop("images", None)
            if state == "built" and (not isinstance(images, dict) or set(images) != set(selected)
                                     or any(not v.get("image_tag") or not v.get("image") for v in images.values())):
                raise ProcessFailure("批量构建未返回全部服务的完整镜像结果，停止后续部署")
            for index, service in enumerate(selected):
                result = {**updates, **(images[service] if images is not None else {})}
                results[index].update(result, state=state)
                units[index]["data"].update(result)
            self.store.deployment_state(job, state, active_service=None, results=results, **updates)

        def checkpoint_for(index):
            def checkpoint(state, **updates):
                units[index]["state"] = state
                units[index]["data"].update(updates)
                results[index].update(updates, state=state)
                self.store.deployment_state(job, state, active_service=selected[index], results=results)
            return checkpoint

        async with browser_session(self.config, data["silent"]) as context:
            builder = self.builder or CNBBrowser(context)
            arbess = ArbessBrowser(context)
            # Select all services in one CNB form; Arbess still deploys each verified image.
            await self.browser_call(context, builder.preflight(job))
            for index, unit in enumerate(units):
                checkpoint_for(index)("preflight")
                await self.browser_call(context, arbess.preflight(unit))
                results[index]["state"] = "pending"
            await self.browser_call(context, builder.run(job, build_checkpoint))
            if any(result["state"] != "built" for result in results):
                raise ProcessFailure("批量构建未完成全部镜像核验，停止后续部署")
            await self.deploy_units(job, context, arbess, units, results)

    async def worker(self, stop):
        while not stop.is_set():
            job = self.store.claim_deployment()
            if not job:
                await asyncio.sleep(0.5)
                continue
            try:
                await self.handle(job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                state = "unknown" if job["state"] in ("build_intent", "building", "deploy_intent", "deploying") else "failed"
                reason = str(exc) if isinstance(exc, ProcessFailure) else f"操作未完成（{type(exc).__name__}）；请检查本机登录和页面状态"
                if job["data"].get("active_service"):
                    reason = job["data"]["active_service"] + "：" + reason
                self.store.deployment_finished(job, state, reason[:500])
                log.warning("deployment_stopped state=%s type=%s", state, type(exc).__name__)
