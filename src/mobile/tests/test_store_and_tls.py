"""Unit tests for AuthStore, AllowlistStore, config validation, and TLS generation."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from righty_mobile.cli import main
from righty_mobile.config import BridgeConfig
from righty_mobile.store import (
    AllowlistStore,
    AuthStore,
    PairingError,
    RateLimitError,
)
from righty_mobile.tls import detect_local_ips, ensure_tls_cert


class TestStoreAndTls(unittest.TestCase):
    def test_device_lifetime_and_global_pairing_budget(self):
        with tempfile.TemporaryDirectory() as td:
            auth = AuthStore(Path(td) / "auth.json")
            device, token = auth.exchange_pairing_code(auth.create_pairing_code().code, "test")
            with patch("righty_mobile.store.time.time", return_value=device.created_at + 30 * 86400):
                self.assertIsNone(auth.authenticate(token))
                self.assertFalse(auth.is_device_active(device.id))
                self.assertFalse(auth.list_devices()[0].public_dict()["active"])
            with patch("righty_mobile.store.MAX_GLOBAL_FAILURES", 2):
                for key in ("one", "two"):
                    with self.assertRaises(PairingError):
                        auth.exchange_pairing_code("invalid", "test", key)
                with self.assertRaises(RateLimitError):
                    auth.exchange_pairing_code("invalid", "test", "three")

    def test_pairing_single_use_and_normalization(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            auth_path = Path(td) / "auth.json"
            store = AuthStore(auth_path)
            info = store.create_pairing_code(label="测试手机", ttl_seconds=60)
            # Raw code must not be stored on disk.
            disk_text = auth_path.read_text(encoding="utf-8")
            self.assertNotIn(info.code, disk_text)
            self.assertNotIn(info.code.replace("-", ""), disk_text)
            self.assertEqual(stat.S_IMODE(auth_path.stat().st_mode), 0o600)

            # Lowercase without dashes works.
            noisy = info.code.lower().replace("-", " ")
            device, token = store.exchange_pairing_code(noisy, "iPhone", client_key="c1")
            self.assertEqual(device.name, "iPhone")
            self.assertNotIn(token, auth_path.read_text(encoding="utf-8"))
            self.assertIsNotNone(store.authenticate(token))

            # Reuse of same code is rejected.
            with self.assertRaises(PairingError):
                store.exchange_pairing_code(info.code, "Second", client_key="c2")

    def test_pairing_expiry_and_rate_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = AuthStore(Path(td) / "auth.json")
            info = store.create_pairing_code(label="short", ttl_seconds=1)
            # Force expiry in persisted file.
            import json

            raw = json.loads(store.path.read_text(encoding="utf-8"))
            raw["codes"][0]["expires_at"] = 1.0
            store.path.write_text(json.dumps(raw), encoding="utf-8")

            with self.assertRaises(PairingError):
                store.exchange_pairing_code(info.code, "Late", client_key="expired")

            for _ in range(5):
                with self.assertRaises(PairingError):
                    store.exchange_pairing_code("BAD-CODE-1234", "Attacker", client_key="brute")
            with self.assertRaises(RateLimitError):
                store.exchange_pairing_code("BAD-CODE-1234", "Attacker", client_key="brute")

    def test_revoke_and_dynamic_reload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            auth_path = Path(td) / "auth.json"
            server_store = AuthStore(auth_path)
            cli_store = AuthStore(auth_path)

            info = cli_store.create_pairing_code(label="phone", ttl_seconds=120)
            dev, token = server_store.exchange_pairing_code(info.code, "Phone A")
            self.assertTrue(server_store.is_device_active(dev.id))
            self.assertIsNotNone(server_store.authenticate(token))

            # Revoke via separate instance (simulating CLI revoke).
            self.assertTrue(cli_store.revoke_device(dev.id))
            self.assertFalse(server_store.is_device_active(dev.id))
            self.assertIsNone(server_store.authenticate(token))

            info2 = cli_store.create_pairing_code(label="phone2", ttl_seconds=120)
            dev2, token2 = server_store.exchange_pairing_code(info2.code, "Phone B")
            self.assertEqual(cli_store.revoke_all(), 1)
            self.assertFalse(server_store.is_device_active(dev2.id))
            self.assertIsNone(server_store.authenticate(token2))

    def test_cli_revocation_survives_concurrent_pairing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "auth.json"
            store = AuthStore(path)
            record, token = store.exchange_pairing_code(store.create_pairing_code().code, "手机")
            # Pause the other process immediately before replacement. Revocation
            # must observe its update and must not be undone by a stale write.
            code = """
import sys, time
from pathlib import Path
from righty_mobile.store import AuthStore
store = AuthStore(Path(sys.argv[1]))
save = store._save_locked
def slow_save():
    print("ready", flush=True)
    time.sleep(.25)
    save()
