"""HTTPS at Cloudflare's edge, private Unix socket from cloudflared to Righty."""

from __future__ import annotations

import errno
import fcntl
import ipaddress
import json
import os
import re
import socket
import stat
from pathlib import Path

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse, RedirectResponse, Response


def configured_host(path: Path) -> str | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    options = json.loads(raw)
    if set(options) == {"filePreviewScope"}:
        return None
    host = options["hostname"].lower()
    if (
        not re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host
        )
        or len(host) > 253
    ):
        raise ValueError("Expected a DNS hostname for the mobile tunnel")
    return host


def configured_previews(path: Path, host: str | None) -> tuple[str, ...]:
    if not host:
        return ()
    names = json.loads(path.read_text(encoding="utf-8")).get("previewHosts", [])
    if not isinstance(names, list) or len(names) > 8:
        raise ValueError("Expected a list of preview hosts")
    # Only sibling origins. Never delegate the paired hostname to a project.
    parent = host.partition(".")[2]
    for name in names:
        if (not isinstance(name, str) or name == host or len(name) > 253 or
                not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\." + re.escape(parent), name)):
            raise ValueError("Expected a separate sibling preview hostname")
    return tuple(dict.fromkeys(names))


class PrivateOrigin:
    """Own the socket until shutdown. Never remove another running listener."""

    def __init__(self, root: Path):
        self.path = root / "remote.sock"
        self.lock = None
        self.identity = None

    def bind(self):
        directory = self.path.parent.stat()
        if directory.st_uid != os.getuid() or directory.st_mode & 0o077:
            raise PermissionError("Tunnel origin directory must be private")
        lock = self.path.with_suffix(".lock").open("a")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if self.path.exists():
                if not stat.S_ISSOCK(self.path.lstat().st_mode):
                    raise FileExistsError("Origin path occupied")
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                    probe.settimeout(0.3)
                    if probe.connect_ex(str(self.path)) != errno.ECONNREFUSED:
                        raise OSError("Origin already active")
                self.path.unlink()
            sock.bind(str(self.path))
            self.identity = self.path.lstat().st_ino
            self.path.chmod(0o600)
            sock.listen(64)
            sock.setblocking(False)
            self.lock = lock
            return sock
        except BaseException:
            sock.close()
            lock.close()
            raise

    def close(self):
        if self.lock:
            try:
                if self.path.exists() and self.path.lstat().st_ino == self.identity:
                    self.path.unlink()
            finally:
                self.lock.close()
                self.lock = None


class TunnelApp:
    """Enforce the configured HTTPS origin even if another route points here."""

    def __init__(self, app, host: str):
        self.app = app
        self.host = host
        self.origin = "https://" + host

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        method = scope["method"]
        if headers.getlist("host") != [self.host]:
            return await Response(status_code=421)(scope, receive, send)
        if headers.getlist("x-forwarded-proto") != ["https"]:
            if method == "GET" and scope["path"] == "/":
                return await RedirectResponse(self.origin + "/", status_code=308)(
                    scope, receive, send
                )
            return await Response(status_code=403)(scope, receive, send)
        # Only the local connector can reach this socket. Never trust arbitrary XFF.
        try:
            peer = str(ipaddress.ip_address(headers.get("cf-connecting-ip", "")))
        except ValueError:
            return await Response(status_code=403)(scope, receive, send)
        if (
            (
                method not in ("GET", "HEAD")
                and headers.getlist("origin") != [self.origin]
            )
            or (
                scope["path"].startswith("/api/")
                and headers.get("sec-fetch-site", "same-origin") != "same-origin"
            )
            or "authorization" in headers
        ):
            return await Response(status_code=403)(scope, receive, send)
        if scope["path"].rstrip("/") == "/api/health":
            return await JSONResponse(
                {"ok": True}, headers={"Cache-Control": "no-store"}
            )(scope, receive, send)
        scope = dict(scope, scheme="https", client=(peer, 0), server=(self.host, 443))

        async def secure_send(message):
            if message["type"] == "http.response.start":
                outgoing = MutableHeaders(scope=message)
                outgoing["Strict-Transport-Security"] = "max-age=31536000"
                outgoing["Cache-Control"] = "private, no-store, no-transform"
                outgoing["X-Robots-Tag"] = "noindex, nofollow"
            await send(message)

        await self.app(scope, receive, secure_send)
