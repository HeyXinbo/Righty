"""A disposable Chrome window. Only pixels and a small input vocabulary leave the Mac."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import socket
import tempfile
from pathlib import Path
from urllib.parse import urlsplit


def chrome_path():
    for root in (Path("/Applications"), Path.home() / "Applications"):
        for name in ("Google Chrome", "Chromium", "Microsoft Edge"):
            exe = root / f"{name}.app/Contents/MacOS/{name}"
            if exe.is_file():
                return str(exe)
    return shutil.which("chromium") or shutil.which("google-chrome")


class Browser:
    def __init__(self, origin):
        self.origin = origin
        self.process = self.profile = self.sink = self.reader = None
        self.pending = {}
        self.serial = 0
        self.session = None
        self.loaded = asyncio.Event()

    async def start(self, path, width, height):
        exe = chrome_path()
        if not exe:
            raise FileNotFoundError
        self.profile = tempfile.TemporaryDirectory(prefix="righty-web-")
        # Deny all other network destinations, including implicit loopback bypasses.
        # Reserve a non-listening port so the proxy can never forward a request.
        self.sink = socket.socket()
        self.sink.bind(("127.0.0.1", 0))
        port = self.sink.getsockname()[1]
        ws = self.origin.replace("http:", "ws:", 1)
        # Chrome uses fd 3/4 for a private protocol pipe. No debugging TCP server.
        self.process = await asyncio.create_subprocess_exec(
            "/bin/sh", "-c", 'exec 3<&0 4>&1; exec "$@" </dev/null >/dev/null', "righty", exe,
            "--headless=new", "--remote-debugging-pipe", "--no-startup-window",
            "--no-first-run", "--no-default-browser-check", "--disable-extensions",
            "--disable-background-networking", "--disable-sync", "--mute-audio",
            "--disable-notifications", "--disable-component-update", "--disable-quic",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--disable-features=Translate,MediaRouter,OptimizationHints",
            f"--user-data-dir={self.profile.name}", f"--proxy-server=http://127.0.0.1:{port}",
            f"--proxy-bypass-list=<-loopback>;{self.origin};{ws}",
            env={key: os.environ[key] for key in ("HOME", "TMPDIR", "PATH", "LANG") if key in os.environ},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=10 * 1024 * 1024)
        self.reader = asyncio.create_task(self._receive())
        await self.call("Browser.setDownloadBehavior", behavior="deny")
        target = await self.call("Target.createTarget", url="about:blank")
        result = await self.call("Target.attachToTarget", targetId=target["targetId"], flatten=True)
        self.session = result["sessionId"]
        await self.call("Page.enable")
        await self.call("Page.setInterceptFileChooserDialog", enabled=True)
        await self.call("Network.setBypassServiceWorker", bypass=True)
        await self.call("Fetch.enable", patterns=[{"urlPattern": "*"}])
        await self.resize(width, height)
        self.loaded.clear()
        result = await self.call("Page.navigate", url=self.origin + path)
        if result.get("errorText"):
            raise RuntimeError("navigation failed")
        try:
            await asyncio.wait_for(self.loaded.wait(), 2)
        except TimeoutError:
            pass
        await asyncio.sleep(.12)

    def _send(self, method, **params):
        self.serial += 1
        msg = {"method": method, "id": self.serial, "params": params}
        if self.session:
            msg["sessionId"] = self.session
        self.process.stdin.write(json.dumps(msg).encode() + b"\0")
        return self.serial

    async def call(self, method, **params):
        if self.reader.done():
            raise RuntimeError("browser closed")
        key = self._send(method, **params)
        fut = self.pending[key] = asyncio.get_running_loop().create_future()
        try:
            return await fut
        finally:
            self.pending.pop(key, None)

    async def _receive(self):
        try:
            while True:
                raw = await self.process.stdout.readuntil(b"\0")
                msg = json.loads(raw[:-1])
                fut = self.pending.get(msg.get("id"))
                if fut and not fut.done():
                    if "error" in msg:
                        fut.set_exception(RuntimeError("browser command failed"))
                    else:
                        fut.set_result(msg["result"])
                event = msg.get("method")
                if event == "Fetch.requestPaused":
                    p = msg["params"]
                    url = p["request"]["url"]
                    if url.startswith(self.origin + "/"):
                        self._send("Fetch.continueRequest", requestId=p["requestId"])
                    else:
                        self._send("Fetch.failRequest", requestId=p["requestId"], errorReason="BlockedByClient")
                elif event == "Page.javascriptDialogOpening":
                    self._send("Page.handleJavaScriptDialog", accept=False)
                elif event == "Page.loadEventFired":
                    self.loaded.set()
        except (OSError, EOFError, ValueError, asyncio.LimitOverrunError):
            pass
        finally:
            for future in list(self.pending.values()):
                if not future.done():
                    future.set_exception(RuntimeError("browser closed"))

    async def resize(self, width, height):
        self.width, self.height = width, height
        await self.call("Emulation.setDeviceMetricsOverride", width=width, height=height,
                        mobile=width < 768, deviceScaleFactor=2 if width < 768 else 1)

    async def interact(self, action, body):
        if action == "resize":
            await self.resize(body["width"], body["height"])
        elif action == "reload":
            await self.call("Page.reload", ignoreCache=True)
        elif action == "back":
            history = await self.call("Page.getNavigationHistory")
            if history["currentIndex"] > 1:
                entry = history["entries"][history["currentIndex"] - 1]
                await self.call("Page.navigateToHistoryEntry", entryId=entry["id"])
        elif action in ("tap", "scroll"):
            x, y = body["x"] * self.width, body["y"] * self.height
            if action == "tap":
                for kind in ("mousePressed", "mouseReleased"):
                    await self.call("Input.dispatchMouseEvent", type=kind, x=x, y=y, button="left", clickCount=1)
            else:
                await self.call("Input.dispatchMouseEvent", type="mouseWheel", x=x, y=y,
                                deltaY=body["dy"] * self.height, deltaX=body["dx"] * self.width)
        elif action == "text":
            if body["text"]:
                await self.call("Input.insertText", text=body["text"])
            if body.get("enter") is True:
                for kind in ("keyDown", "keyUp"):
                    await self.call("Input.dispatchKeyEvent", type=kind, key="Enter", code="Enter",
                                    windowsVirtualKeyCode=13, text="\r" if kind == "keyDown" else "")
        elif action == "erase":
            for kind in ("keyDown", "keyUp"):
                await self.call("Input.dispatchKeyEvent", type=kind, key="Backspace", windowsVirtualKeyCode=8)
        if action != "frame":
            await asyncio.sleep(.2 if action in ("reload", "back") else .07)

    async def frame(self, known):
        tree = await self.call("Page.getFrameTree")
        url = tree["frameTree"]["frame"]["url"]
        if not url.startswith(self.origin + "/"):
            raise RuntimeError("outside project")
        shot = await self.call("Page.captureScreenshot", format="jpeg", quality=83, optimizeForSpeed=True)
        image = shot["data"]
        tag = hashlib.sha256(image.encode()).hexdigest()[:20]
        return {"tag": tag, "image": None if known == tag else image,
                "path": urlsplit(url).path[:160], "width": self.width, "height": self.height}

    async def close(self):
        if self.process:
            self.process.stdin.close()
            try:
                await asyncio.wait_for(self.process.wait(), 1.5)
            except TimeoutError:
                if self.process.returncode is None:
                    self.process.kill()
                await self.process.wait()
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
        if self.sink:
            self.sink.close()
        if self.profile:
            await asyncio.to_thread(shutil.rmtree, self.profile.name, True)
            self.profile.cleanup()
