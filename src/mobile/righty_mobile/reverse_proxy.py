"""Authenticated reverse proxy on separate HTTPS origins, reached only via the tunnel."""
from __future__ import annotations

import asyncio
import hmac
import ipaddress
import secrets
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from starlette.background import BackgroundTask
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from .bridge import BridgeError
from .web_preview import Site, discover

PREFIX = "/.righty-preview/"
COOKIE = "__Host-righty-preview"
TTL = 1800
TICKET_TTL = 60
PRIVATE = {
    "Cache-Control": "private, no-store, no-transform",
    "Cloudflare-CDN-Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow",
    "Origin-Agent-Cluster": "?1",
    "Strict-Transport-Security": "max-age=31536000",
}
# The ticket never appears in an HTTP URL, access log, upstream request, or
# project document. Only this fixed page can redeem it, once, at its own origin.
BOOT = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Righty</title></head><body>Righty · …<script nonce="NONCE">
(async () => {
  const ticket = location.hash.slice(1);
  history.replaceState(null, "", location.pathname);
  const reply = status => {
    if (parent !== window) parent.postMessage({rightyPreview:status}, "PARENT");
  };
  try {
    if (!ticket) throw Error();
    const response = await fetch("./redeem", {method:"POST", body:ticket, redirect:"error"});
    if (!response.ok) throw Error();
    const {path} = await response.json();
    if (!(await fetch("./check")).ok) throw Error();
    reply("ready");
    location.replace(location.origin + path);
  } catch {
    reply("expired");
    document.body.textContent = "预览链接已失效，请从 Righty 重新打开。 Preview expired. Reopen from Righty.";
  }
})();
</script></body></html>"""


@dataclass
class Lease:
    host: str
    device: str
    tid: str
    project: Path
    site: Site
    key: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    cookie: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    tickets: dict = field(default_factory=dict)
    deadline: float = field(default_factory=lambda: time.monotonic() + TICKET_TTL)
    # Keep dev cookies server-side, scoped to one lease. Never relay a browser
    # cookie, Set-Cookie domain, tunnel identity, or shared connection pool.
    client: httpx.AsyncClient = field(default_factory=lambda: httpx.AsyncClient(
        trust_env=False, follow_redirects=False, timeout=httpx.Timeout(45, connect=4),
        limits=httpx.Limits(max_connections=32)))

    def ticket(self, path):
        now = time.monotonic()
        self.tickets = {k: v for k, v in self.tickets.items() if v[0] > now}
        while len(self.tickets) >= 8:
            del self.tickets[next(iter(self.tickets))]
        key = secrets.token_urlsafe(32)
        self.tickets[key] = (now + TICKET_TTL, path)
        return f"https://{self.host}{PREFIX}open#{key}"


class PreviewProxy:
    def __init__(self, hosts, parent, allowed):
        self.hosts, self.parent, self.allowed = hosts, parent, allowed
        self.leases = {}
        self.cleaner = None
        self.preview_port = None
        self.in_flight = 0
        self.check_lock = asyncio.Lock()
        self.checks = {}

    def active(self, lease):
        return (self.leases.get(lease.host) is lease and lease.deadline > time.monotonic()
                and self.allowed(lease.device, lease.tid, lease.project))

    async def valid(self, lease):
        if not self.active(lease):
            return False
        # Coalesce the listener checks for parallel module imports.
        async with self.check_lock:
            until, sites = self.checks.get(lease.project, (0, ()))
            if time.monotonic() >= until:
                try:
                    sites = await asyncio.to_thread(discover, lease.project)
                except (OSError, subprocess.SubprocessError):
                    return False
                self.checks[lease.project] = (time.monotonic() + .25, sites)
        return lease.site in sites and self.active(lease)

    async def drop(self, lease):
        if self.leases.get(lease.host) is lease:
            del self.leases[lease.host]
            self.checks.pop(lease.project, None)
            await lease.client.aclose()

    async def release(self, device, tid, session):
        for lease in list(self.leases.values()):
            if (device, tid, session) == (lease.device, lease.tid, lease.key):
                await self.drop(lease)
        return {"ok": True}

    async def issue(self, device, tid, project, site, path):
        for entry in list(self.leases.values()):
            if not self.active(entry):
                await self.drop(entry)
        lease = next((e for e in self.leases.values() if
                      (e.device, e.tid, e.project, e.site) == (device, tid, project, site)), None)
        if not lease:
            host = next((h for h in self.hosts if h not in self.leases), None)
            if not host:
                raise BridgeError(429, "no_slot", "预览地址都在使用中，请切换到兼容模式")
            lease = self.leases[host] = Lease(host, device, tid, project, site)
        if not self.cleaner or self.cleaner.done():
            self.cleaner = asyncio.create_task(self.reap())
        return {"session": lease.key, "url": lease.ticket(path), "external": lease.ticket(path),
                "expiresIn": TICKET_TTL}

    async def reap(self):
        while self.leases:
            await asyncio.sleep(5)
            for lease in list(self.leases.values()):
                if not await self.valid(lease):
                    await self.drop(lease)

    async def close(self):
        if self.cleaner:
            self.cleaner.cancel()
            await asyncio.gather(self.cleaner, return_exceptions=True)
        for entry in list(self.leases.values()):
            await self.drop(entry)

    def wrap(self, main):
        async def route(scope, receive, send):
            kind = scope["type"]
            if kind not in ("http", "websocket"):
                return await main(scope, receive, send)
            headers = Headers(scope=scope)
            host = headers.get("host", "")
            if host not in self.hosts and kind == "http":
                server = scope.get("server")
                if self.preview_port and server and server[1] == self.preview_port:
                    return await Response(status_code=421, headers=PRIVATE)(scope, receive, send)
                return await main(scope, receive, send)
            try:
                ipaddress.ip_address(headers.get("cf-connecting-ip", ""))
                trusted = (host in self.hosts and headers.getlist("host") == [host]
                           and headers.getlist("x-forwarded-proto") == ["https"])
            except ValueError:
                trusted = False
            if not trusted or self.in_flight >= 72:
                if kind == "websocket":
                    return await send({"type": "websocket.close", "code": 1008})
                return await Response(status_code=403 if not trusted else 503, headers=PRIVATE)(scope, receive, send)
            self.in_flight += 1
            try:
                if kind == "websocket":
                    return await self.socket(WebSocket(scope, receive, send), host)
                request = Request(scope, receive)
                response = await self.http(request, host)
                await response(scope, receive, send)
            finally:
                self.in_flight -= 1
        return route

    async def authorized(self, request, host):
        lease = self.leases.get(host)
        token = request.cookies.get(COOKIE, "")
        if not lease or not token.isascii() or not hmac.compare_digest(lease.cookie, token):
            return None
        if not await self.valid(lease):
            await self.drop(lease)
            return None
        return lease

    async def http(self, request, host):
        method, path, headers = request.method, request.url.path, request.headers
        origin = "https://" + host
        deny = Response(status_code=403, headers=PRIVATE)
        expired = PlainTextResponse("Preview expired. Reopen from Righty.", status_code=401, headers=PRIVATE)
        if "service-worker" in headers or headers.get("sec-fetch-dest") == "serviceworker":
            return deny
        if path == PREFIX + "open" and method == "GET":
            nonce = secrets.token_hex(18)
            parent = "https://" + self.parent
            return HTMLResponse(BOOT.replace("NONCE", nonce).replace("PARENT", parent), headers={
                **PRIVATE, "Content-Security-Policy": f"default-src 'none'; connect-src 'self'; "
                f"script-src 'nonce-{nonce}'; frame-ancestors {parent}; base-uri 'none'; form-action 'none'"})
        if (method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
                or headers.get("sec-fetch-site", "same-origin") not in {"same-origin", "none"}
                or (method not in {"GET", "HEAD"} or "origin" in headers) and headers.getlist("origin") != [origin]):
            return deny
        if path == PREFIX + "redeem" and method == "POST":
            lease = self.leases.get(host)
            if not lease:
                return expired
            ticket = b""
            async for chunk in request.stream():
                if len(ticket) + len(chunk) > 96:
                    return deny
                ticket += chunk
            grant = lease.tickets.pop(ticket.decode("ascii", "replace"), None)
            if not grant or grant[0] <= time.monotonic() or not await self.valid(lease):
                return expired
            replacing = request.cookies.get(COOKIE) != lease.cookie
            lease.deadline = time.monotonic() + TTL
            response = JSONResponse({"path": grant[1]}, headers=PRIVATE)
            if replacing:
                response.headers["Clear-Site-Data"] = '"cache", "storage"'
            response.set_cookie(COOKIE, lease.cookie, max_age=TTL, secure=True, httponly=True, samesite="strict")
            return response
        lease = await self.authorized(request, host)
        if not lease:
            return expired
        if path == PREFIX + "check":
            return Response(status_code=204, headers=PRIVATE)
        if path.startswith(PREFIX):
            return deny
        return await self.forward(lease, request)

    @staticmethod
    def target(request, site):
        raw = request.scope["raw_path"]
        query = request.scope["query_string"]
        if not raw.startswith(b"/") or raw.startswith(b"//") or b"\\" in raw or b"#" in raw + query:
            raise ValueError
        return httpx.URL(site.origin).copy_with(raw_path=raw + (b"?" + query if query else b""))

    async def forward(self, lease, req):
        try:
            url = self.target(req, lease.site)
            if url.host != lease.site.host.strip("[]") or url.port != lease.site.port:
                raise ValueError
            body = bytearray()
            async for chunk in req.stream():
                if len(body) + len(chunk) > 20 * 1024**2:
                    return Response(status_code=413, headers=PRIVATE)
                body.extend(chunk)
            allowed = {"accept", "accept-language", "content-type", "range", "if-range",
                       "if-modified-since", "if-none-match", "user-agent", "x-requested-with"}
            headers = {k: v for k, v in req.headers.items() if k.lower() in allowed}
            headers["accept-encoding"] = "identity"
            if "origin" in req.headers:
                headers["origin"] = lease.site.origin
            if "referer" in req.headers:
                headers["referer"] = lease.site.origin + "/"
            upstream = lease.client.build_request(req.method, url, content=bytes(body), headers=headers)
            if not await self.valid(lease):
                return Response(status_code=401, headers=PRIVATE)
            res = await lease.client.send(upstream, stream=True)
        except (httpx.HTTPError, ValueError, RuntimeError):
            return Response(status_code=502, headers=PRIVATE)
        if not self.active(lease):
            await res.aclose()
            return Response(status_code=401, headers=PRIVATE)
        output = {**PRIVATE, "Content-Security-Policy": f"frame-ancestors https://{self.parent}"}
        for name in ("content-type", "content-encoding", "content-language", "content-range",
                     "accept-ranges", "content-disposition", "etag", "last-modified", "vary"):
            if name in res.headers:
                output[name] = res.headers[name]
        if "location" in res.headers:
            try:
                location = res.headers["location"]
                dst = urlsplit(location)
                if dst.netloc:
                    if (dst.scheme not in ("", "http") or dst.hostname not in
                            ("localhost", lease.site.host.strip("[]")) or dst.port != lease.site.port):
                        raise ValueError
                    location = dst._replace(scheme="", netloc="").geturl() or "/"
                if dst.scheme and not dst.netloc or location.startswith("//") or "\\" in location:
                    raise ValueError
                output["location"] = location
            except ValueError:
                await res.aclose()
                return Response(status_code=403, headers=PRIVATE)

        async def chunks():
            try:
                async for chunk in res.aiter_raw():
                    if not self.active(lease):
                        break
                    yield chunk
            finally:
                await res.aclose()
        response = StreamingResponse(chunks(), status_code=res.status_code, headers=output,
                                     background=BackgroundTask(res.aclose))
        for policy in res.headers.get_list("content-security-policy"):
            response.headers.append("content-security-policy", policy)
        return response

    async def socket(self, ws, host):
        if ws.headers.getlist("origin") != ["https://" + host]:
            return await ws.close(code=1008)
        lease = await self.authorized(ws, host)
        if not lease:
            return await ws.close(code=1008)
        site = lease.site
        try:
            url = self.target(ws, site).copy_with(scheme="ws")
            # Pin the TCP destination even on a redirect. Never use an OS proxy.
            async with connect(str(url), proxy=None, origin=site.origin, host=site.host.strip("[]"),
                               port=site.port, subprotocols=ws.scope.get("subprotocols") or None,
                               max_size=4 * 1024**2, open_timeout=5, close_timeout=1) as upstream:
                await ws.accept(subprotocol=upstream.subprotocol)

                async def to_mac():
                    while self.active(lease):
                        msg = await ws.receive()
                        if msg["type"] == "websocket.disconnect":
                            return
                        if self.active(lease):
                            await upstream.send(msg["bytes"] if msg.get("bytes") is not None else msg["text"])

                async def to_phone():
                    async for msg in upstream:
                        if not self.active(lease):
                            return
                        if isinstance(msg, bytes):
                            await ws.send_bytes(msg)
                        else:
                            await ws.send_text(msg)

                async def watch():
                    while self.active(lease):
                        await asyncio.sleep(2)

                tasks = [asyncio.create_task(fn()) for fn in (to_mac, to_phone, watch)]
                try:
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except (OSError, WebSocketException, WebSocketDisconnect, ValueError, RuntimeError):
            pass
        try:
            await ws.close()
        except (OSError, RuntimeError, WebSocketDisconnect):
            pass
