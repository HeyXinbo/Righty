"""Async JSON-RPC client over a local Codex App Server Unix WebSocket."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from websockets.asyncio.client import unix_connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from . import __version__

logger = logging.getLogger("righty_mobile.rpc")


class CodexRpcError(Exception):
    """JSON-RPC error returned by Codex App Server."""

    def __init__(self, code: int | None, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class CodexDisconnectedError(Exception):
    """Raised when the local Codex Unix WebSocket is not connected."""


NotificationHandler = Callable[[str, dict[str, Any]], Awaitable[None]]
ServerRequestHandler = Callable[[Any, str, dict[str, Any], int], Awaitable[None]]
ConnectHandler = Callable[[int], Awaitable[None]]
DisconnectHandler = Callable[[int, str], Awaitable[None]]


class CodexUnixRpcClient:
    """Persistent auto-reconnecting JSON-RPC client for a local Unix domain socket."""

    def __init__(
        self,
        socket_path: Path,
        *,
        on_notification: NotificationHandler | None = None,
        on_server_request: ServerRequestHandler | None = None,
        on_connect: ConnectHandler | None = None,
        on_disconnect: DisconnectHandler | None = None,
        client_name: str = "righty_mobile_bridge",
        client_version: str = __version__,
    ) -> None:
        self.socket_path = Path(socket_path)
        self._on_notification = on_notification
        self._on_server_request = on_server_request
        self._on_connect = on_connect
        self._on_disconnect = on_disconnect
        self._client_name = client_name
        self._client_version = client_version

        self.epoch: int = secrets.randbits(
            48
        )  # Stale browser replies must also fail after restart.
        self.connected: bool = False
        self.last_error: str | None = None
        self.server_info: dict[str, Any] | None = None

        self._ws: Any = None
        self._seq: int = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._send_lock = asyncio.Lock()
        self._closed = False
        self._task: asyncio.Task[None] | None = None
        self._connected_event = asyncio.Event()
        self._bg_tasks: set[asyncio.Task[None]] = set()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._closed = False
            self._task = asyncio.create_task(self._run_loop(), name="codex-rpc-loop")

    async def wait_connected(self, timeout: float = 5.0) -> bool:
        try:
            await asyncio.wait_for(self._connected_event.wait(), timeout=timeout)
            return True
        except TimeoutError:
            return False

    async def close(self) -> None:
        self._closed = True
        ws = self._ws
        if ws is not None:
            try:
                await ws.close()
            except (OSError, WebSocketException):
                logger.debug("Socket already closed")
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        self._fail_pending(CodexDisconnectedError("Codex RPC client closed"))

    def _spawn(self, coro: Awaitable[None]) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _fail_pending(self, exc: Exception) -> None:
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()

    async def _send_raw(self, payload: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None:
            raise CodexDisconnectedError("Not connected to Codex app server")
        encoded = json.dumps(payload, ensure_ascii=False)
        async with self._send_lock:
            if ws is not self._ws:
                raise CodexDisconnectedError("Codex connection changed while waiting to send")
            try:
                await ws.send(encoded)
            except ConnectionClosed as exc:
                raise CodexDisconnectedError("Connection closed while sending") from exc

    async def _raw_call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 15.0,
        allow_during_init: bool = False,
    ) -> Any:
        if not allow_during_init and not self.connected:
            raise CodexDisconnectedError("Codex app server is disconnected")
        self._seq += 1
        req_id = self._seq
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending[req_id] = fut
        try:
            await self._send_raw({"id": req_id, "method": method, "params": params or {}})
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError as exc:
            self._pending.pop(req_id, None)
            raise CodexRpcError(None, f"RPC timeout calling {method}") from exc
        except ConnectionClosed as exc:
            self._pending.pop(req_id, None)
            raise CodexDisconnectedError("Connection closed during RPC") from exc
        except BaseException:
            self._pending.pop(req_id, None)
            raise

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> Any:
        return await self._raw_call(method, params, timeout=timeout)

    async def respond_server_request(
        self,
        request_id: Any,
        result: dict[str, Any],
        expected_epoch: int,
    ) -> None:
        if not self.connected or self.epoch != expected_epoch:
            raise CodexDisconnectedError(
                "Connection changed before sending approval response; wait for replay."
            )
        await self._send_raw({"id": request_id, "result": result})

    async def reconnect_now(self) -> None:
        """Force closing the current socket so the loop immediately reconnects."""
        ws = self._ws
        if ws is not None:
            try:
                await ws.close()
            except (OSError, WebSocketException):
                logger.debug("Socket already closed")

    async def _handle_message(self, raw: str | bytes, epoch: int) -> None:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Ignoring invalid JSON frame from Codex socket")
            return
        if not isinstance(msg, dict):
            return

        has_id = "id" in msg
        has_method = "method" in msg

        if has_id and has_method:
            if self._on_server_request is not None:
                # Record a request before handling any following resolution.
                await self._safe_server_request(
                    msg["id"], str(msg["method"]), msg.get("params") or {}, epoch
                )
        elif has_id:
            req_id = msg["id"]
            fut = self._pending.pop(req_id, None)
            if fut is not None and not fut.done():
                if "error" in msg and msg["error"] is not None:
                    err = msg["error"]
                    if isinstance(err, dict):
                        fut.set_exception(
                            CodexRpcError(
                                err.get("code"),
                                str(err.get("message", "RPC error")),
                                err.get("data"),
                            )
                        )
                    else:
                        fut.set_exception(CodexRpcError(None, str(err)))
                else:
                    fut.set_result(msg.get("result"))
        elif has_method and self._on_notification is not None:
            method = str(msg["method"])
            notify = self._safe_notification(method, msg.get("params") or {})
            # A queue notification only carries an ID. Its handler needs a
            # queue/list reply from this same reader, so it must not block it.
            if method == "thread/queue/changed":
                self._spawn(notify)
            else:
                await notify

    async def _safe_notification(self, method: str, params: dict[str, Any]) -> None:
        try:
            assert self._on_notification is not None
            await self._on_notification(method, params)
        except Exception:
            logger.exception("Error handling Codex notification %s", method)

    async def _safe_server_request(
        self,
        request_id: Any,
        method: str,
        params: dict[str, Any],
        epoch: int,
    ) -> None:
        try:
            assert self._on_server_request is not None
            await self._on_server_request(request_id, method, params, epoch)
        except Exception:
            logger.exception("Error handling Codex server request %s", method)

    async def _run_loop(self) -> None:
        delays = [0.5, 1.0, 2.0, 5.0]
        attempt = 0

        while not self._closed:
            current_epoch = self.epoch
            reader_task: asyncio.Task[None] | None = None
            reason = "disconnected"
            was_connected = False
            try:
                async with unix_connect(
                    path=str(self.socket_path),
                    uri="ws://localhost/",
                    max_size=32 * 1024 * 1024,
                    open_timeout=5,
                    close_timeout=2,
                ) as ws:
                    self._ws = ws
                    next_epoch = self.epoch + 1

                    async def reader(connection=ws, generation=next_epoch) -> None:
                        async for frame in connection:
                            await self._handle_message(frame, generation)

                    reader_task = asyncio.create_task(reader(), name="codex-rpc-reader")
                    init_result = await self._raw_call(
                        "initialize",
                        {
                            "clientInfo": {
                                "name": self._client_name,
                                "version": self._client_version,
                            },
                            "capabilities": {
                                "experimentalApi": True,
                                "requestAttestation": False,
                            },
                        },
                        timeout=10.0,
                        allow_during_init=True,
                    )
                    await self._send_raw({"method": "initialized"})

                    self.epoch = next_epoch
                    current_epoch = next_epoch
                    self.server_info = init_result if isinstance(init_result, dict) else None
                    self.connected = True
                    self.last_error = None
                    self._connected_event.set()
                    was_connected = True
                    attempt = 0

                    if self._on_connect is not None:
                        self._spawn(self._safe_on_connect(next_epoch))

                    await reader_task
                    reason = "connection closed"
            except (
                WebSocketException,
                OSError,
                CodexRpcError,
                CodexDisconnectedError,
                EOFError,
            ) as exc:
                reason = str(exc) or exc.__class__.__name__
                self.last_error = reason
            finally:
                if reader_task is not None:
                    reader_task.cancel()
                    await asyncio.gather(reader_task, return_exceptions=True)
                self._ws = None
                self.connected = False
                self._connected_event.clear()
                self._fail_pending(CodexDisconnectedError(reason))
                if was_connected and self._on_disconnect is not None:
                    await self._safe_on_disconnect(current_epoch, reason)

            if self._closed:
                break
            delay = delays[min(attempt, len(delays) - 1)]
            attempt += 1
            await asyncio.sleep(delay)

    async def _safe_on_connect(self, epoch: int) -> None:
        try:
            assert self._on_connect is not None
            await self._on_connect(epoch)
        except Exception:
            logger.exception("Error in on_connect callback")

    async def _safe_on_disconnect(self, epoch: int, reason: str) -> None:
        try:
            assert self._on_disconnect is not None
            await self._on_disconnect(epoch, reason)
        except Exception:
            logger.exception("Error in on_disconnect callback")
