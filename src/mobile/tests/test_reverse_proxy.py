"""Local tunnel tests. Traffic outside the paired origin never enters Righty."""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
import websockets
from starlette.applications import Starlette
from starlette.responses import JSONResponse

from righty_mobile.bridge import BridgeError
from righty_mobile.reverse_proxy import COOKIE, PREFIX, PreviewProxy
from righty_mobile.tunnel import configured_previews
from righty_mobile.web_preview import Site

PARENT = "righty.redig.test"
HOSTS = tuple(f"righty-preview-{i}.redig.test" for i in range(1, 4))
EDGE = {"CF-Connecting-IP": "203.0.113.7", "X-Forwarded-Proto": "https"}


class ConfigTests(unittest.TestCase):
    def test_siblings(self):
        with tempfile.TemporaryDirectory() as d:
            config = Path(d) / "mobile.json"
            for name in (PARENT, "*.redig.test", "example.com", "p.redig.test:22", "a.b.redig.test"):
                config.write_text(json.dumps({"previewHosts": [name]}))
                with self.assertRaises(ValueError):
                    configured_previews(config, PARENT)
            config.write_text(json.dumps({"previewHosts": HOSTS}))
            self.assertEqual(configured_previews(config, PARENT), HOSTS)


class TunnelPreviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ok = True
        self.proxy = PreviewProxy(HOSTS, PARENT, lambda *_: self.ok)
        self.addAsyncCleanup(self.proxy.close)
        self.project = Path("/tmp/test")
        self.site = Site(1, "127.0.0.1", 5173, "node", self.project)
        self.sites = self.enterContext(patch("righty_mobile.reverse_proxy.discover", return_value=[self.site]))
        self.app = self.proxy.wrap(Starlette())
        self.origin = "https://" + HOSTS[0]
        self.web = await self.enterAsyncContext(httpx.AsyncClient(
            base_url=self.origin, headers=EDGE, transport=httpx.ASGITransport(app=self.app)))
        self.grant = await self.proxy.issue("A", "thread", self.project, self.site, "/demo?q=1#hero")
        self.lease = self.proxy.leases[HOSTS[0]]
        self.token = urlsplit(self.grant["url"]).fragment

    async def redeem(self, token=None):
        return await self.web.post(PREFIX + "redeem", content=token or self.token, headers={"Origin": self.origin})

    async def test_single_use(self):
        self.assertEqual((await self.web.get("/")).status_code, 401)
        page = await self.web.get(self.grant["url"])
        self.assertNotIn(self.token, page.text)
        self.assertIn("no-store", page.headers["cache-control"])
        self.assertEqual((await self.web.post(PREFIX+"redeem", content=self.token)).status_code, 403)
        results = await asyncio.gather(self.redeem(), self.redeem())
        self.assertEqual(sorted(r.status_code for r in results), [200, 401])
        ok = next(r for r in results if r.status_code == 200)
        self.assertEqual(ok.json()["path"], "/demo?q=1#hero")
        for term in (COOKIE, "Secure", "HttpOnly", "SameSite=strict"):
            self.assertIn(term, ok.headers["set-cookie"])
        self.assertIn("storage", ok.headers["clear-site-data"])
        self.assertNotIn("cookies", ok.headers["clear-site-data"])
        self.assertEqual((await self.web.get(PREFIX+"check")).status_code, 204)
        self.assertEqual((await self.web.get(PREFIX+"check", headers={"x-forwarded-proto":"http"})).status_code, 403)
        await self.proxy.release("B", "thread", self.grant["session"])
        self.assertTrue(self.proxy.active(self.lease))
        await self.proxy.release("A", "thread", self.grant["session"])
        self.assertEqual((await self.web.get(PREFIX+"check")).status_code, 401)

    async def test_preview_listener_never_routes_to_paired_site(self):
        self.proxy.preview_port = 18765
        async with httpx.AsyncClient(
            base_url="http://127.0.0.1:18765", headers=EDGE,
            transport=httpx.ASGITransport(app=self.app)
        ) as local:
            for host in (PARENT, "127.0.0.1:18765", "other.redig.test"):
                result = await local.get("/api/auth/me", headers={"Host":host})
                self.assertEqual(result.status_code, 421)
            self.assertEqual((await local.get("/", headers={"Host":HOSTS[0]})).status_code, 401)
            self.assertEqual((await local.get(PREFIX+"open", headers={"Host":HOSTS[0]})).status_code, 200)

    async def test_expiration_and_revoke(self):
        self.lease.tickets[self.token] = (time.monotonic()-1, "/")
        self.assertEqual((await self.redeem()).status_code, 401)
        self.assertEqual((await self.redeem(urlsplit(self.grant["external"]).fragment)).status_code, 200)
        self.ok = False
        self.assertEqual((await self.web.get("/")).status_code, 401)
        self.assertFalse(self.proxy.leases)

    async def test_pool_and_wrong_origin(self):
        for other in HOSTS[1:]:
            grant = await self.proxy.issue("B", other, self.project, self.site, "/")
            self.assertEqual(urlsplit(grant["url"]).hostname, other)
            self.assertEqual((await self.redeem(urlsplit(grant["url"]).fragment)).status_code, 401)
        with self.assertRaises(BridgeError):
            await self.proxy.issue("C", "new", self.project, self.site, "/")
        await self.redeem()
        for bad in ({"Origin":"https://"+PARENT}, {"Sec-Fetch-Site":"cross-site"},
                    {"Service-Worker":"script"}, {"Sec-Fetch-Dest":"serviceworker"}):
            self.assertEqual((await self.web.get("/", headers=bad)).status_code, 403)
        self.assertEqual((await self.web.post("/update")).status_code, 403)
        self.lease.deadline = 0
        self.assertEqual((await self.web.get("/")).status_code, 401)

    async def test_forwarding(self):
        await self.redeem()
        async def echo(scope, receive, send):
            headers = {k.decode(): v.decode() for k,v in scope["headers"]}
            response = JSONResponse({"headers":headers,"path":scope["path"],"query":scope["query_string"].decode()})
            response.headers["set-cookie"] = "dev=demo; Path=/"
            response.headers["access-control-allow-origin"] = "*"
            if scope["path"] == "/redirect":
                response.headers["location"] = "http://localhost:5173/item"
            if scope["path"] == "/foreign":
                response.headers["location"] = "http://127.0.0.1:7000/admin"
            await response(scope,receive,send)
        await self.lease.client.aclose()
        self.lease.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=echo))
        self.web.cookies.set("__Host-righty", "secret")
        response = await self.web.post("/echo?q=%2B", content="ok",
            headers={"Origin":self.origin,"Authorization":"Bearer secret","CF-Access-Jwt-Assertion":"secret"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("secret", response.text)
        self.assertNotIn("cookie", response.json()["headers"])
        self.assertEqual(response.json()["headers"]["host"], "127.0.0.1:5173")
        self.assertEqual(response.json()["query"], "q=%2B")
        self.assertNotIn("set-cookie", response.headers)
        self.assertNotIn("access-control-allow-origin", response.headers)
        self.assertIn("no-store", response.headers["cache-control"])
        self.assertEqual((await self.web.get("/redirect")).headers["location"], "/item")
        self.assertEqual((await self.web.get("/foreign")).status_code, 403)
        self.sites.return_value = []
        self.proxy.checks.clear()
        self.assertEqual((await self.web.get("/")).status_code,401)

    async def test_websocket_protocol_origin_and_release(self):
        async def dev(ws):
            self.assertEqual(ws.subprotocol, "vite-hmr")
            self.assertNotIn("cookie", ws.request.headers)
            await ws.send(await ws.recv())
            await ws.wait_closed()

        async with websockets.serve(dev, "127.0.0.1", 0, subprotocols=["vite-hmr"]) as server:
            port = server.sockets[0].getsockname()[1]
            self.lease.site = Site(2, "127.0.0.1", port, "node", self.project)
            self.sites.return_value = [self.lease.site]
            await self.redeem()
            headers = {**EDGE, "Host": HOSTS[0], "Cookie": COOKIE + "=" + self.lease.cookie}
            scope = {"type": "websocket", "scheme": "wss", "path": "/", "raw_path": b"/",
                     "query_string": b"token=test", "subprotocols": ["vite-hmr"]}
            incoming, outgoing = asyncio.Queue(), asyncio.Queue()

            async def run(origin):
                pairs = [(k.lower().encode(), v.encode()) for k, v in {**headers, "Origin": origin}.items()]
                await self.app(dict(scope, headers=pairs), incoming.get, outgoing.put)

            async with asyncio.timeout(6):
                await run("https://" + PARENT)
                self.assertEqual((await outgoing.get())["type"], "websocket.close")
                await incoming.put({"type": "websocket.connect"})
                task = asyncio.create_task(run(self.origin))
                try:
                    accepted = await outgoing.get()
                    self.assertEqual(accepted["subprotocol"], "vite-hmr")
                    await incoming.put({"type": "websocket.receive", "text": "update"})
                    self.assertEqual((await outgoing.get())["text"], "update")
                    await self.proxy.release("A", "thread", self.grant["session"])
                    self.assertEqual((await outgoing.get())["type"], "websocket.close")
                    await task
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
