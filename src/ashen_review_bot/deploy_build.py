"""CNB browser build, bound to one submitted run and its related child. No MCP/API."""
import asyncio
import re
import time
from urllib.parse import quote, urljoin, urlsplit

from .deploy_catalog import REPO, image_tag
from .process import ProcessFailure

BUILD_BASE = f"https://cnb.cool/{REPO}/-/build/logs/"
SUBMISSION_TIMEOUT = 600


def services_for(data):
    return data.get("selected_services") or [data["service"]]


def build_title(data, child=False):
    prefix = f"{image_tag(data['branch'], data['sha'])} 下 " if child else ""
    return "手动构建 " + prefix + ",".join(services_for(data)) + " 服务镜像"


def extract_tag(content, service, branch, sha):
    tags = set(re.findall(r"构建\s+" + re.escape(service) + r":([A-Za-z0-9_.-]+)\s+版本的服务镜像", content))
    if tags != {image_tag(branch, sha)}:
        raise ProcessFailure("构建页面的镜像 tag 与选定分支和提交不一致")
    return tags.pop()


def extract_image(lines, service, expected):
    pattern = rf"(?<![A-Za-z0-9_/.-])(docker\.cnb\.cool/{REPO}/{re.escape(service)}:([A-Za-z0-9_.-]+))(?![A-Za-z0-9_.-])"
    images = {m[0] for m in re.findall(pattern, "\n".join(lines)) if m[1] == expected}
    if len(images) != 1:
        raise ProcessFailure("未从本次成功构建日志中取得唯一匹配的镜像地址与 tag")
    return images.pop()


