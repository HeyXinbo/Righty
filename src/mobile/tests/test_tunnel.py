import asyncio
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from righty_mobile.managed import Agent
from righty_mobile.tunnel import PrivateOrigin, configured_host


class OriginTests(unittest.TestCase):
    def test_only_dns_names(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "mobile.json"
            self.assertIsNone(configured_host(path))
            path.write_text('{"filePreviewScope":"allDirectories"}')
            self.assertIsNone(configured_host(path))
            for value in (
                "127.0.0.1",
                "mobile.example.org/#other",
                "https://example.org",
                "bad@x.com",
            ):
                path.write_text('{"hostname":"' + value + '"}')
                with self.assertRaises(ValueError):
                    configured_host(path)
            path.write_text('{"hostname":"Mobile.Example.org"}')
            self.assertEqual("mobile.example.org", configured_host(path))

    def test_safe_recovery(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as temp:
            root = Path(temp)
            origin = PrivateOrigin(root)
            origin.path.write_text("keep")
            with self.assertRaises(FileExistsError):
                origin.bind()
            self.assertEqual("keep", origin.path.read_text())
            origin.path.unlink()
            with socket.socket(socket.AF_UNIX) as stale:
                stale.bind(str(origin.path))
            with origin.bind():
                self.assertEqual(0o600, origin.path.stat().st_mode & 0o777)
                with self.assertRaises(OSError):
                    PrivateOrigin(root).bind()
            origin.close()
            self.assertFalse(origin.path.exists())


class EdgeTransport(httpx.AsyncHTTPTransport):
    """Simulate HTTPS termination before forwarding over the private socket."""

    async def handle_async_request(self, request):
        forwarded = httpx.Request(
            request.method,
            request.url.copy_with(scheme="http"),
            headers=request.headers,
            stream=request.stream,
            extensions=request.extensions,
        )
        return await super().handle_async_request(forwarded)


class RemoteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(root / "codex")))
        self.enterContext(patch("righty_mobile.managed.start_codex"))
        self.agent = Agent(root, "mobile.example.org")
        self.addAsyncCleanup(self.agent.stop)
        self.agent.command("pair")
        self.state = await self.ready()
        self.web = await self.enterAsyncContext(
            httpx.AsyncClient(
                base_url=self.state["url"],
                transport=EdgeTransport(uds=str(self.agent.origin.path)),
                headers={
                    "X-Forwarded-Proto": "https",
                    "CF-Connecting-IP": "203.0.113.1",
                    "Origin": "https://mobile.example.org",
                },
            )
        )

    async def ready(self):
        for _ in range(50):
            state = await self.agent.tick()
            if state["ready"]:
                return state
            await asyncio.sleep(0.03)
        self.fail("origin did not start")

    async def test_host_https_origin_and_pairing(self):
        self.assertTrue(self.state["remote"])
        self.assertEqual("https://mobile.example.org/", self.state["url"])
        web = self.web
        self.assertEqual(
            421, (await web.get("/", headers={"host": "other.example.org"})).status_code
        )
        self.assertEqual(
            308, (await web.get("/", headers={"X-Forwarded-Proto": "http"})).status_code
        )
        self.assertEqual(
            403,
            (
                await web.get("/api/threads", headers={"X-Forwarded-Proto": "http"})
            ).status_code,
        )
        self.assertEqual({"ok": True}, (await web.get("/api/health")).json())
        self.assertEqual(401, (await web.get("/api/threads")).status_code)
        body = {"code": self.state["code"]}
        url = "/api/pair/exchange"
        self.assertEqual(
            403,
            (
                await web.post(
                    url, json=body, headers={"origin": "https://other.example.org"}
                )
            ).status_code,
        )
        response = await web.post(url, json=body)
        self.assertEqual(200, response.status_code)
        self.assertIn("__Host-righty=", response.headers["set-cookie"])
        self.assertIn("no-store", response.headers["cache-control"])
        self.assertEqual(401, (await web.post(url, json=body)).status_code)
        self.assertEqual(403, (await web.post("/api/auth/logout")).status_code)
        self.agent.command("network 192.168.0.8/24")
        self.assertEqual("paired", (await self.agent.tick())["result"])
        self.assertEqual(200, (await web.get("/api/auth/me")).status_code)
        self.agent.command("revoke " + response.json()["device"]["id"])
        self.assertEqual(401, (await web.get("/api/auth/me")).status_code)
        self.agent.command("pause")
        self.assertFalse((await self.agent.tick())["ready"])
        self.assertFalse(self.agent.origin.path.exists())
        self.agent.command("resume")
        self.assertEqual(self.state["url"], (await self.ready())["url"])

    async def test_rate_limit_per_edge_client(self):
        for _ in range(5):
            r = await self.web.post("/api/pair/exchange", json={"code": "bad"})
            self.assertEqual(401, r.status_code)
        r = await self.web.post(
            "/api/pair/exchange",
            json={"code": "bad"},
            headers={"X-Forwarded-For": "192.0.2.2"},
        )
        self.assertEqual(429, r.status_code)
        r = await self.web.post(
            "/api/pair/exchange",
            json={"code": self.state["code"]},
            headers={"CF-Connecting-IP": "203.0.113.2"},
        )
        self.assertEqual(200, r.status_code)
