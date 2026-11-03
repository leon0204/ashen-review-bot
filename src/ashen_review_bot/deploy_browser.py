"""Deterministic browser UI adapter. No Arbess API, credential export, or shell interpolation."""
import asyncio
from contextlib import asynccontextmanager
import fcntl
import re
import time

from .deploy_catalog import ARBESS, REPO, ENVIRONMENTS, pipeline_url
from .process import ProcessFailure


def verify_rollout(body, title, run_number, data):
    images = set(re.findall(r"docker\.cnb\.cool/example/team/agnes_core/kw-[a-z0-9-]+-service:[A-Za-z0-9_.-]+", body))
    runs = {int(n) for n in re.findall(re.escape(title) + r"\s*#\s*(\d+)", body)}
    rollout = f'deployment "{data["service"]}" successfully rolled out'
    return data["image"] in images and runs == {run_number} and rollout in body


@asynccontextmanager
async def browser_session(config, silent=True, *, login=False):
    if not config.deployment_browser_login_saved:
        raise ProcessFailure("尚未允许保存独立浏览器登录状态")
    from playwright.async_api import async_playwright
    profile = config.data_dir / "arbess-browser"
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    profile.chmod(0o700)
    with (config.data_dir / "deploy-browser.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ProcessFailure("部署浏览器正在使用，请结束登录或等待当前发布完成") from None
        async with async_playwright() as pw:
            context = await pw.chromium.launch_persistent_context(str(profile), channel="chrome", headless=silent,
                viewport={"width": 1440, "height": 1000}, accept_downloads=False)
            context.set_default_timeout(20000)
            try:
                yield context
            finally:
                await context.close()


class ArbessBrowser:
    def __init__(self, context):
        self.context = context

    async def prepare(self, data):
        title = ENVIRONMENTS[data["environment"]][1]
        page = await self.context.new_page()
        await page.goto(pipeline_url(data["environment"]), wait_until="domcontentloaded")
        try:
            await page.get_by_text(title, exact=True).first.wait_for(state="visible")
        except Exception:
            await page.close()
            raise ProcessFailure("Arbess 登录已失效、无环境权限或页面结构已变化；请运行 deploy-login 登录后重试") from None
        await page.get_by_text("运行", exact=True).click()
        dialog = page.get_by_role("dialog", name="运行配置")
        await dialog.wait_for(state="visible")
        service_row = dialog.get_by_role("row").filter(has_text="ServiceName")
        combo = service_row.get_by_role("combobox")
        await combo.fill(data["service"])
        option = page.locator(".ant-select-item-option").filter(has=page.get_by_text(data["service"], exact=True))
        await option.click()
        await service_row.locator(".ant-select-selection-item").filter(has_text=data["service"]).wait_for(state="visible")
        selected = await service_row.locator(".ant-select-selection-item").all_text_contents()
        if selected != [data["service"]]:
            raise ProcessFailure("Arbess 服务选择回读不一致，未提交部署")
        tag_row = dialog.get_by_role("row").filter(has_text="DOCKER_TAG")
        await tag_row.get_by_role("textbox").fill(data.get("image_tag", "ashen-preflight-only"))
        if await tag_row.get_by_role("textbox").input_value() != data.get("image_tag", "ashen-preflight-only"):
            raise ProcessFailure("Arbess 镜像 tag 回读不一致，未提交部署")
        return page

    async def preflight(self, job):
        page = await self.prepare(job["data"])
        await page.get_by_role("dialog", name="运行配置").get_by_text("取消", exact=True).click()
        await page.close()

    async def run(self, job, checkpoint):
        data = job["data"]
        title = ENVIRONMENTS[data["environment"]][1]
        # Read the previous run numbers before making a single, checkpointed submission.
        history = await self.context.new_page()
        await history.goto(pipeline_url(data["environment"], "history"), wait_until="domcontentloaded")
        await history.get_by_role("table").wait_for(state="visible")
        # The history view omits the pipeline title; prepare() verifies it on config.
        if history.url != pipeline_url(data["environment"], "history"):
            raise ProcessFailure("Arbess 历史页环境链接不一致，未提交部署")
        await history.get_by_role("cell", name=re.compile(r"^#\s*\d+$")).first.wait_for(state="visible")
        rows = await history.get_by_role("row").all_text_contents()
        prior = {int(n) for row in rows for n in re.findall(r"#\s*(\d+)", row)}
        if not prior:
            raise ProcessFailure("未取得部署历史基线，未提交运行")
        await history.close()
        page = await self.prepare(data)
        checkpoint("deploy_intent", deploy_url=pipeline_url(data["environment"], "history"), prior_runs=sorted(prior))
        await page.get_by_role("dialog", name="运行配置").get_by_text("运行", exact=True).click()
        deadline = time.monotonic() + 40
        run_number = None
        while time.monotonic() < deadline:
            body = await page.locator("body").inner_text()
            matches = {int(n) for n in re.findall(re.escape(title) + r"\s*#\s*(\d+)", body)}
            if len(matches) == 1 and next(iter(matches)) > max(prior):
                run_number = matches.pop()
                break
            await asyncio.sleep(1)
        if run_number is None:
            raise ProcessFailure("Arbess 提交后未取得唯一的新执行编号；结果未知，未重复点击")
        checkpoint("deploying", deploy_run=run_number)
        async with asyncio.timeout(1800):
            while True:
                stages = page.locator(".str-run-stage-card")
                texts = await stages.all_text_contents()
                if any("运行失败" in value or "已取消" in value for value in texts):
                    raise ProcessFailure("Arbess 部署流水线未成功，请查看执行历史")
                targets = [value for value in texts if "镜像检测" in value or "Kubernetes部署" in value]
                if len(targets) == 2 and all("运行成功" in value for value in targets):
                    break
                await asyncio.sleep(5)
        # The successful UI must also show this exact image, not another user's run.
        await stages.filter(has_text="镜像检测").get_by_text("日志", exact=True).click()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            body = await page.locator("body").inner_text()
            if verify_rollout(body, title, run_number, data):
                return {"run": run_number, "url": pipeline_url(data["environment"], "history")}
            await asyncio.sleep(1)
        raise ProcessFailure("Arbess 虽显示成功，但未核验到本次镜像和目标服务滚动更新完成，不能确认部署完成")


async def login_browser(config):
    """Only invoked explicitly by the local user; no credentials are requested in chat."""
    async with browser_session(config, silent=False, login=True) as context:
        for url in (f"https://cnb.cool/{REPO}/-/tree/pavo-dev", ARBESS + "/#/pipeline"):
            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded")
        print("请在独立浏览器的两个标签页分别登录 CNB 和 Arbess。完成后关闭该浏览器窗口；登录状态仅保存在项目数据目录。", flush=True)
        while context.pages:
            await asyncio.sleep(1)