def build_sn(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != "cnb.cool" or parsed.query:
        return None
    match = re.fullmatch(r"/" + re.escape(REPO) + r"/-/build/logs/(cnb-[a-z0-9-]+)", parsed.path)
    return match[1] if match else None


class CNBBrowser:
    def __init__(self, context):
        self.context = context

    async def prepare(self, data):
        image_tag(data["branch"], data["sha"])
        page = await self.context.new_page()
        await page.goto(f"https://cnb.cool/{REPO}/-/tree/{quote(data['branch'], safe='/')}", wait_until="domcontentloaded")
        try:
            await page.get_by_role("button", name="执行", exact=True).wait_for(state="visible")
        except Exception:
            raise ProcessFailure("CNB 登录已失效、无构建权限或页面已变化；请在本机运行 deploy-login 登录") from None
        # The commit beside the branch history is the branch HEAD, not a file's last commit.
        history = page.get_by_role("link", name=re.compile(r"^\d+ 次提交$"))
        await history.wait_for(state="visible")
        info = await history.evaluate("el => ({history:el.getAttribute('href'), commits:[...el.parentElement.querySelectorAll('a')].map(a=>a.getAttribute('href')).filter(h=>h.includes('/-/commit/'))})")
        if (info["history"] != f"/{REPO}/-/commits/{quote(data['branch'], safe='/')}"
                or set(info["commits"]) != {f"/{REPO}/-/commit/{data['sha']}"}):
            raise ProcessFailure("CNB 网页分支或提交版本已变化，请重新打开表单")
        await page.get_by_role("button", name="执行", exact=True).click()
        await page.get_by_text("构建指定服务镜像", exact=True).click()
        form = page.locator("form").filter(has=page.get_by_role("button", name="构建指定服务镜像", exact=True))
        await form.wait_for(state="visible")
        paragraphs = await form.locator("p").all_text_contents()
        if paragraphs != ["事件web_trigger_build_image", "分支" + data["branch"]]:
            raise ProcessFailure("CNB 构建表单的事件或分支不一致，未提交")
        await form.get_by_role("textbox").click()
        # TDesign's custom checkbox does not expose native checked=true; verify rendered tags.
        services = services_for(data)
        for service in services:
            label = page.locator("label.t-checkbox").filter(has=page.get_by_role("checkbox", name=service * 2, exact=True))
            await label.click()
            await form.locator('.t-tag > span[title]').filter(has_text=service).wait_for(state="visible")
        selected = await form.locator(".t-tag > span[title]").all_text_contents()
        if len(selected) != len(services) or set(selected) != {f"{s} ({s})" for s in services}:
            raise ProcessFailure("CNB 服务选择回读不一致，未触发构建")
        await form.get_by_text("服务名", exact=True).click()  # close dropdown without submitting
        return page, form

    async def preflight(self, job):
        page, form = await self.prepare(job["data"])
        await form.get_by_role("button", name="取消", exact=True).click()
        await page.close()

    async def submitted_page(self, source, previous):
        deadline = time.monotonic() + SUBMISSION_TIMEOUT
        while time.monotonic() < deadline:
            # CNB normally stays on the tree and exposes this submission in a success dialog.
            # Never infer the run from the newest history entry (other users can submit too).
            dialog = source.locator(".t-dialog:visible").filter(has_text="触发 webTrigger 流水线").filter(has_text="查看构建结果：")
            links = dialog.locator("a[href]")
            evidence = await links.evaluate_all("els => els.map(e => ({url:e.href, text:e.textContent.trim()}))")
            matches = {(item["url"], build_sn(item["url"])) for item in evidence
                       if build_sn(item["url"]) and item["text"] == build_sn(item["url"])}
            if len(matches) == 1:
                url, sn = matches.pop()
                page = await self.context.new_page()
                await page.goto(url, wait_until="domcontentloaded")
                return page, sn
            if len(matches) > 1:
                raise ProcessFailure("CNB 成功弹窗包含多个构建编号；结果未知，未重复触发")
            # Also support a direct navigation or a new tab from this click.
            candidates = [(p, build_sn(p.url)) for p in self.context.pages if p is source or p not in previous]
            candidates = [(p, sn) for p, sn in candidates if sn]
            if len({sn for _, sn in candidates}) == 1:
                return candidates[0]
            await asyncio.sleep(0.5)
        raise ProcessFailure("CNB 提交后等待 10 分钟仍未取得本次构建页面；结果未知，未重复触发")

    async def wait_success(self, page, data, *, child=False):
        title = build_title(data, child)
        heading = page.get_by_role("link", name=title, exact=True)
        await heading.wait_for(state="visible")
        async with asyncio.timeout(3600):
            while True:
                evidence = await heading.evaluate("el => ({href:el.href, status:el.parentElement.querySelector('svg')?.id, statusClass:el.parentElement.querySelector('svg')?.getAttribute('class'), branch:document.querySelector('svg#branch')?.parentElement.textContent.trim()})")
                if (evidence["href"] != f"https://cnb.cool/{REPO}/-/commit/{data['sha']}"
                        or evidence["branch"] != data["branch"]):
                    raise ProcessFailure("本次构建的提交版本或分支不一致，停止部署")
                if evidence["status"] == "check-filled":
                    return
                if evidence["status"] in ("close-circle-filled", "close-filled", "stop-circle-filled") or any(
                        word in (evidence["statusClass"] or "") for word in ("text-error", "text-danger")):
                    raise ProcessFailure("CNB 构建失败或取消，停止部署")
                await asyncio.sleep(5)

    async def child_page(self, parent, data):
        title = build_title(data, child=True)
        await parent.get_by_text("相关构建", exact=True).click()
        row = parent.get_by_role("row").filter(has=parent.get_by_role("link", name=title, exact=True)).filter(has_text="api_trigger_build_selected_images")
        await row.wait_for(state="visible")
        commits = await row.locator('a[href*="/-/commit/"]').evaluate_all("els => els.map(el=>el.getAttribute('href'))")
        cells = await row.get_by_role("cell").all_text_contents()
        href = await row.get_by_role("link", name=title, exact=True).get_attribute("href")
        url = urljoin("https://cnb.cool", href or "")
        if (set(commits) != {f"/{REPO}/-/commit/{data['sha']}"} or cells[-1].strip() != data["branch"]
                or not build_sn(url) or build_sn(url) == build_sn(parent.url)):
            raise ProcessFailure("无法核验关联子构建、分支和版本，停止部署")
        page = await self.context.new_page()
        await page.goto(url, wait_until="domcontentloaded")
        return page

    async def read_images(self, child, data):
        images = {}
        for service in services_for(data):
            caption = f"构建 {service}:{image_tag(data['branch'], data['sha'])} 版本的服务镜像"
            block = child.locator("div.font-Hack.pb-2").filter(has=child.get_by_text(caption, exact=True))
            await block.wait_for(state="visible")
            actual_tag = extract_tag(await block.inner_text(), service, data["branch"], data["sha"])
            await block.get_by_text("echo env", exact=True).click()
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                try:
                    image = extract_image([await block.inner_text()], service, actual_tag)
                except ProcessFailure:
                    await asyncio.sleep(1)
                else:
                    images[service] = {"image_tag": actual_tag, "image": image}
                    break
            else:
                raise ProcessFailure(f"{service} 子构建已成功，但未读到本次服务和版本的实际镜像，停止部署")
        return images

    async def run(self, job, checkpoint):
        data = job["data"]
        page, form = await self.prepare(data)
        previous = set(self.context.pages)
        checkpoint("build_intent")
        await form.get_by_role("button", name="构建指定服务镜像", exact=True).click()
        page, sn = await self.submitted_page(page, previous)
        checkpoint("building", build_sn=sn, build_url=BUILD_BASE + sn)
        await self.wait_success(page, data)
        child = await self.child_page(page, data)
        checkpoint("building", child_build_url=BUILD_BASE + build_sn(child.url))
        await self.wait_success(child, data, child=True)
        images = await self.read_images(child, data)
        checkpoint("built", images=images)
        return images
