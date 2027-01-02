"""Discover local project servers without probing ports. Scope previews to one device and thread."""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import secrets
import subprocess
import time
import weakref
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .bridge import BridgeError
from .web_browser import Browser


@dataclass(frozen=True)
class Site:
    pid: int
    host: str
    port: int
    name: str
    cwd: Path

    @property
    def origin(self):
        return f"http://{self.host}:{self.port}"

    @property
    def ref(self):
        return hashlib.sha256(f"{self.pid}\0{self.origin}\0{self.cwd}".encode()).hexdigest()[:32]


def _lsof(*options):
    proc = subprocess.run(["/usr/sbin/lsof", "-nP", "-a", "-u", str(os.getuid()), *options, "-F0pcnt"],
                          timeout=2, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    for value in proc.stdout.split(b"\0"):
        value = value.lstrip(b"\n")
        if value:
            yield chr(value[0]), os.fsdecode(value[1:])


def discover(project):
    if project in (Path("/"), Path.home()) or not project.is_absolute():
        return []
    # Do not visit any services during discovery. Only consider development
    # runtimes owned by this user with a cwd under the authorized project.
    candidates = {}
    pid = 0
    for key, value in _lsof("-iTCP", "-sTCP:LISTEN"):
        if key == "p":
            pid, name, family = int(value), "", ""
        elif key == "c":
            name = value
        elif key == "t":
            family = value
        elif key == "n" and re.fullmatch(
                r"node|next-server.*|bun|deno|python[0-9.]*|ruby|php|java|dotnet|vite|uvicorn|gunicorn|go|esbuild",
                name, re.I):
            host, _, port = value.rpartition(":")
            if host not in {"*", "127.0.0.1", "[::1]"} or not port.isdecimal():
                continue
            if not 1024 <= int(port) <= 65535 or int(port) in {9222, 9229}:
                continue
            ip = "[::1]" if family == "IPv6" else "127.0.0.1"
            candidates.setdefault(pid, []).append((ip, int(port), name))
    if not candidates:
        return []
    result = {}
    for key, value in _lsof("-p", ",".join(map(str, candidates)), "-d", "cwd"):
        if key == "p":
            pid = int(value)
        elif key == "n" and pid in candidates:
            cwd = Path(value)
            if not cwd.is_relative_to(project) or ".." in cwd.parts:
                continue
            for host, port, name in candidates[pid]:
                site = Site(pid, host, port, name, cwd)
                result[site.origin] = site
    return sorted(result.values(), key=lambda site: site.port)[:32]


def invalid():
    return BridgeError(400, "bad_preview", "无效的预览操作")


def unavailable():
    return BridgeError(409, "site_unavailable", "开发服务已停止或不属于当前项目")


def viewport(body):
    w, h = body.get("width"), body.get("height")
    if type(w) is not int or type(h) is not int or not (300 <= w <= 1440 and 360 <= h <= 1200):
        raise invalid()
    return w, h


def validate(action, body):
    fields = {"proxy": ("ref", "link"), "release": (), "list": (), "open": ("ref", "link", "width", "height"), "resize": ("width", "height"),
              "frame": (), "tap": ("x", "y"), "scroll": ("x", "y", "dx", "dy"),
              "text": ("text", "enter"), "back": (), "reload": (), "close": (), "erase": ()}
    if not isinstance(action, str) or action not in fields or set(body) - {"action", "session", "tag", *fields[action]}:
        raise invalid()
    if action in ("open", "resize"):
        viewport(body)
    for key in ("ref", "link", "session", "tag", "text"):
        if key in body and (not isinstance(body[key], str) or len(body[key]) > 2048):
            raise invalid()
    if action == "text" and "text" not in body:
        raise invalid()
    if action in ("tap", "scroll"):
        for name in fields[action]:
            v = body.get(name)
            lo, hi = (-2, 2) if name.startswith("d") else (0, 1)
            if type(v) not in (float, int) or not lo <= v <= hi:
                raise invalid()


def link_path(site, link, thread):
    # The phone may identify a link, never choose a URL to forward.
    if not link:
        return "/"
    try:
        parsed = urlsplit(link)
        if (parsed.scheme != "http" or parsed.hostname not in ("localhost", "127.0.0.1", "::1", "0.0.0.0")
                or parsed.port != site.port or "@" in parsed.netloc or re.search(r"[\x00-\x20\\]", link)):
            raise invalid()
    except ValueError:
        raise invalid() from None
    path = parsed.path or "/"
    if path.startswith("//"):
        raise invalid()
    if path == "/" and not parsed.query and not parsed.fragment:
        return "/"
    pattern = re.compile(re.escape(link) + r"""(?=$|[\s<>"'\x60)\]，。])""")
    for turn in thread.get("turns") or []:
        for item in turn.get("items") or []:
            key = {"agentMessage": "text", "commandExecution": "aggregatedOutput"}.get(item.get("type"))
            if key and pattern.search(item.get(key) or ""):
                return path + ("?" + parsed.query if parsed.query else "") + ("#" + parsed.fragment if parsed.fragment else "")
    raise invalid()


@dataclass
class Session:
    key: str
    tid: str
    project: Path
    site: Site
    browser: Browser
    touched: float


class Previews:
    def __init__(self, svc, store, allow):
        self.svc, self.store, self.allow = svc, store, allow
        self.active = {}
        self.proxy = None
        self.locks = weakref.WeakValueDictionary()
        self.cleaner = None

    def allowed(self, device, tid, project):
        return (self.store.is_device_active(device) and str(project) in self.allow.snapshot()["cwds"]
                and self.allow.is_allowed(tid, str(project)))

    async def discard(self, device):
        entry = self.active.pop(device, None)
        if entry:
            await entry.browser.close()

    async def reap(self):
        while self.active:
            await asyncio.sleep(5)
            for device in list(self.active):
                lock = self.locks.setdefault(device, asyncio.Lock())
                if lock.locked():
                    continue
                async with lock:
                    entry = self.active.get(device)
                    if entry and (time.monotonic() - entry.touched > 60
                                  or not self.allowed(device, entry.tid, entry.project)):
                        await self.discard(device)

    async def close(self):
        if self.cleaner:
            self.cleaner.cancel()
            await asyncio.gather(self.cleaner, return_exceptions=True)
        for device in list(self.active):
            await self.discard(device)

    async def request(self, device, tid, body):
        action = body.get("action")
        validate(action, body)
        if action == "release" and self.proxy:
            return await self.proxy.release(device, tid, body.get("session"))
        if action in ("list", "open", "proxy"):
            thread = await self.svc._read_thread_readonly(tid, include_turns=False)
            cwd = thread.get("cwd") or ""
            if not Path(cwd).is_absolute() or thread.get("id") != tid:
                raise unavailable()
            project = Path(cwd).resolve()
            if not self.allowed(device, tid, project):
                raise BridgeError(403, "project_required", "请先在 Mac 上授权此项目目录")
            try:
                sites = await asyncio.to_thread(discover, project)
            except (OSError, subprocess.SubprocessError):
                raise BridgeError(503, "no_discovery", "无法读取项目服务") from None
            if action == "list":
                return {"native": bool(self.proxy and self.proxy.hosts), "sites": [{"ref": s.ref, "port": s.port, "name": s.name} for s in sites]}
            site = next((s for s in sites if s.ref == body.get("ref")), None)
            if not site:
                raise unavailable()
            link = body.get("link")
            if link and not re.fullmatch(r"http://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]):\d+/?", link):
                thread = await self.svc._read_thread_readonly(tid, include_turns=True)
                if thread.get("id") != tid or thread.get("cwd") != cwd:
                    raise unavailable()
            path = link_path(site, link, thread)
            if action == "proxy":
                if not self.proxy or not self.proxy.hosts:
                    raise unavailable()
                return await self.proxy.issue(device, tid, project, site, path)

        async with self.locks.setdefault(device, asyncio.Lock()):
            entry = self.active.get(device)
            if action == "open":
                await self.discard(device)
                if len(self.active) >= 3:
                    raise BridgeError(429, "busy", "预览繁忙，请稍后重试")
                entry = Session(secrets.token_urlsafe(24), tid, project, site, Browser(site.origin), time.monotonic())
                self.active[device] = entry
                if not self.cleaner or self.cleaner.done():
                    self.cleaner = asyncio.create_task(self.reap())
            elif not entry or entry.tid != tid or entry.key != body.get("session"):
                raise BridgeError(409, "expired", "预览已结束，请重新打开")
            try:
                if action == "close":
                    await self.discard(device)
                    return {"ok": True}
                async with asyncio.timeout(12):
                    if (not self.allowed(device, tid, entry.project)
                            or entry.site not in await asyncio.to_thread(discover, entry.project)):
                        raise unavailable()
                    if action == "open":
                        await entry.browser.start(path, *viewport(body))
                    else:
                        await entry.browser.interact(action, body)
                    result = await entry.browser.frame(body.get("tag"))
                    if not self.allowed(device, tid, entry.project):
                        raise unavailable()
                    entry.touched = time.monotonic()
                    return {**result, "session": entry.key}
            except BaseException as exc:
                await self.discard(device)
                if isinstance(exc, FileNotFoundError):
                    raise BridgeError(503, "no_browser", "请在 Mac 上安装 Chrome 或 Edge") from None
                if isinstance(exc, (OSError, RuntimeError, ValueError, subprocess.SubprocessError)):
                    raise BridgeError(503, "cannot_preview", "网页预览中断，请检查开发服务") from None
                raise
