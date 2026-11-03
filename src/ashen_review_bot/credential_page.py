"""LAN-only credential form and durable, once-per-missing-episode group notice."""
import asyncio
import hashlib
import html
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import secrets
import time
from urllib.parse import parse_qs, urlsplit

from .process import ProcessFailure, command
from . import credentials

log = logging.getLogger("ashen")


class InvalidForm(ValueError):
    def __init__(self, reason, message):
        self.reason, self.message = reason, message
        super().__init__(message)


async def boot_id():
    # Stable over service restarts, changes when macOS actually reboots.
    value = (await command(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"])).strip()
    if not re.fullmatch(r"[A-Fa-f0-9-]{36}", value):
        raise ProcessFailure("无法核对本次系统启动标识")
    return value


async def lan_origin(config):
    if config.credential_page_public_url:
        return config.credential_page_public_url.rstrip("/")
    route = await command(["/sbin/route", "-n", "get", "default"])
    match = re.search(r"interface:\s*([A-Za-z0-9]+)", route)
    if not match:
        raise ProcessFailure("尚无可用内网地址")
    address = (await command(["/usr/sbin/ipconfig", "getifaddr", match[1]])).strip()
    ip = ipaddress.ip_address(address)
    if not ip.is_private or ip.is_loopback or ip.is_unspecified:
        raise ProcessFailure("默认网卡未提供内网地址，请配置 credential_page_public_url")
    return f"http://{address}:{config.credential_page_port}"


class CredentialPage:
    def __init__(self, config, store, scheduler, lark):
        self.config, self.store, self.scheduler, self.lark = config, store, scheduler, lark
        self.server = None
        self.origin = ""
        self.boot = ""
        self.csrf = secrets.token_urlsafe(24)
        self.submit_lock = asyncio.Lock()
        self.clients = set()

    @property
    def ready(self):
        return bool(os.environ.get(self.config.scheduled_pr_token_env))

    @property
    def url(self):
        return self.origin + "/pr-token" if self.origin else ""

    def publish_status(self, **extra):
        self.store.set("credential_page", {"listening": self.server is not None, "url": self.url,
            "credential_ready": self.ready, "updated": time.time(), **extra})

    def render(self, message="", error=False):
        template = Path(__file__).with_name("templates").joinpath("credential.html").read_text()
        values = {"author": self.config.scheduled_pr_author, "name": self.config.credential_contact_name,
                  "repo": self.config.allowed_repo, "head": self.config.scheduled_pr_head,
                  "base": self.config.scheduled_pr_base, "csrf": self.csrf,
                  "routes": self.config.pr_routes_label, "interval": self.config.pr_interval_label,
                  "storage_hint": "Token 保存在本机配置，重启后自动读取。" if self.config.scheduled_pr_credentials_file else "Token 仅用于本次服务运行，重启后需重新填写。",
                  "status": "已配置 · 定时提单已恢复" if self.ready else "等待填写 · 定时提单暂停",
                  "message": message or ("Token 已验证，阿审会自动检查并按计划提 PR。可以关闭此页面。" if self.ready else "填写你自己的 SXDevOps MCP Token，验证成功后自动恢复。"),
                  "message_class": "error" if error else "", "form_hidden": "hidden" if self.ready else ""}
        for key, value in values.items():
            template = template.replace("{{" + key + "}}", html.escape(str(value), quote=True))
        return template

    async def submit(self, token):
        if not token or len(token) > 16000 or any(ord(c) < 33 or ord(c) > 126 for c in token):
            return 400, "请输入有效的 SXDevOps MCP Token。"
        async with self.submit_lock:
            if self.ready:
                return 409, "Token 已配置，无需重复填写。"
            with self.store.db:
                self.store.db.execute("BEGIN IMMEDIATE")
                if self.store.get("stop_requested", False):
                    return 503, "服务正在切换，请稍后重新打开页面。"
                self.store.db.execute("INSERT OR REPLACE INTO meta VALUES ('credential_submission_running','true')")
            try:
                # Validate in a separate connection; never temporarily replace the live env.
                await self.scheduler.verify_connection(token=token)
                try:
                    credentials.save(self.config, token)
                except OSError:
                    log.warning("creator_credential_save_failed")
                    return 503, "Token 已验证，但本机配置保存失败，请检查数据目录后重新提交。"
                os.environ[self.config.scheduled_pr_token_env] = token
                episode = self.store.get("credential_notice", {})
                if episode:
                    self.store.set("credential_notice", {**episode, "resolved": True, "resolved_at": time.time()})
                self.store.set("scheduled_pr", {**self.scheduler.result("credential_configured"), "next_check_at": 0})
                self.csrf = secrets.token_urlsafe(24)
                self.publish_status(last_submission_at=time.time())
                log.info("scheduled_pr_credential_configured")
                return 200, "Token 已验证，定时提单已恢复。可以关闭此页面。"
            except Exception as exc:
                log.warning("credential_validation_failed type=%s", type(exc).__name__)
                return 400, "验证未通过。请确认填写的是你本人 SXDevOps 的 MCP Token，且该账号已接通 CNB 并能访问目标仓库。"
            finally:
                self.store.set("credential_submission_running", False)

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.clients.add(task)
        status, body, content_type = 400, "请求无效", "text/plain; charset=utf-8"
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            if len(head) > 8192:
                raise ValueError("headers")
            lines = head.decode("ascii").split("\r\n")
            method, path, protocol = lines[0].split(" ")
            headers = {}
            for line in lines[1:]:
                if not line:
                    continue
                key, value = line.split(":", 1)
                key = key.strip().lower()
                if key in headers:
                    raise ValueError("duplicate header")
                headers[key] = value.strip()
            if protocol != "HTTP/1.1" or "transfer-encoding" in headers:
                raise ValueError("protocol")
            if method == "GET" and path == "/health":
                status, body, content_type = 200, json.dumps({"ok": True, "credential_ready": self.ready}), "application/json"
            elif method == "GET" and path in ("/", "/pr-token"):
                status, body, content_type = 200, self.render(), "text/html; charset=utf-8"
            elif method == "POST" and path == "/pr-token":
                origin = headers.get("origin")
                if origin and urlsplit(origin).netloc != headers.get("host"):
                    raise InvalidForm("origin", "页面来源校验未通过，请重新打开填写页后提交。")
                length = int(headers.get("content-length", "0"))
                if not 0 < length <= 32768 or headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
                    raise ValueError("body")
                raw = await asyncio.wait_for(reader.readexactly(length), 10)
                values = parse_qs(raw.decode("utf-8"), max_num_fields=4, keep_blank_values=True)
                if set(values) != {"csrf", "token"} or any(len(v) != 1 for v in values.values()):
                    raise InvalidForm("fields", "填写内容格式无效，请重新打开填写页后提交。")
                if not secrets.compare_digest(values["csrf"][0], self.csrf):
                    raise InvalidForm("stale_form", "页面已更新，请在下方重新填写并提交。")
                status, message = await self.submit(values["token"][0].strip())
                body, content_type = self.render(message, status != 200), "text/html; charset=utf-8"
            else:
                status, body = 404, "页面不存在"
        except InvalidForm as exc:
            body, content_type = self.render(exc.message, True), "text/html; charset=utf-8"
            log.info("credential_form_rejected reason=%s", exc.reason)
        except (ValueError, UnicodeError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
            body, content_type = self.render("请求格式无效，请重新打开填写页后提交。", True), "text/html; charset=utf-8"
            log.info("credential_form_rejected reason=malformed_request")
        except Exception as exc:
            status, body = 500, "暂时无法处理，请稍后重试"
            log.warning("credential_page_request_failed type=%s", type(exc).__name__)
        finally:
            try:
                payload = body.encode("utf-8")
                writer.write((f"HTTP/1.1 {status} Response\r\nContent-Type: {content_type}\r\nContent-Length: {len(payload)}\r\n"
                              # no-referrer makes native browser form POSTs send Origin: null.
                              "Cache-Control: no-store\r\nReferrer-Policy: same-origin\r\nX-Content-Type-Options: nosniff\r\n"
                              "Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'\r\n"
                              "Connection: close\r\n\r\n").encode("ascii") + payload)
                await writer.drain()
            except (ConnectionError, OSError):
                pass
            writer.close()
            self.clients.discard(task)

    def episode(self):
        note = self.store.get("credential_notice", {})
        if not note or note.get("boot_id") != self.boot or note.get("resolved"):
            note = {"id": secrets.token_hex(16), "boot_id": self.boot, "url": self.url,
                    "state": "pending", "attempts": 0, "created": time.time(), "resolved": False}
            self.store.set("credential_notice", note)
        return note

    async def notify_once(self):
        if not self.config.credential_notify_group:
            return
        note = self.episode()
        if note["state"] in ("sent", "unknown") or time.time() < note.get("next_at", 0):
            return
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            if self.store.get("stop_requested", False):
                return
            self.store.db.execute("INSERT OR REPLACE INTO meta VALUES ('credential_notice_running','true')")
        try:
            if not note.get("message_id"):
                if note["attempts"] >= 3 or (note.get("first_try") and time.time() - note["first_try"] > 3300):
                    self.store.set("credential_notice", {**note, "state": "unknown"})
                    return
                note.update(state="sending", first_try=note.get("first_try", time.time()), attempts=note["attempts"] + 1)
                self.store.set("credential_notice", note)
                key = hashlib.sha256(("ashen-credential:" + note["id"]).encode()).hexdigest()[:48]
                note["message_id"] = await self.lark.credential_notice(note["url"], key)
                note["state"] = "verifying"
                current = self.store.get("credential_notice", {})
                if current.get("id") == note["id"]:
                    note["resolved"] = current.get("resolved", False)
                self.store.set("credential_notice", note)
            await self.lark.credential_notice_readback(note["message_id"], note["url"])
            note.update(state="sent", verified_at=time.time())
            # The form can finish while the network readback is in flight.
            current = self.store.get("credential_notice", {})
            if current.get("id") == note["id"]:
                note["resolved"] = current.get("resolved", False)
            self.store.set("credential_notice", note)
            log.info("credential_notice_verified message=%s", note["message_id"])
        except Exception as exc:
            current = self.store.get("credential_notice", {})
            if current.get("id") == note["id"]:
                note["resolved"] = current.get("resolved", False)
            self.store.set("credential_notice", {**note, "next_at": time.time() + 60, "error": type(exc).__name__})
            log.warning("credential_notice_unconfirmed type=%s", type(exc).__name__)
        finally:
            self.store.set("credential_notice_running", False)

    async def run(self, stop):
        if not self.config.credential_page_enabled:
            await stop.wait()
            return
        self.boot = await boot_id()
        self.store.set("credential_submission_running", False)
        self.store.set("credential_notice_running", False)
        try:
            self.server = await asyncio.start_server(self.handle, self.config.credential_page_host,
                                                     self.config.credential_page_port, limit=32768)
            while not stop.is_set():
                error = ""
                if not self.origin:
                    try:
                        self.origin = await lan_origin(self.config)
                    except Exception:
                        error = "等待可用内网地址"
                self.publish_status(error=error)
                if self.ready:
                    note = self.store.get("credential_notice", {})
                    if note and not note.get("resolved"):
                        self.store.set("credential_notice", {**note, "resolved": True, "resolved_at": time.time()})
                if self.config.scheduled_pr_enabled and not self.ready and self.url:
                    await self.notify_once()
                try:
                    await asyncio.wait_for(stop.wait(), 10)
                except TimeoutError:
                    pass
        finally:
            if self.server:
                self.server.close()
                await self.server.wait_closed()
                self.server = None
            for task in list(self.clients):
                task.cancel()
            await asyncio.gather(*self.clients, return_exceptions=True)
            self.publish_status()
