import asyncio
import json
import os
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from righty_mobile.managed import Agent, TrustedProjects, lan
from righty_mobile.store import PairingError


class TrustTests(unittest.TestCase):
    def test_exact_trust_and_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.toml"
            allow = TrustedProjects(root, config)
            self.assertFalse(allow.has_any_rules())
            config.write_text(
                '[projects."/safe"]\ntrust_level="trusted"\n'
                '[projects."/other"]\ntrust_level="untrusted"'
            )
            self.assertTrue(allow.is_allowed("t", "/safe"))
            self.assertFalse(allow.is_allowed("t", "/safe/child"))
            self.assertFalse(allow.is_allowed("t", "/other"))
            allow.path.write_text(json.dumps({"thread_ids": ["pinned"]}))
            self.assertTrue(allow.is_allowed("pinned"))
            self.assertFalse(allow.is_allowed("t", "/safe"))
            allow.path.write_text("{}")
            self.assertFalse(allow.has_any_rules())
            allow.path.unlink()
            self.assertTrue(allow.is_allowed("t", "/safe"))
            config.write_text("malformed")
            self.assertFalse(allow.has_any_rules())

    def test_private_only(self):
        for ip in (
            "0.0.0.0",
            "203.0.113.1",
            "::",
            "127.0.0.1",
            "10.0.0.1/0",
            "100.64.0.1",
        ):
            self.assertIsNone(lan(ip))
        self.assertTrue(lan("192.168.1.12/255.255.255.0"))


class AgentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(self.root / "codex")))
        self.start = self.enterContext(patch("righty_mobile.managed.start_codex"))
        self.agent = Agent(self.root)
        self.addAsyncCleanup(self.agent.stop)

    async def ready(self):
        for _ in range(60):
            state = await self.agent.tick()
            if state["ready"]:
                return state
            await asyncio.sleep(0.05)
        self.fail("HTTPS service did not start")

    async def test_https_pair_reconnect_pause_revoke(self):
        a = self.agent
        a.command("pair")
        self.assertFalse((await a.tick())["ready"])
        a.command("network localhost")
        first = await self.ready()
        a.command("pair")
        with self.assertRaises(PairingError):
            a.auth.exchange_pairing_code(first["code"], "bad")
        state = await self.ready()
        ctx = ssl.create_default_context(cafile=str(a.root / "tls/cert.pem"))
        async with httpx.AsyncClient(
            base_url=state["url"], verify=ctx, trust_env=False
        ) as web:
            self.assertIn("Righty Mobile", (await web.get("/")).text)
            self.assertEqual(401, (await web.get("/api/auth/me")).status_code)
            body = {"code": state["code"], "deviceName": "Test"}
            self.assertEqual(
                200, (await web.post("/api/pair/exchange", json=body)).status_code
            )
            self.assertEqual(
                401, (await web.post("/api/pair/exchange", json=body)).status_code
            )
            info = await a.tick()
            self.assertEqual("paired", info["result"])
            self.assertFalse(info["code"])
            self.assertNotIn(state["code"], a.auth.path.read_text())
            a.command("pause")
            self.assertTrue((await a.tick())["paused"])
            self.assertIsNone(a.server)
            self.assertTrue((await Agent(self.root).tick())["paused"])
            a.command("resume")
            self.assertEqual(state["url"], (await self.ready())["url"])
            self.assertEqual(200, (await web.get("/api/auth/me")).status_code)
            a.command("revoke " + info["devices"][0]["id"])
            self.assertEqual(401, (await web.get("/api/auth/me")).status_code)
            self.assertFalse((await a.tick())["ready"])
            self.assertIsNone(a.server)
            self.start.assert_called_once()

    async def test_close_and_network_loss(self):
        a = self.agent
        a.command("network localhost")
        a.command("pair")
        state = await self.ready()
        a.command("network")
        self.assertFalse((await a.tick())["ready"])
        with self.assertRaises(PairingError):
            a.auth.exchange_pairing_code(state["code"], "bad")
        a.command("network localhost")
        new = await self.ready()
        a.command("close")
        self.assertFalse((await a.tick())["ready"])
        with self.assertRaises(PairingError):
            a.auth.exchange_pairing_code(new["code"], "bad")
