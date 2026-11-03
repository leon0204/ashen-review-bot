"""Only registered CNB MCP tools; no CNB REST fallback or credential files."""
from contextlib import asynccontextmanager
import asyncio
import json
import os
import re

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .process import command, ProcessFailure
from .runtime import codex_binary

READ_TOOLS = {"cnb_get_pull", "cnb_list_pull_comments"}
PUBLICATION_TOOLS = {"cnb_create_pull_comment", "cnb_approve_pull"}
SCHEDULE_READ_TOOLS = {"cnb_get_pull", "cnb_list_pulls"}
SCHEDULE_TOOLS = SCHEDULE_READ_TOOLS | {"cnb_create_pull"}


class CredentialFailure(ProcessFailure):
    """The remote service explicitly rejected the supplied credential."""


def credential_failure(exc):
    if isinstance(exc, CredentialFailure):
        return True
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 403):
        return True
    return any(credential_failure(child) for child in getattr(exc, "exceptions", ()))


async def registered_transport(config):
    data = json.loads(await command([codex_binary(config.codex_bin), "mcp", "get", config.mcp_server, "--json"]))
    transport = data.get("transport", {})
    if not data.get("enabled") or transport.get("type") != "streamable_http":
        raise ProcessFailure("CNB MCP session capability not activated")
    if transport.get("http_headers_helper"):
        raise ProcessFailure("MCP 动态 header helper 尚不支持；未执行任何凭据辅助命令")
    return transport


@asynccontextmanager
async def session(config, *, token_env=None, token_value=None, required_tools=None):
    transport = await registered_transport(config)
    headers = connection_headers(transport, token_env, token_value)
    async with httpx.AsyncClient(headers=headers, timeout=45) as client:
        async with streamable_http_client(transport["url"], http_client=client) as (read, write, _):
            async with ClientSession(read, write) as sess:
                await sess.initialize()
                names = {t.name for t in (await sess.list_tools()).tools}
                if not (READ_TOOLS if required_tools is None else required_tools) <= names:
                    raise ProcessFailure("CNB MCP session capability not activated: 所需工具未注册")
                yield sess


def connection_headers(transport, token_env=None, token_value=None):
    headers = dict(transport.get("http_headers") or {})
    if token_env and any(k.lower() == "x-cnb-personal-token" for k in
                         [*headers, *(transport.get("env_http_headers") or {})]):
        raise ProcessFailure("当前 MCP 另附个人 CNB Token，不能只替换 SXDevOps 身份")
    for header, variable in (transport.get("env_http_headers") or {}).items():
        if token_env and header.lower() == "authorization":
            continue
        if variable not in os.environ:
            raise ProcessFailure("CNB MCP 所需环境变量缺失")
        headers[header] = os.environ[variable]
    variable = token_env or transport.get("bearer_token_env_var")
    if variable:
        value = token_value if token_value is not None else os.environ.get(variable)
        if not value:
            raise ProcessFailure("CNB MCP 现有 bearer 环境变量未注入进程")
        if token_env:
            original = transport.get("bearer_token_env_var")
            if original == token_env or (original and os.environ.get(original) == value):
                raise ProcessFailure("提单 Token 与审批 Token 相同，请使用组员的 SXDevOps MCP Token")
        headers = {k: v for k, v in headers.items() if k.lower() != "authorization"}
        headers["Authorization"] = "Bearer " + value
    return headers


async def call(sess, name, arguments, *, publication=False, scheduled=False):
    if name not in READ_TOOLS and not (publication and name in PUBLICATION_TOOLS) and not (scheduled and name in SCHEDULE_TOOLS):
        raise ValueError("拒绝未授权的 CNB 工具")
    result = await sess.call_tool(name, arguments)
    if result.isError:
        text = " ".join(c.text for c in result.content if c.type == "text")
        if re.search(r"\b(?:401|403|unauthorized|forbidden)\b|(?:token|credential).{0,30}(?:expired|invalid)|令牌.{0,15}(?:过期|无效)", text, re.I):
            raise CredentialFailure("CNB MCP 凭据已失效或无目标仓库权限")
        scopes = re.findall(r"\b(?:repo|pull|project|build)[a-z_-]*:[a-z_:]+\b", text)
        raise ProcessFailure("CNB MCP 工具失败" + ("，scope: " + ", ".join(sorted(set(scopes))) if scopes else ""))
    for part in result.content:
        if part.type == "text":
            try:
                return json.loads(part.text)
            except ValueError:
                pass
    if result.structuredContent is not None:
        return result.structuredContent
    raise ProcessFailure("CNB MCP 返回结构不支持")


def validate(snapshot, config, number):
    if int(snapshot.get("number", 0)) != number:
        raise ProcessFailure("MCP PR 编号不匹配")
    for side in ("base", "head"):
        branch = snapshot.get(side, {})
        if not re.fullmatch(r"[0-9a-f]{40}", branch.get("sha", "")):
            raise ProcessFailure("CNB 缺少精确 SHA")
        if branch.get("repo", {}).get("path") != config.allowed_repo:
            raise ProcessFailure("第一版仅审查同仓库 PR；未获取跨仓库代码")
        ref = branch.get("ref", "")
        if not ref.startswith("refs/heads/") or any(x in ref for x in ("..", "~", "^", ":", " ", "\\", "\n")):
            raise ProcessFailure("CNB 返回不受支持的分支 ref")
    return snapshot


async def snapshot(config, number, comments=False):
    async with asyncio.timeout(120):
        async with session(config) as sess:
            pull = validate(await call(sess, "cnb_get_pull", {"repo": config.allowed_repo, "number": number}), config, number)
            found = []
            if comments:
                found = await comments_for(sess, config, number)
            return pull, found


async def comments_for(sess, config, number):
    found = []
    for page in range(1, 101):
        data = await call(sess, "cnb_list_pull_comments", {"repo": config.allowed_repo, "number": number, "page": page, "per_page": 100})
        if not isinstance(data, list):
            raise ProcessFailure("CNB 评论分页结构不支持，不能宣称完整覆盖")
        found.extend(data)
        if len(data) < 100:
            return found
    raise ProcessFailure("CNB 评论超过 100 页，停止不完整审查")
