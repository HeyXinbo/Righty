"""Mac menu bar helper. Administration is confined to the parent process's pipes."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import os
import socket
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import uvicorn
from starlette.responses import Response

from .config import BridgeConfig, default_codex_home
from .document_access import DocumentAccess
from .server import create_app
from .store import AllowlistStore, AuthStore, _stat_sig, ensure_private_dir
from .tls import ensure_tls_cert
from .tunnel import PrivateOrigin, TunnelApp, configured_host, configured_previews


class TrustedProjects(AllowlistStore):
    """An explicit mobile allowlist, even an empty one, overrides Codex trust."""

    def __init__(self, root: Path, config: Path):
        self.config = config
        self.trust_sig = None
        super().__init__(root / "allowlist.json")

    def _reload_locked(self, force: bool = False):
        super()._reload_locked(force)
        if self._sig is not None:
            self.trust_sig = None
            self._extra_cwds.clear()
            return
        try:
            sig = _stat_sig(self.config)
            if sig == self.trust_sig and not force:
                return
            self._extra_cwds.clear()
            self.trust_sig = sig
            if sig:
                projects = tomllib.loads(self.config.read_text("utf-8")).get(
                    "projects", {}
                )
                if isinstance(projects, dict):
                    self._extra_cwds = {
                        str(Path(path).resolve())
                        for path, entry in projects.items()
                        if isinstance(entry, dict)
                        and entry.get("trust_level") == "trusted"
                        and Path(path).is_absolute()
                    }
        except (OSError, ValueError, RuntimeError):
            self._extra_cwds.clear()
            self.trust_sig = None


PRIVATE = tuple(
    ipaddress.ip_network(net)
    for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


def lan(value: str):
    try:
        interface = ipaddress.IPv4Interface(value)
        if any(interface.network.subnet_of(net) for net in PRIVATE):
            return interface
    except ValueError:
        pass
    return None


def certificate(root: Path, host: str):
    last = root / "address"
    cert = root / "tls" / "cert.pem"
    renew = not last.exists() or last.read_text() != host or not cert.exists()
    if not renew:
        renew = time.time() - cert.stat().st_mtime > 350 * 86400
    result = ensure_tls_cert(root, (host,), regenerate=renew)
    last.write_text(host)
    return result


def start_codex():
    try:
        subprocess.run(
            ["codex", "app-server", "daemon", "start"],
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=12,
            cwd=Path.home(),
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def bind(host):
    for port in range(8765, 8775):
        sock = socket.socket()
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
            sock.listen(64)
            sock.setblocking(False)
            return sock
        except OSError:
            sock.close()
    raise OSError("No available LAN port")


class Agent:
    def __init__(self, root: Path, remote: str | None = None, preview_hosts=(), *, preview_port=None,
                 preview_all_directories=False):
        self.root = root / "managed"
        ensure_private_dir(self.root)
        self.remote = remote
        self.preview_hosts = preview_hosts
        self.preview_port = preview_port
        self.preview_all_directories = preview_all_directories
        self.documents = DocumentAccess()
        self.origin = PrivateOrigin(self.root) if remote else None
        # A LAN credential or one issued on another hostname cannot grant public access.
        auth_file = (
            f"remote-{hashlib.sha256(remote.encode()).hexdigest()}.json"
            if remote
            else "auth.json"
        )
        self.auth = AuthStore(self.root / auth_file)
        self.auth.clear_pairing_codes()
        self.allow = TrustedProjects(root, default_codex_home() / "config.toml")
        self.paused = self.root / "paused"
        self.interface = self.bound = None
        self.server = self.task = self.bridge = None
        self.code = None
        self.pairing = False
        self.result = self.url = self.fingerprint = ""
        self.retry_at = 0
        self.starter = None
        self.renew_at = 0
        self.failed = False

    def command(self, line):
        op, _, value = line.partition(" ")
        if op == "network":
            # Allow isolated local diagnostics through the same private pipe.
            self.interface = (
                ipaddress.IPv4Interface("127.0.0.1/32")
                if value == "localhost"
                else lan(value)
            )
        elif op in ("allow-document", "deny-document"):
            self.documents.decide(value, op == "allow-document")
        elif op == "revoke":
            if self.auth.revoke_device(value) and self.bridge:
                self.bridge.revoke_device_streams(value)
        elif op in ("pair", "close", "pause", "resume"):
            self.auth.clear_pairing_codes()
            self.code = None
            self.result = ""
            self.pairing = op == "pair"
            if op == "pause":
                self.paused.touch(mode=0o600)
            elif op == "resume":
                self.paused.unlink(missing_ok=True)

    async def start(self, interface):
        tls = {}
        listeners = []
        if self.origin:
            sock = self.origin.bind()
            config = BridgeConfig(state_dir=self.root, preview_all_directories=self.preview_all_directories)
            app = create_app(
                config,
                auth_store=self.auth,
                allowlist=self.allow,
                cookie_name="__Host-righty", documents=self.documents,
                preview_hosts=self.preview_hosts, preview_parent=self.remote,
            )
            proxy = app.state.preview_proxy
            handler = proxy.wrap(TunnelApp(app, self.remote))
            # Some tunnel connectors cannot upgrade WebSockets on a Unix
            # upstream over HTTP/2. An optional TCP origin serves only previews.
            if self.preview_hosts and self.preview_port is not None:
                local = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    local.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    local.bind(("127.0.0.1", self.preview_port))
                    local.listen(64)
                    local.setblocking(False)
                    proxy.preview_port = local.getsockname()[1]
                    listeners.append(local)
                except OSError:
                    local.close()
                    # A port conflict must not take the paired site offline.
                    print("Righty preview port unavailable", file=sys.stderr)
            self.url = f"https://{self.remote}/"
            self.renew_at = float("inf")
        else:
            host = str(interface.ip)
            cert, key, fingerprint = await asyncio.to_thread(
                certificate, self.root, host
            )
            sock = bind(host)
            port = sock.getsockname()[1]
            config = BridgeConfig(host=host, port=port, state_dir=self.root,
                                  preview_all_directories=self.preview_all_directories)
            app = create_app(config, auth_store=self.auth, allowlist=self.allow, documents=self.documents)
            tls = {"ssl_certfile": str(cert), "ssl_keyfile": str(key)}
            self.url = f"https://{host}:{port}/"
            self.fingerprint = fingerprint
            self.renew_at = cert.stat().st_mtime + 351 * 86400

            async def handler(scope, receive, send):
                if scope["type"] == "http":
                    peer = scope.get("client")
                    if (
                        not peer
                        or ipaddress.ip_address(peer[0]) not in interface.network
                    ):
                        return await Response(status_code=403)(scope, receive, send)
                await app(scope, receive, send)

        server = uvicorn.Server(
            uvicorn.Config(
                handler,
                **tls,
                limit_concurrency=128,
                loop="asyncio",
                http="h11",
                ws="websockets-sansio" if self.preview_hosts else "none",
                ws_max_size=4 * 1024 * 1024,
                interface="asgi3",
                proxy_headers=False,
                access_log=False,
                log_level="warning",
                timeout_graceful_shutdown=2,
            )
        )
        self.server = server
        self.bridge = app.state.bridge
        self.task = asyncio.create_task(server.serve(sockets=[sock, *listeners]))
        self.bound = interface

    async def stop(self):
        self.documents = DocumentAccess()
        self.auth.clear_pairing_codes()
        self.code = None
        if self.server:
            self.server.should_exit = True
            # A pause is immediate, even for SSE or a TLS peer that does
            # not acknowledge close_notify. Leave Codex itself running.
            for listener in getattr(self.server, "servers", ()):
                listener.close()
            for peer in tuple(self.server.server_state.connections):
                peer.transport.abort()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.origin:
            self.origin.close()
        self.bridge = self.task = self.server = self.bound = None
        self.url = self.fingerprint = ""

    async def tick(self):
        paused = self.paused.exists()
        if self.code and (
            self.auth.pairing_used(self.code.id) or time.time() >= self.code.expires_at
        ):
            self.result = (
                "paired" if self.auth.pairing_used(self.code.id) else "expired"
            )
            self.pairing = False
            self.code = None
        if self.remote:
            for device in self.auth.list_devices():
                if (
                    not device.revoked_at
                    and time.time() - device.created_at >= 30 * 86400
                ):
                    self.command("revoke " + device.id)
        devices = [
            {"id": d.id, "name": d.name}
            for d in self.auth.list_devices()
            if not d.revoked_at
        ]
        # Keep the public pairing page available, even when no code is active.
        wanted = (
            None
            if paused
            else (self.remote or (self.interface if self.pairing or devices else None))
        )
        if self.server and (
            self.bound != wanted or self.task.done() or time.time() >= self.renew_at
        ):
            await self.stop()
        self.failed = False
        if wanted and not self.server:
            try:
                await self.start(wanted)
            except (OSError, subprocess.SubprocessError):
                self.failed = True
                await self.stop()
        ready = bool(self.server and self.server.started)
        connected = ready and self.bridge.rpc.connected
        if ready and self.pairing and not self.code:
            self.code = self.auth.create_pairing_code()
        if (
            ready
            and (self.pairing or devices)
            and not connected
            and time.monotonic() >= self.retry_at
        ):
            if not self.bridge.config.codex_socket.is_socket() and (
                not self.starter or self.starter.done()
            ):
                self.starter = asyncio.create_task(asyncio.to_thread(start_codex))
            self.retry_at = time.monotonic() + 60
        return {
            "paused": paused,
            "network": bool(self.remote or self.interface),
            "remote": bool(self.remote),
            "ready": ready,
            "connected": connected,
            "url": self.url if ready else "",
            "fingerprint": self.fingerprint,
            "result": self.result,
            "code": self.code.code if self.code else "",
            "devices": devices,
            "allDirectories": self.preview_all_directories,
            "documents": self.documents.pending({d["id"]: d["name"] for d in devices}),
            "custom": self.allow.path.exists(),
            "failed": self.failed,
        }


async def run():
    path = Path.home() / ".config/righty/mobile.json"
    remote = configured_host(path)
    options = json.loads(path.read_text()) if path.exists() else {}
    port = options.get("previewPort")
    if type(port) is not int or not 1024 <= port <= 65535:
        port = None
    agent = Agent(Path.home() / ".local/state/righty-mobile", remote=remote,
                  preview_hosts=configured_previews(path, remote), preview_port=port,
                  preview_all_directories=options.get("filePreviewScope") == "allDirectories")
    reader = asyncio.StreamReader()
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    previous = None
    try:
        while True:
            try:
                line = await asyncio.wait_for(reader.readline(), timeout=1)
                if not line:
                    break
                agent.command(line.decode().strip())
            except TimeoutError:
                pass
            state = await agent.tick()
            if state != previous:
                print(json.dumps(state, ensure_ascii=False), flush=True)
                previous = state
    finally:
        transport.close()
        await agent.stop()


def main():
    os.umask(0o077)
    asyncio.run(run())