store._save_locked = slow_save
store.create_pairing_code()
"""
            with subprocess.Popen(
                [sys.executable, "-c", code, str(path)], stdout=subprocess.PIPE, text=True
            ) as proc:
                self.assertEqual(proc.stdout.readline().strip(), "ready")
                self.assertTrue(store.revoke_device(record.id))
                self.assertEqual(proc.wait(timeout=5), 0)
            self.assertIsNone(AuthStore(path).authenticate(token))

    def test_allowlist_default_deny_and_exact_matching(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            proj = root / "project"
            sibling = root / "project-other"
            nested = proj / "sub"
            proj.mkdir()
            sibling.mkdir()
            nested.mkdir()

            allow = AllowlistStore(root / "allowlist.json")
            self.assertFalse(allow.has_any_rules())
            self.assertFalse(allow.is_allowed("t1", str(proj)))

            allow.add_cwd(str(proj))
            self.assertTrue(allow.is_allowed("t1", str(proj)))
            self.assertFalse(allow.is_allowed("t1", str(sibling)))
            self.assertFalse(allow.is_allowed("t1", str(nested)))

            allow.add_thread("t-exact")
            self.assertTrue(allow.is_allowed("t-exact", str(sibling)))
            self.assertFalse(allow.is_allowed("t-other", str(sibling)))

            self.assertTrue(allow.remove_cwd(str(proj)))
            self.assertFalse(allow.is_allowed("t1", str(proj)))
            self.assertTrue(allow.remove_thread("t-exact"))
            self.assertFalse(allow.has_any_rules())

    def test_config_refuses_non_loopback_plain_http(self) -> None:
        cfg = BridgeConfig(host="0.0.0.0", insecure_http_loopback=True)
        with self.assertRaises(ValueError):
            cfg.validate()

        cfg_ok = BridgeConfig(host="127.0.0.1", insecure_http_loopback=True)
        cfg_ok.validate()

    def test_lan_uses_only_a_private_address_and_tls(self):
        with (
            tempfile.TemporaryDirectory() as td,
            patch("righty_mobile.cli.detect_local_ips") as addresses,
            patch("righty_mobile.cli.uvicorn.run") as serve,
            patch("righty_mobile.cli._configure_logging"),
            patch("builtins.print"),
        ):
            args = ["serve", "--lan", "--state-dir", td]
            addresses.return_value = ["127.0.0.1", "203.0.113.14"]
            self.assertEqual(main(args), 2)
            serve.assert_not_called()
            addresses.return_value = ["127.0.0.1", "192.168.1.22"]
            self.assertEqual(main([*args, "--insecure-http-loopback-only"]), 2)
            serve.assert_not_called()
            self.assertEqual(main(args), 0)
            self.assertEqual(serve.call_args.kwargs["host"], "192.168.1.22")
            self.assertTrue(Path(serve.call_args.kwargs["ssl_certfile"]).is_file())

    def test_mac_pairing_does_not_wait_for_hostname_dns(self) -> None:
        with (
            patch.object(sys, "platform", "darwin"),
            patch("socket.getaddrinfo") as resolve,
            patch("subprocess.check_output") as interfaces,
        ):
            interfaces.return_value = "\tinet 192.168.5.4 netmask 0xffffff00\n\tinet6 ::1 prefixlen 128\n"
            self.assertIn("192.168.5.4", detect_local_ips())
            interfaces.side_effect = subprocess.TimeoutExpired("ifconfig", 2)
            self.assertIn("127.0.0.1", detect_local_ips())
            resolve.assert_not_called()

    def test_tls_cert_generation_and_sans(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cert, key, fp = ensure_tls_cert(
                Path(td), extra_sans=("100.64.0.10", "mac.example.ts.net")
            )
            self.assertTrue(cert.is_file())
            self.assertTrue(key.is_file())
            self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)
            self.assertIn(":", fp)

            out = subprocess.check_output(
                ["openssl", "x509", "-in", str(cert), "-noout", "-text"],
                text=True,
            )
            self.assertIn("DNS:localhost", out)
            self.assertIn("IP Address:127.0.0.1", out)
            self.assertIn("IP Address:100.64.0.10", out)
            self.assertIn("DNS:mac.example.ts.net", out)

            # Reuse existing cert when regenerate=False
            mtime_before = os.stat(cert).st_mtime_ns
            cert2, _key2, fp2 = ensure_tls_cert(Path(td), regenerate=False)
            self.assertEqual(cert, cert2)
            self.assertEqual(fp, fp2)
            self.assertEqual(mtime_before, os.stat(cert2).st_mtime_ns)


if __name__ == "__main__":
    unittest.main()
