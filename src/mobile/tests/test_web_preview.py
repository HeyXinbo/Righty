"""Web preview authorization, process discovery and isolated browser checks."""
import asyncio
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import httpx

from righty_mobile.bridge import BridgeError, RightyMobileBridge
from righty_mobile.config import BridgeConfig
from righty_mobile.server import create_app
from righty_mobile.store import AllowlistStore, AuthStore
from righty_mobile.web_browser import Browser, chrome_path
from righty_mobile.web_preview import Site, discover, link_path, validate
from test_bridge_unit import FakeCodexRpc


class WebPreviewTests(unittest.TestCase):
    def test_actions_and_links(self):
        for action, payload in (("url", {}), ("frame", {"url": "file:///file"}),
                                ("tap", {"x": 0.5, "y": 2}), ("tap", {"x": float("nan"), "y": 0}),
                                ("text", {"text": "a"*2049}), ("resize", {"width": 8192, "height": 700})):
            with self.assertRaises(BridgeError):
                validate(action, payload)
        site = Site(42, "127.0.0.1", 5173, "node", Path("/tmp/project"))
        url = "http://localhost:5173/posts?a=b#test"
        item = {"type": "agentMessage", "text": f"[post]({url})"}
        thread = {"turns": [{"items": [item]}]}
        self.assertEqual(link_path(site, url, thread), "/posts?a=b#test")
        item["type"] = "userMessage"
        for invalid in (url, "http://localhost:8080/", "http://example.com:5173/",
                        "http://other@localhost:5173/", "http://localhost:5173//example.com",
                        "https://localhost:5173/", "file:///etc/hosts"):
            with self.assertRaises(BridgeError):
                link_path(site, invalid, thread)

    @unittest.skipUnless(sys.platform == "darwin", "Mac listener inventory")
    def test_discover(self):
        with tempfile.TemporaryDirectory() as root:
            project = Path(root).resolve()
            child = project / "frontend"
            child.mkdir()
            code = ("import socket,time;s=socket.socket();s.bind(('127.0.0.1',0));"
                    "s.listen();print(s.getsockname()[1],flush=True);time.sleep(8)")
            with subprocess.Popen([sys.executable, "-c", code], cwd=child, stdout=subprocess.PIPE) as p:
                try:
                    port = int(p.stdout.readline())
                    results = discover(project)
                    self.assertEqual([(s.pid, s.port) for s in results], [(p.pid, port)])
                    self.assertFalse(discover(project / "other"))
                finally:
                    p.terminate()
            self.assertFalse(discover(project))


class FakeBrowser:
    closed = False

    def __init__(self, origin):
        self.origin = origin

    async def start(self, path, w, h):
        self.path = path

    async def interact(self, action, body):
        pass

    async def frame(self, known):
        return {"path": self.path, "tag": "a"}

    async def close(self):
        self.closed = True


class WebPreviewApi(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.project = root / "project"
        self.project.mkdir()
        cfg = BridgeConfig(state_dir=root / "state", codex_home=root / "codex")
        self.auth = AuthStore(root / "auth.json")
        self.allow = AllowlistStore(root / "allow.json")
        self.allow.add_cwd(str(self.project))
        self.device, self.token = self.auth.exchange_pairing_code(self.auth.create_pairing_code().code, "phone")
        self.rpc = FakeCodexRpc()
        self.rpc.threads["t-hist"]["cwd"] = str(self.project)
        bridge = RightyMobileBridge(cfg, self.auth, self.allow, rpc=self.rpc)
        app = create_app(cfg, auth_store=self.auth, allowlist=self.allow, bridge=bridge, manage_lifecycle=False)
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://test")
        self.addAsyncCleanup(self.client.aclose)
        self.path = "/api/threads/t-hist/web-preview"
        self.site = Site(os.getpid(), "127.0.0.1", 5173, "node", self.project)
        self.services = self.enterContext(patch("righty_mobile.web_preview.discover", return_value=[self.site]))
        self.enterContext(patch("righty_mobile.web_preview.Browser", FakeBrowser))

    async def request(self, action, **params):
        return await self.client.post(self.path, json={"action": action, **params})

    async def test_access_and_lifecycle(self):
        self.assertEqual((await self.request("list")).status_code, 401)
        self.client.cookies.set("righty_mobile_session", self.token)
        self.assertEqual((await self.request("list")).status_code, 403)
        self.client.headers["x-csrf-token"] = self.device.csrf_token
        sites = await self.request("list")
        self.assertEqual(sites.json()["sites"][0]["ref"], self.site.ref)
        self.assertNotIn(str(self.project), sites.text)
        size = dict(width=390, height=780)
        self.assertEqual((await self.request("open", ref="bogus", **size)).status_code, 409)
        self.assertEqual((await self.request("open", ref=self.site.ref, port=22, **size)).status_code, 400)
        response = await self.request("open", ref=self.site.ref, **size)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["cache-control"])
        session = response.json()["session"]
        _, other = self.auth.exchange_pairing_code(self.auth.create_pairing_code().code, "tablet")
        self.client.headers["Authorization"] = "Bearer " + other
        self.assertEqual((await self.request("frame", session=session)).status_code, 409)
        self.client.headers.pop("Authorization")
        self.assertEqual((await self.request("frame", session=session)).status_code, 200)
        self.assertEqual((await self.request("close", session=session)).status_code, 200)
        self.assertEqual((await self.request("frame", session=session)).status_code, 409)
        self.assertFalse(any(m == "thread/resume" for m, _ in self.rpc.calls))

    async def test_expiry_and_revoke(self):
        self.client.headers["Authorization"] = "Bearer " + self.token
        size = dict(width=390, height=780, ref=self.site.ref)
        session = (await self.request("open", **size)).json()["session"]
        self.services.return_value = []
        self.assertEqual((await self.request("tap", x=.3, y=.4, session=session)).status_code, 409)
        self.services.return_value = [self.site]
        session = (await self.request("open", **size)).json()["session"]
        self.allow.add_thread("t-hist")
        self.allow.remove_cwd(str(self.project))
        self.assertEqual((await self.request("frame", session=session)).status_code, 409)
        self.assertEqual((await self.request("list")).status_code, 403)
        self.auth.revoke_device(self.device.id)
        self.assertEqual((await self.request("list")).status_code, 401)


@unittest.skipUnless(sys.platform == "darwin" and chrome_path(), "Mac browser")
class BrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_isolation_and_input(self):
        events = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                events.append((self.server.server_port, self.path))
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(f"""<meta name=viewport content="width=device-width">
                    <button style="width:150px;height:90px" onclick="fetch('/clicked')">Test</button>
                    <img src="http://127.0.0.1:{other}/blocked">
                    <script>new WebSocket('ws://127.0.0.1:{other}/socket')</script>""".encode())

        def serve():
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            return server.server_port

        port, other = serve(), serve()
        browser = Browser(f"http://127.0.0.1:{port}")
        self.addAsyncCleanup(browser.close)
        async with asyncio.timeout(15):
            await browser.start("/", 390, 780)
            frame = await browser.frame(None)
            self.assertTrue(frame["image"].startswith("/9j/"))
            await browser.interact("tap", {"x": .12, "y": .05})
            await asyncio.sleep(.3)
            self.assertIn((port, "/clicked"), events)
            self.assertFalse(any(p == other for p, _ in events))
            await browser.interact("resize", {"width": 1280, "height": 860})
            self.assertEqual((await browser.frame(None))["width"], 1280)
