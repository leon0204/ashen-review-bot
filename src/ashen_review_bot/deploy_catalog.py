"""Read branch/service choices into an isolated repository; never mutate developer repos."""
import asyncio
import re

from .process import command, ProcessFailure

REPO = "example/team/agnes_core"
ENVIRONMENTS = {
    "dev": ("国际 dev", "开发环境-更新版本-国际", "000000000001"),
    "test_cn": ("国内 test", "测试环境-更新版本-国内", "000000000002"),
    "test": ("国际 test", "测试环境-更新版本-国际", "000000000003"),
}
ARBESS = "https://arbess.example.invalid"
MODES = {"build_deploy": "构建并部署", "deploy_only": "仅部署已有镜像"}


def valid_image_tag(tag):
    return isinstance(tag, str) and bool(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag))


def pipeline_url(environment, page="config"):
    return f"{ARBESS}/#/pipeline/{ENVIRONMENTS[environment][2]}/{page}"


def valid_branch(branch):
    return (isinstance(branch, str) and len(branch) <= 200
            and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", branch)
            and not any(s in branch for s in ("..", "//", "/.", ".lock"))
            and not branch.endswith(("/", ".")))


def image_tag(branch, sha):
    tag = branch.replace("/", "-") + "-" + sha
    if not valid_branch(branch) or not re.fullmatch(r"[0-9a-f]{40}", sha) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
        raise ProcessFailure("分支和提交版本无法组成合法镜像 tag")
    return tag


class Catalog:
    def __init__(self, config):
        self.config = config
        self.lock = asyncio.Lock()

    async def remote(self):
        source = self.config.repositories.get(REPO)
        if source is None:
            raise ProcessFailure("未配置 agnes_core 源仓库")
        url = (await command(["git", "-C", source, "remote", "get-url", "cnb"])).strip()
        # Existing authentication stays in Git/SSH. Do not persist an embedded credential.
        valid = url in (f"https://cnb.cool/{REPO}", f"https://cnb.cool/{REPO}.git",
                        f"git@cnb.cool:{REPO}.git", f"git@cnb.cool:{REPO}")
        if not valid:
            raise ProcessFailure("cnb remote 不是固定仓库的无凭据 URL")
        return source, url

    async def branches(self):
        source, _ = await self.remote()
        raw = await command(["git", "-C", source, "ls-remote", "--heads", "cnb"], timeout=90)
        refs = {}
        for line in raw.splitlines():
            sha, sep, ref = line.partition("\t")
            branch = ref.removeprefix("refs/heads/")
            if sep and ref.startswith("refs/heads/") and re.fullmatch(r"[0-9a-f]{40}", sha) and valid_branch(branch):
                refs[branch] = sha
        if not refs:
            raise ProcessFailure("未取得可选择的 CNB 分支")
        return refs

    async def services(self, branch, sha):
        image_tag(branch, sha)
        _, url = await self.remote()
        root = self.config.data_dir / "deploy-catalog.git"
        async with self.lock:
            if not root.exists():
                await command(["git", "clone", "--bare", "--filter=blob:none", "--no-tags", "--single-branch", "--depth=1", "--branch", branch, url, root], timeout=120)
                root.chmod(0o700)
            await command(["git", "-C", root, "fetch", "--no-tags", "--depth=1", "--filter=blob:none", "origin", "refs/heads/" + branch], timeout=120)
            current = (await command(["git", "-C", root, "rev-parse", "FETCH_HEAD"])).strip()
            if current != sha:
                raise ProcessFailure("选择期间分支已更新，请重新打开发布表单")
            raw = await command(["git", "-C", root, "show", sha + ":.cnb/web_trigger.yml"])
            choices = sorted(set(re.findall(r"(?m)^\s+value:\s*(kw-[a-z0-9-]+-service)\s*$", raw)))
            if not choices:
                raise ProcessFailure("选定分支没有可验证的服务列表")
            return choices
