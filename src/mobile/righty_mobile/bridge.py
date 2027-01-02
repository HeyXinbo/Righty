"""Core Righty Mobile bridge enforcing lock safety, allowlists, approvals, and SSE."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import tomllib
import uuid
import weakref
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .activity import DesktopActivityIndex
from .attachments import item_sources, markdown_images
from .codex_rpc import CodexDisconnectedError, CodexRpcError, CodexUnixRpcClient
from .config import BridgeConfig
from .models import (
    PendingApproval,
    build_user_input,
    command_preview,
    mark_answered,
    normalize_approval,
    normalize_user_input_list,
    question_list,
    reply_ids,
    normalize_item,
    normalize_queued_submission,
    normalize_thread_summary,
    normalize_turn,
    queue_text_parts,
    request_id_key,
)
from .projects import ProjectIndex
from .store import AllowlistStore, AuthStore

logger = logging.getLogger("righty_mobile.bridge")


class BridgeError(Exception):
    """Domain error mapped cleanly to an HTTP JSON response."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra or {}

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"error": self.code, "message": self.message}
        payload.update(self.extra)
        return payload


@dataclass
class _Subscriber:
    thread_id: str
    device_id: str
    queue: asyncio.Queue[tuple[str, dict[str, Any]] | None]


def _updated_time(item: dict[str, Any]) -> float:
    ts = item.get("updatedAt") or item.get("createdAt")
    if isinstance(ts, bool) or not ts:
        return 0.0
    try:
        value = float(ts)
        return value / 1000 if value > 1e12 else value
    except (TypeError, ValueError):
        try:
            return datetime.fromisoformat(str(ts)).timestamp()
        except (ValueError, OSError, OverflowError):
            return 0.0


def _utc_iso() -> str:
    return datetime.now(UTC).isoformat()


def _extract_active_turn_id(thread_obj: dict[str, Any] | None) -> str | None:
    if not isinstance(thread_obj, dict):
        return None
    status = thread_obj.get("status")
    status_type = status.get("type") if isinstance(status, dict) else status
    if status_type != "active":
        return None
    turns = thread_obj.get("turns") or []
    for turn in reversed(turns):
        if isinstance(turn, dict):
            tstatus = str(turn.get("status") or "")
            if tstatus in ("inProgress", "in_progress", "active", "running"):
                return str(turn.get("id") or "") or None
    return None


def _is_stale_turn_error(message: str) -> bool:
    low = message.lower()
    return (
        "expected active turn" in low
        or "no active turn" in low
        or "turn mismatch" in low
        or "not active" in low
        or "wrong turn" in low
    )


class RightyMobileBridge:
    """High-level safe facade over CodexUnixRpcClient."""

    def __init__(
        self,
        config: BridgeConfig,
        auth_store: AuthStore,
        allowlist: AllowlistStore,
        *,
        rpc: CodexUnixRpcClient | None = None,
    ) -> None:
        self.config = config
        self.auth_store = auth_store
        self.allowlist = allowlist
        self.rpc = rpc or CodexUnixRpcClient(
            config.codex_socket,
            on_notification=self._on_notification,
            on_server_request=self._on_server_request,
            on_connect=self._on_connect,
            on_disconnect=self._on_disconnect,
        )

        self._desktop_activity = DesktopActivityIndex(config.codex_home)
        self._approval_lock = asyncio.Lock()
        self._create_locks = weakref.WeakValueDictionary()
        self._send_locks = weakref.WeakValueDictionary()
        self._answer_locks = weakref.WeakValueDictionary()
        self._sent_answers: dict[tuple[str, str], float] = {}
        self._allocated: dict[tuple[str, str], str] = {}
        self._created: dict[tuple[str, str], str] = {}
        self._queue_locks = weakref.WeakValueDictionary()
        self._approvals: dict[tuple[str, str], PendingApproval] = {}
        self._resumed_threads: set[str] = set()
        self._settings: dict[str, dict[str, Any]] = {}
        self._thread_meta: dict[str, dict[str, Any]] = {}
        self._active_turn_ids: dict[str, str | None] = {}
        self._commands: dict[tuple[str, str, str], dict] = {}
        self._output_flush: asyncio.TimerHandle | None = None
        self._subscribers: dict[str, list[_Subscriber]] = {}
        self._media: dict[tuple, tuple] = {}
        self._catalog = None
        self._started = False

    async def start(self) -> None:
        if not self._started:
            self._started = True
            self.rpc.start()

    async def close(self) -> None:
        # Notify all SSE subscribers to exit cleanly.
        for subs in list(self._subscribers.values()):
            for sub in list(subs):
                self._enqueue_event(sub, None)
        self._subscribers.clear()
        await self.rpc.close()
        self._started = False

    # ------------------------------------------------------------------
    # Event subscription & revocation
    # ------------------------------------------------------------------

    def subscribe(self, thread_id: str, device_id: str) -> _Subscriber:
        sub = _Subscriber(
            thread_id=thread_id,
            device_id=device_id,
            queue=asyncio.Queue(maxsize=256),
        )
        self._subscribers.setdefault(thread_id, []).append(sub)
        return sub

    def unsubscribe(self, sub: _Subscriber) -> None:
        subs = self._subscribers.get(sub.thread_id)
        if not subs:
            return
        try:
            subs.remove(sub)
        except ValueError:
            pass
        if not subs:
            self._subscribers.pop(sub.thread_id, None)

    def _enqueue_event(self, sub: _Subscriber, item: tuple[str, dict[str, Any]] | None) -> None:
        if sub.queue.full():
            try:
                sub.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            sub.queue.put_nowait(item)
        except asyncio.QueueFull:
            pass

    def _broadcast(self, thread_id: str, event: str, data: dict[str, Any]) -> None:
        if not self.allowlist.is_allowed(
            thread_id, self._thread_meta.get(thread_id, {}).get("cwd")
        ):
            return
        for sub in list(self._subscribers.get(thread_id, ())):
            self._enqueue_event(sub, (event, data))

    def _broadcast_all(self, event: str, data: dict[str, Any]) -> None:
        for thread_id in list(self._subscribers.keys()):
            self._broadcast(thread_id, event, data)

    def revoke_device_streams(self, device_id: str) -> int:
        count = 0
        for subs in list(self._subscribers.values()):
            for sub in list(subs):
                if sub.device_id == device_id:
                    self._enqueue_event(
                        sub,
                        ("auth_revoked", {"message": "此设备配对已被撤销，请重新配对。"}),
                    )
                    self._enqueue_event(sub, None)
                    count += 1
        return count

    # ------------------------------------------------------------------
    # Codex RPC callbacks
    # ------------------------------------------------------------------

    async def _on_connect(self, epoch: int) -> None:
        self._resumed_threads.clear()
        self._active_turn_ids.clear()
        self._commands.clear()
        self._settings.clear()
        self._catalog = None
        self._media.clear()
        self._broadcast_all(
            "bridge_status",
            {"codexConnected": True, "connectionEpoch": epoch, "clearedApprovals": False},
        )
        # Re-join subscribed loaded threads so Codex replays any pending approvals.
        for thread_id in list(self._subscribers.keys()):
            if self.allowlist.is_allowed(
                thread_id, self._thread_meta.get(thread_id, {}).get("cwd")
            ):
                try:
                    snap = await self.get_thread_snapshot(thread_id)
                    self._broadcast(thread_id, "snapshot", snap)
                except BridgeError:
                    logger.debug("Failed to refresh thread %s on reconnect", thread_id)

    async def _on_disconnect(self, epoch: int, reason: str) -> None:
        async with self._approval_lock:
            had_approvals = bool(self._approvals)
            self._approvals.clear()
        self._resumed_threads.clear()
        self._active_turn_ids.clear()
        self._commands.clear()
        self._settings.clear()
        self._catalog = None
        self._media.clear()
        self._broadcast_all(
            "bridge_status",
            {
                "codexConnected": False,
                "connectionEpoch": epoch,
                "clearedApprovals": had_approvals,
                "reason": reason,
            },
        )

    async def _on_server_request(
        self,
        raw_id: Any,
        method: str,
        params: dict[str, Any],
        epoch: int,
    ) -> None:
        approval = normalize_approval(raw_id, method, params, epoch)
        if approval is None:
            return
        # Command working directories can differ from the authorized project.
        cwd = self._thread_meta.get(approval.thread_id, {}).get("cwd")
        if not self.allowlist.is_allowed(approval.thread_id, cwd):
            return
        async with self._approval_lock:
            if epoch != self.rpc.epoch or not self.rpc.connected:
                return
            self._approvals[(approval.thread_id, approval.key)] = approval
        self._broadcast(approval.thread_id, "approval_requested", approval.public_dict())

    def _flush_outputs(self) -> None:
        self._output_flush = None
        for (tid, turn_id, item_id), item in self._commands.items():
            if item.pop("_changed", False):
                self._broadcast(tid, "command_output", {
                    "threadId": tid, "turnId": turn_id, "itemId": item_id,
                    "outputPreview": item["outputPreview"],
                })

    def _clear_commands(self, tid: str, turn_id: str | None = None) -> None:
        for key in list(self._commands):
            if key[0] == tid and (turn_id is None or key[1] == turn_id):
                del self._commands[key]

    def _track_command(self, tid: str, turn_id: str, item: dict) -> None:
        if len(self._commands) >= 128:
            self._commands.pop(next(iter(self._commands)))
        self._commands[tid, turn_id, item["id"]] = {
            **item, "command": item["command"][:4096], "_start": time.monotonic(),
        }

    def _restore_commands(self, tid: str, turn: dict) -> None:
        # Some thread/read responses omit the running item or its partial output.
        by_id = {item["id"]: item for item in turn["items"] if item.get("type") == "commandExecution"}
        for item in by_id.values():
            key = (tid, turn["id"], item["id"])
            if item["status"] != "inProgress":
                self._commands.pop(key, None)
            elif key not in self._commands:
                self._track_command(tid, turn["id"], item)
        for (thread, turn_id, item_id), cached in self._commands.items():
            if thread != tid or turn_id != turn["id"]:
                continue
            item = by_id.get(item_id)
            if not item:
                item = {k: v for k, v in cached.items() if not k.startswith("_")}
                turn["items"].append(item)
            item["outputPreview"] = cached["outputPreview"] or item["outputPreview"]
            item["elapsedMs"] = int((time.monotonic() - cached["_start"]) * 1000)

    async def _on_notification(self, method: str, params: dict[str, Any]) -> None:
        thread_id = str(params.get("threadId") or "")
        if not thread_id:
            return
        known_cwd = self._thread_meta.get(thread_id, {}).get("cwd")
        if not self.allowlist.is_allowed(thread_id, known_cwd):
            return

        if method == "thread/settings/updated":
            settings = params.get("threadSettings")
            if isinstance(settings, dict):
                self._remember_settings(thread_id, settings)
            return

        if method == "item/agentMessage/delta":
            self._broadcast(
                thread_id,
                "agent_delta",
                {
                    "threadId": thread_id,
                    "turnId": params.get("turnId"),
                    "itemId": params.get("itemId"),
                    "delta": str(params.get("delta") or ""),
                },
            )
            return

        if method == "item/commandExecution/outputDelta":
            key = (thread_id, params.get("turnId"), params.get("itemId"))
            cached = self._commands.get(key)
            delta = params.get("delta")
            if cached and isinstance(delta, str) and delta:
                cached["outputPreview"] = command_preview(cached["outputPreview"] + delta[-4096:])
                if not cached.get("_sent"):
                    cached["_sent"] = True
                    self._broadcast(thread_id, "command_output", {
                        "threadId": thread_id, "turnId": key[1], "itemId": key[2],
                        "outputPreview": cached["outputPreview"],
                    })
                    return
                cached["_changed"] = True
                if self._output_flush is None:
                    self._output_flush = asyncio.get_running_loop().call_later(0.15, self._flush_outputs)
            return

        if method in ("item/started", "item/completed"):
            raw_item = params.get("item")
            if isinstance(raw_item, dict):
                item = normalize_item(raw_item)
                turn_id = params.get("turnId")
                started = method == "item/started"
                if item["type"] == "commandExecution" and turn_id and item["id"]:
                    if started:
                        item["status"] = "inProgress"
                        self._track_command(thread_id, turn_id, item)
                    else:
                        cached = self._commands.pop((thread_id, turn_id, item["id"]), None)
                        if cached and not item["outputPreview"]:
                            item["outputPreview"] = cached["outputPreview"]
                self._broadcast(thread_id, "item_started" if started else "item_completed", {
                    "threadId": thread_id, "turnId": turn_id, "item": item,
                })
            return

        if method == "item/mcpToolCall/progress":
            self._broadcast(
                thread_id,
                "mcp_progress",
                {
                    "threadId": thread_id,
                    "turnId": params.get("turnId"),
                    "itemId": params.get("itemId"),
                    "message": str(params.get("message") or ""),
                },
            )
            return

        if method == "turn/started":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            turn_id = str(turn.get("id") or "") or None
            if turn_id:
                self._active_turn_ids[thread_id] = turn_id
            self._broadcast(
                thread_id,
                "turn_started",
                {"threadId": thread_id, "turn": normalize_turn(turn)},
            )
            return

        if method == "turn/completed":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            turn_id = str(turn.get("id") or "") or None
            self._clear_commands(thread_id, turn_id)
            if self._active_turn_ids.get(thread_id) == turn_id or turn_id is None:
                self._active_turn_ids[thread_id] = None
            self._broadcast(
                thread_id,
                "turn_completed",
                {"threadId": thread_id, "turn": normalize_turn(turn)},
            )
            return

        if method == "thread/status/changed":
            status = params.get("status")
            status_type = status.get("type") if isinstance(status, dict) else str(status or "")
            if status_type == "notLoaded":
                self._resumed_threads.discard(thread_id)
                self._settings.pop(thread_id, None)
            if status_type != "active":
                self._clear_commands(thread_id)
                self._active_turn_ids[thread_id] = None
            self._broadcast(
                thread_id,
                "thread_status",
                {
                    "threadId": thread_id,
                    "statusType": status_type,
                    "activeTurnId": self._active_turn_ids.get(thread_id),
                },
            )
            return

        if method == "thread/queue/changed":
            try:
                queue = await self._fetch_queue(thread_id, required=True)
                self._broadcast(
                    thread_id,
                    "queue_updated",
                    {"threadId": thread_id, "queue": queue},
                )
            except BridgeError:
                logger.debug("Queue refresh deferred")
            return

        if method == "serverRequest/resolved":
            key = request_id_key(params.get("requestId"))
            async with self._approval_lock:
                self._approvals.pop((thread_id, key), None)
            self._broadcast(
                thread_id,
                "approval_resolved",
                {"threadId": thread_id, "requestId": key},
            )
            return

        if method == "error":
            err = params.get("error")
            msg = err.get("message") if isinstance(err, dict) else str(err or "")
            self._broadcast(
                thread_id,
                "error",
                {"threadId": thread_id, "message": msg},
            )

    # ------------------------------------------------------------------
    # Internal RPC helpers
    # ------------------------------------------------------------------

    async def _rpc_call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> Any:
        try:
            return await self.rpc.call(method, params, timeout=timeout)
        except CodexDisconnectedError as exc:
            raise BridgeError(503, "codex_disconnected", "本地 Codex 共享服务暂未连接。") from exc
        except CodexRpcError as exc:
            raise BridgeError(502, "codex_rpc_error", exc.message) from exc

    async def _fetch_loaded_ids(self) -> set[str]:
        ids = set()
        params = {}
        while True:
            page = await self._rpc_call("thread/loaded/list", params)
            ids.update(str(tid) for tid in page.get("data", []) if tid)
            cursor = page.get("nextCursor")
            if not cursor:
                return ids
            params = {"cursor": cursor}

    async def _fetch_queue(self, thread_id: str, *, required: bool = False) -> list[dict[str, Any]]:
        try:
            res = await self._rpc_call("thread/queue/list", {"threadId": thread_id})
        except BridgeError:
            if required:
                raise
            return []
        data = res.get("data") if isinstance(res, dict) else []
        return [
            normalize_queued_submission(item) for item in (data or []) if isinstance(item, dict)
        ]

    async def _read_thread_readonly(
        self, thread_id: str, include_turns: bool = False
    ) -> dict[str, Any]:
        res = await self._rpc_call(
            "thread/read",
            {"threadId": thread_id, "includeTurns": include_turns},
        )
        thread = res.get("thread") if isinstance(res, dict) else None
        if not isinstance(thread, dict):
            raise BridgeError(404, "thread_not_found", "未找到该会话。")
        return thread

    async def _ensure_thread_allowed(
        self, thread_id: str, *, require_loaded: bool = False
    ) -> tuple[dict[str, Any] | None, set[str]]:
        if not self.allowlist.has_any_rules():
            raise BridgeError(
                403,
                "not_allowlisted",
                "当前尚未配置任何会话白名单，请先在 Mac 端添加允许的会话或项目目录。",
            )

        rules = self.allowlist.snapshot()
        explicit = thread_id in rules["thread_ids"]
        if not explicit and not rules["cwds"]:
            raise BridgeError(403, "not_allowlisted", "该会话不在 Mac 端配置的白名单中。")
        cached = self._thread_meta.get(thread_id)
        if explicit and cached:
            loaded_ids = await self._fetch_loaded_ids()
            if require_loaded and thread_id not in loaded_ids:
                raise BridgeError(
                    409,
                    "thread_not_live",
                    "会话连接已变化，请重新打开会话。",
                )
            return cached, loaded_ids

        # A project's cwd may change. Recheck directory grants before a write.
        thread = await self._read_thread_readonly(thread_id, include_turns=False)
        self._thread_meta[thread_id] = {k: v for k, v in thread.items() if k != "turns"}
        if not self.allowlist.is_allowed(thread_id, thread.get("cwd")):
            raise BridgeError(
                403,
                "not_allowlisted",
                "该会话不在 Mac 端配置的白名单中。",
            )
        loaded_ids = await self._fetch_loaded_ids()
        if require_loaded and thread_id not in loaded_ids:
            raise BridgeError(
                409,
                "thread_not_live",
                "会话连接已变化，请重新打开会话。",
            )
        return thread, loaded_ids

    async def _fetch_righty_mcp_status(self, thread_id: str) -> dict[str, list[str]]:
        try:
            res = await self._rpc_call(
                "mcpServerStatus/list",
                {"threadId": thread_id, "limit": 100, "detail": "toolsAndAuthOnly"},
                timeout=1.5,
            )
        except BridgeError:
            return {}
        data = res.get("data") if isinstance(res, dict) else []
        out: dict[str, list[str]] = {}
        for item in data or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            if name.startswith("righty-"):
                raw_tools = item.get("tools") or {}
                if isinstance(raw_tools, dict):
                    tools = sorted(str(k) for k in raw_tools)
                elif isinstance(raw_tools, list):
                    tools = sorted(
                        str(t.get("name") if isinstance(t, dict) else t) for t in raw_tools
                    )
                else:
                    tools = []
                out[name.removeprefix("righty-")] = tools
        return out

    def _pending_approvals_for(self, thread_id: str) -> list[dict[str, Any]]:
        out = []
        for (tid, _key), app in self._approvals.items():
            if tid == thread_id and not app.responded and app.connection_epoch == self.rpc.epoch:
                out.append(app.public_dict())
        return out

    @staticmethod
    def _no_method(exc: BridgeError) -> bool:
        return exc.code == "codex_rpc_error" and any(
            s in str(exc).lower() for s in ("unknown method", "method not found", "unsupported method",
                                             "unhandled mock method", "unknown variant")
        )

    async def read_media_item(self, tid, turn, item):
        meta = await self._read_thread_readonly(tid)
        if meta.get("id") != tid or not self.allowlist.is_allowed(tid, meta.get("cwd")):
            raise BridgeError(403, "not_allowlisted", "该会话不在授权范围内。")
        try:
            result = await self._rpc_call("thread/items/read", {
                "threadId": tid, "turnId": turn, "itemIds": [item],
            })
        except BridgeError as exc:
            if not self._no_method(exc):
                raise
            return await self._read_thread_readonly(tid, include_turns=True)
        found = [e["item"] for e in result["data"] if e.get("turnId") == turn and e["item"].get("id") == item]
        return {**meta, "turns": [{"id": turn, "items": found}]}

    async def recent(self, tid, cursor=None, sub=None):
        """The legacy full snapshot is still used for unpaged clients and old servers."""
        loaded = await self._fetch_loaded_ids()
        meta = await self._read_thread_readonly(tid)
        if meta.get("id") != tid or not self.allowlist.is_allowed(tid, meta.get("cwd")):
            raise BridgeError(403, "not_allowlisted", "该会话不在授权范围内。")
        response = {"thread": meta}
        if tid in loaded and tid not in self._resumed_threads:
            response = await self._rpc_call("thread/resume", {"threadId": tid, "excludeTurns": True})
            meta = response["thread"]
            if meta.get("id") != tid or not self.allowlist.is_allowed(tid, meta.get("cwd")):
                raise BridgeError(403, "not_allowlisted", "该会话不在授权范围内。")
        try:
            page = await self._rpc_call("thread/turns/list", {
                "threadId": tid, "itemsView": "full", "sortDirection": "desc",
                "cursor": cursor, "limit": 12,
            })
        except BridgeError as exc:
            if not self._no_method(exc) or cursor:
                raise
            return await self.get_thread_snapshot(tid, sub), None
        thread = {**meta, "turns": list(reversed(page["data"]))}
        if tid in loaded:
            snap = await self._build_live_snapshot(tid, loaded, sub, {**response, "thread": thread},
                                                    update_active=not cursor)
        else:
            snap = await self._build_history_snapshot(tid, thread)
        return snap, page.get("nextCursor")

    async def _build_live_snapshot(
        self, thread_id: str, loaded_ids: set[str] | None = None, sub: _Subscriber | None = None,
        res: dict | None = None, *, update_active=True,
    ) -> dict[str, Any]:
        if loaded_ids is None:
            loaded_ids = await self._fetch_loaded_ids()
        if thread_id not in loaded_ids:
            return await self._build_history_snapshot(thread_id)

        # ONLY called after confirming thread_id is already in thread/loaded/list!
        if res is None:
            if thread_id in self._resumed_threads:
                res = {"thread": await self._read_thread_readonly(thread_id, include_turns=True)}
            else:
                res = await self._rpc_call("thread/resume", {"threadId": thread_id})
        thread = res.get("thread") if isinstance(res, dict) else None
        if not isinstance(thread, dict):
            raise BridgeError(502, "codex_rpc_error", "会话恢复响应无效。")
        if not self.allowlist.is_allowed(thread_id, thread.get("cwd")):
            raise BridgeError(403, "not_allowlisted", "当前项目已不在授权范围。")
        if sub:
            self._reconcile_deltas(sub, thread)
        self._remember_media(thread)
        self._resumed_threads.add(thread_id)
        if res.get("model"):
            self._settings[thread_id] = {
                "model": res["model"], "effort": res.get("reasoningEffort"),
                "serviceTier": res.get("serviceTier"),
            }
        self._thread_meta[thread_id] = {k: v for k, v in thread.items() if k != "turns"}
        active_turn_id = _extract_active_turn_id(thread)
        if update_active:
            self._active_turn_ids[thread_id] = active_turn_id

        summary = normalize_thread_summary(thread, is_live=True)
        turns = [normalize_turn(t) for t in (thread.get("turns") or []) if isinstance(t, dict)]
        mark_answered(turns)
        for turn in turns:
            if turn["id"] == active_turn_id:
                self._restore_commands(thread_id, turn)
        queue, mcp_status, bots = await asyncio.gather(
            self._fetch_queue(thread_id), self._fetch_righty_mcp_status(thread_id), self.list_bots()
        )
        if mcp_status:
            for bot in bots:
                bot["tools"] = mcp_status.get(bot["id"], [])
                bot["mcpReady"] = bool(bot["tools"])

        async with self._approval_lock:
            approvals = self._pending_approvals_for(thread_id)

        return {
            "thread": summary,
            "mode": "live",
            "settings": self._settings.get(thread_id),
            "syncedAt": _utc_iso(),
            "codexConnected": self.rpc.connected,
            "connectionEpoch": self.rpc.epoch,
            "activeTurnId": active_turn_id,
            "turns": turns,
            "queue": queue,
            "approvals": approvals,
            "bots": bots,
            "capabilities": {
                "canSteer": bool(active_turn_id),
                "canStartTurn": active_turn_id is None,
                "canQueue": True,
                "canWithdraw": True,
                "canApprove": True,
                "canInterrupt": bool(active_turn_id),
            },
        }

    async def _build_history_snapshot(self, thread_id: str, thread: dict | None = None) -> dict[str, Any]:
        # NEVER calls thread/resume. Strictly read-only thread/read (+ optional queue/list).
        paged = thread is not None
        if not paged:
            thread = await self._read_thread_readonly(thread_id, include_turns=True)
        if not self.allowlist.is_allowed(thread_id, thread.get("cwd")):
            raise BridgeError(403, "not_allowlisted", "当前项目已不在授权范围。")
        self._remember_media(thread)
        self._thread_meta[thread_id] = {k: v for k, v in thread.items() if k != "turns"}
        self._active_turn_ids[thread_id] = None
        self._resumed_threads.discard(thread_id)
        self._settings.pop(thread_id, None)

        raw_turns = thread.get("turns")
        if not raw_turns and not paged:
            try:
                tlist = await self._rpc_call(
                    "thread/turns/list", {"threadId": thread_id, "limit": 50,
                                          "itemsView": "full", "sortDirection": "desc"}
                )
                raw_turns = list(reversed(tlist.get("data") or [])) if isinstance(tlist, dict) else []
            except BridgeError:
                raw_turns = []

        summary = normalize_thread_summary(thread, is_live=False)
        turns = [normalize_turn(t) for t in (raw_turns or []) if isinstance(t, dict)]
        mark_answered(turns)
        queue, bots = await asyncio.gather(
            self._fetch_queue(thread_id), self.list_bots(thread_id=None)
        )

        return {
            "thread": summary,
            "mode": "history",
            "syncedAt": _utc_iso(),
            "codexConnected": self.rpc.connected,
            "connectionEpoch": self.rpc.epoch,
            "activeTurnId": None,
            "turns": turns,
            "queue": queue,
            "approvals": [],
            "bots": bots,
            "capabilities": {
                "canContinue": True,
                "canSteer": False,
                "canStartTurn": False,
                "canQueue": True,
                "canWithdraw": True,
                "canApprove": False,
                "canInterrupt": False,
            },
        }

    # ------------------------------------------------------------------
    # Public bridge operations
    # ------------------------------------------------------------------

    def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "codexConnected": self.rpc.connected,
            "connectionEpoch": self.rpc.epoch,
            "hasAllowlist": self.allowlist.has_any_rules(),
            "lastError": None if self.rpc.connected else "Codex 共享服务未连接",
        }

    async def _projects(self, cwds: list[str]) -> ProjectIndex:
        try:
            data = await self._rpc_call("project/list", {"limit": 100}, timeout=2.0)
            rows = data.get("data") or []
        except BridgeError:
            # Older servers still expose cwd and local Desktop assignments.
            rows = []
        return await asyncio.to_thread(ProjectIndex, self.config.codex_home, cwds, rows)

    def creation_status(self, device_id: str, message_id: str) -> dict[str, str]:
        """Read a first-message receipt without sending anything or waiting on the writer."""
        key = (device_id, message_id)
        lock = self._create_locks.get(key)
        if lock and lock.locked() and key not in self._created:
            return {"status": "pending"}
        tid = self._created.get(key) or self._allocated.get(key)
        if tid:
            cwd = self._thread_meta.get(tid, {}).get("cwd")
            if not self.allowlist.is_allowed(tid, cwd):
                raise BridgeError(403, "not_allowlisted", "该会话已不在授权范围内。")
            status = "accepted" if key in self._created else "unconfirmed"
            return {"status": status, "threadId": tid}
        return {"status": "unknown"}

    async def create_thread(self, device_id: str, body: dict[str, Any],
                            files: list[Path] | None = None) -> dict[str, Any]:
        message_id = str(body.get("clientUserMessageId") or "").strip()
        if not message_id or len(message_id) > 128:
            raise BridgeError(400, "invalid_message_id", "缺少有效的消息标识。")
        key = (device_id, message_id)
        async with self._create_locks.setdefault(key, asyncio.Lock()):
            if key in self._created:
                tid = self._created[key]
                await self._ensure_thread_allowed(tid)
                return {"threadId": tid}
            if key in self._allocated:
                tid = self._allocated[key]
                await self._ensure_thread_allowed(tid)
                return {"threadId": tid, "status": "unconfirmed"}
            index = await self._projects(self.allowlist.snapshot()["cwds"])
            target = next((p for p in index.targets if p.id == body.get("targetId")), None)
            if not target:
                raise BridgeError(403, "unknown_project", "项目已不可用，请刷新后重新选择。")
            bot = await self._resolve_bot(str(body.get("botId") or "") or None)
            try:
                user_input = build_user_input(str(body.get("text") or ""), bot, files)
            except ValueError as exc:
                raise BridgeError(400, "invalid_input", str(exc)) from exc
            selected = body.get("settings")
            options = await self._model_options(None, selected) if isinstance(selected, dict) else {}
            cwd = target.cwd
            if (cwd not in self.allowlist.snapshot()["cwds"] or not Path(cwd).is_dir()
                    or str(Path(cwd).resolve()) != cwd):
                raise BridgeError(403, "unavailable_project", "项目目录不存在或未授权。")
            # Inherit Codex permissions. A phone can only select a known target.
            params = {"cwd": cwd}
            if target.project_id:
                params["projectId"] = target.project_id
            if options:
                params["model"] = options["model"]
                params["serviceTier"] = options["serviceTier"] or "default"
            started = await self._rpc_call("thread/start", params)
            thread = started.get("thread") or {}
            tid = thread.get("id")
            if (not tid or not thread.get("cwd") or str(Path(thread["cwd"]).resolve()) != cwd
                    or cwd not in self.allowlist.snapshot()["cwds"]):
                raise BridgeError(409, "project_changed", "项目目录已变化，未发送消息。")
            self._thread_meta[tid] = {k: v for k, v in thread.items() if k != "turns"}
            # The thread exists even if the acknowledgement of turn/start is
            # lost. Never allocate a second one for this device/message pair.
            self._allocated[key] = tid
            if len(self._allocated) > 128:
                self._allocated.pop(next(iter(self._allocated)))
            self._resumed_threads.add(tid)
            self._settings[tid] = {
                "model": options.get("model") or started.get("model"),
                "effort": options.get("effort") or started.get("reasoningEffort"),
                "serviceTier": options.get("serviceTier", started.get("serviceTier")),
            }
            try:
                response = await self._rpc_call("turn/start", {
                    "threadId": tid, "input": user_input, "clientUserMessageId": message_id, **options,
                })
            except BridgeError as exc:
                if exc.code == "codex_disconnected" or "RPC timeout" in exc.message:
                    return {"threadId": tid, "status": "unconfirmed"}
                self._allocated.pop(key, None)
                raise
            turn = response.get("turn") or {}
            if turn.get("id") and turn.get("status") == "inProgress":
                self._active_turn_ids.setdefault(tid, turn["id"])
            self._allocated.pop(key, None)
            self._created[key] = tid
            if len(self._created) > 128:
                self._created.pop(next(iter(self._created)))
            return {"threadId": tid}

    def _trim_metadata(self) -> None:
        if len(self._thread_meta) <= 2048:
            return
        retained = set(self._subscribers) | set(self._created.values()) | set(self._allocated.values())
        retained.update(tid for tid, _ in self._approvals)
        for tid in list(self._thread_meta):
            if len(self._thread_meta) <= 1536:
                break
            if tid in retained or self._active_turn_ids.get(tid):
                continue
            self._thread_meta.pop(tid, None)
            self._resumed_threads.discard(tid)
            self._active_turn_ids.pop(tid, None)
            self._settings.pop(tid, None)

    async def _activity_states(
        self, rows: dict[str, dict], loaded: set[str]
    ) -> tuple[dict[str, str], list[str]]:
        # The indexed list may report notLoaded for an active thread. Only ask
        # for metadata on the shared server. Never resume a desktop writer.
        # Reuse the authorized metadata reads, including idle shared chats.
        # Never expose the global loaded/list result to a paired device.
        live_ids = []

        async def shared(tid):
            try:
                thread = await self._read_thread_readonly(tid)
            except BridgeError:
                return None
            if thread.get("id") != tid or not self.allowlist.is_allowed(tid, thread.get("cwd")):
                return None
            live_ids.append(tid)
            summary = normalize_thread_summary(thread, is_live=True)
            if "waitingOnApproval" in summary["activeFlags"]:
                return tid, "approval"
            if "waitingOnUserInput" in summary["activeFlags"]:
                return tid, "input"
            if summary["statusType"] == "active":
                return tid, "running"
            return None

        cutoff = time.time() - 300
        desktop = [row for tid, row in rows.items()
                   if tid not in loaded and row.get("path") and _updated_time(row) >= cutoff]
        states, *results = await asyncio.gather(
            asyncio.to_thread(self._desktop_activity.statuses, desktop),
            *(shared(tid) for tid in loaded.intersection(rows)),
        )
        states.update(pair for pair in results if pair)
        for (tid, _), approval in self._approvals.items():
            if tid in rows and not approval.responded and approval.connection_epoch == self.rpc.epoch:
                states[tid] = "input" if approval.kind == "question" else "approval"
        return states, sorted(live_ids)

    async def thread_activity(self) -> dict[str, Any]:
        """Refresh just the state map without rebuilding projects or loading messages."""
        allowed = self.allowlist.snapshot()
        if not allowed["thread_ids"] and not allowed["cwds"]:
            return {"activity": {}, "liveThreadIds": []}
        loaded = await self._fetch_loaded_ids()
        cutoff = time.time() - 300
        rows = {tid: meta for tid, meta in self._thread_meta.items()
                if (tid in loaded or _updated_time(meta) >= cutoff or tid in allowed["thread_ids"])
                and self.allowlist.is_allowed(tid, meta.get("cwd"))}
        for tid in allowed["thread_ids"]:
            # A phone may continue polling after a bridge restart, before
            # list_threads has repopulated metadata for explicit grants.
            if tid in loaded:
                rows.setdefault(tid, {"id": tid})  # _activity_states rechecks the live thread.
                continue
            try:
                thread = await self._read_thread_readonly(tid)
            except BridgeError:
                continue
            if thread.get("id") == tid and self.allowlist.is_allowed(tid, thread.get("cwd")):
                rows[tid] = thread
        if allowed["cwds"]:
            try:
                recent = await self._rpc_call("thread/list", {
                    "cwd": allowed["cwds"], "limit": 100, "useStateDbOnly": True,
                    "sortKey": "updated_at", "sortDirection": "desc",
                })
            except BridgeError as error:
                if error.code != "codex_rpc_error":
                    raise
            else:
                for row in recent.get("data", []):
                    tid = row.get("id")
                    if tid and self.allowlist.is_allowed(tid, row.get("cwd")):
                        rows[tid] = row
        activity, live = await self._activity_states(rows, loaded)
        return {"activity": activity, "liveThreadIds": live}

    async def list_threads(self, *, project_view: bool = False, cursor: str | None = None) -> dict[str, Any]:
        allow_snap = self.allowlist.snapshot()
        if not allow_snap["thread_ids"] and not allow_snap["cwds"]:
            return {
                "threads": [],
                "hasAllowlist": False,
                "codexConnected": self.rpc.connected,
                "syncedAt": _utc_iso(),
            }

        loaded_ids, projects = await asyncio.gather(
            self._fetch_loaded_ids(), self._projects(allow_snap["cwds"])
        )
        seen: dict[str, dict[str, Any]] = {}
        self._trim_metadata()

        def collect(rows):
            for raw in rows:
                tid = str(raw.get("id") or "")
                if tid and self.allowlist.is_allowed(tid, raw.get("cwd")):
                    self._thread_meta[tid] = {k: v for k, v in raw.items() if k != "turns"}
                    seen[tid] = normalize_thread_summary(raw, is_live=(tid in loaded_ids))
                    seen[tid]["project"] = projects.describe(raw)

        cwds = allow_snap["cwds"]
        # Sort at the source before paging, otherwise recently resumed old
        # conversations can fall outside the first 1,000 results.
        ordering = {"sortKey": "updated_at", "sortDirection": "desc"}
        next_cursor = None
        if project_view and cwds:
            # Use the indexed list, scoped to authorized directories. Keep the
            # original short list for older clients that render every row.
            try:
                for _ in range(10):
                    result = await self._rpc_call("thread/list", {
                        "cwd": cwds, "limit": 100, "cursor": cursor, "useStateDbOnly": True, **ordering,
                    })
                    collect(result.get("data", []))
                    next_cursor = result.get("nextCursor")
                    if not next_cursor or cursor == next_cursor:
                        next_cursor = None
                        break
                    cursor = next_cursor
            except BridgeError:
                if seen:
                    raise
                project_view = False  # Older Codex versions accept only a single cwd.
        if not project_view:
            filters = [{"cwd": cwd} for cwd in cwds] if len(cwds) <= 5 else [{}]
            for query in filters:
                for _ in range(10 if not query else 1):
                    params = {"limit": 100, **query, **ordering}
                    if cursor:
                        params["cursor"] = cursor
                    try:
                        res = await self._rpc_call("thread/list", params)
                    except BridgeError as exc:
                        if exc.code != "codex_rpc_error" or "timeout" in exc.message.lower():
                            raise
                        ordering = {}
                        params.pop("sortDirection", None)
                        params.pop("sortKey", None)
                        res = await self._rpc_call("thread/list", params)
                    collect(res.get("data", []))
                    if query:
                        break
                    next_cursor = res.get("nextCursor")
                    if not next_cursor or cursor == next_cursor:
                        next_cursor = None
                        break
                    cursor = next_cursor

        # Ensure explicitly allowlisted thread IDs appear even if absent from page 1.
        for tid in allow_snap["thread_ids"]:
            if tid in seen:
                continue
            try:
                raw = await self._read_thread_readonly(tid, include_turns=False)
                self._thread_meta[tid] = raw
                seen[tid] = normalize_thread_summary(raw, is_live=(tid in loaded_ids))
                seen[tid]["project"] = projects.describe(raw)
            except BridgeError:
                continue

        items = list(seen.values())
        async with self._approval_lock:
            for item in items:
                item["pendingApprovals"] = sum(
                    1
                    for (tid, _k), app in self._approvals.items()
                    if tid == item["id"] and app.kind != "question"
                    and not app.responded
                    and app.connection_epoch == self.rpc.epoch
                )

        activity, _ = await self._activity_states(
            {tid: self._thread_meta[tid] for tid in seen if tid in self._thread_meta}, loaded_ids
        )
        for item in items:
            item["activity"] = activity.get(item["id"])

        items.sort(key=_updated_time, reverse=True)
        ranks: dict[str, int] = {}
        for item in items:
            project = item["project"]
            project["order"] = ranks.setdefault(project["id"], len(ranks))
            item["project"] = project
        choices = projects.choices()
        for choice in choices:
            choice["order"] = ranks.get(choice["group"], len(ranks))
        choices.sort(key=lambda choice: choice["order"])
        return {
            "nextCursor": next_cursor,
            "projects": choices,
            "threads": items,
            "hasAllowlist": True,
            "activitySupported": True,
            "codexConnected": self.rpc.connected,
            "syncedAt": _utc_iso(),
        }

    def _remember_media(self, thread: dict) -> None:
        # Keep only small references, never the conversation or inline image bytes.
        tid = thread.get("id")
        for key in list(self._media):
            if key[0] == tid:
                del self._media[key]
        for turn in thread.get("turns") or []:
            for item in turn.get("items") or []:
                kind = item.get("type")
                markdown = kind == "agentMessage"
                if markdown:
                    sources = [{"path": path} for path in markdown_images(item.get("text") or "")]
                else:
                    sources = item_sources(item)
                for index, source in enumerate(sources):
                    if not source.get("path") or source.get("result") or source.get("url"):
                        continue
                    if len(source["path"]) > 4096:
                        continue
                    key = (tid, turn.get("id"), item.get("id"), markdown, index)
                    self._media[key] = (thread.get("cwd"), thread.get("updatedAt"), kind, source)
                    if len(self._media) > 256:
                        self._media.pop(next(iter(self._media)))

    @staticmethod
    def _reconcile_deltas(sub: _Subscriber, thread: dict) -> None:
        # Only examine the backlog at the read boundary, before metadata RPCs.
        # Remove a prefix of buffered deltas already present in the snapshot,
        # retaining late deltas and every approval, status and completion event.
        if sub.queue.empty():
            return
        events = [sub.queue.get_nowait() for _ in range(sub.queue.qsize())]
        texts = {(t.get("id"), i.get("id")): i.get("text") or ""
                 for t in thread.get("turns") or [] for i in t.get("items") or []
                 if i.get("type") == "agentMessage"}
        prefixes = {}
        covered = {}
        for n, event in enumerate(events):
            if not event or event[0] != "agent_delta":
                continue
            data = event[1]
            key = (data.get("turnId"), data.get("itemId"))
            if key not in texts:
                continue
            prefix = prefixes.get(key, "") + data["delta"]
            prefixes[key] = prefix
            if texts[key].endswith(prefix):
                covered[key] = n
        for n, event in enumerate(events):
            if event and event[0] == "agent_delta":
                data = event[1]
                if n <= covered.get((data.get("turnId"), data.get("itemId")), -1):
                    continue
            sub.queue.put_nowait(event)

    async def get_thread_snapshot(self, thread_id: str, sub: _Subscriber | None = None) -> dict[str, Any]:
        if not self.allowlist.has_any_rules():
            raise BridgeError(403, "not_allowlisted", "尚未授权项目。")
        loaded_ids = await self._fetch_loaded_ids()
        if thread_id not in loaded_ids:
            cached_cwd = self._thread_meta.get(thread_id, {}).get("cwd")
            if not self.allowlist.is_allowed(thread_id, cached_cwd):
                meta = await self._read_thread_readonly(thread_id)
                if not self.allowlist.is_allowed(thread_id, meta.get("cwd")):
                    raise BridgeError(403, "not_allowlisted", "当前项目已不在授权范围。")
            return await self._build_history_snapshot(thread_id)
        if thread_id not in self._resumed_threads:
            # Confirm the directory before attaching to a loaded session.
            meta = await self._read_thread_readonly(thread_id)
            if not self.allowlist.is_allowed(thread_id, meta.get("cwd")):
                raise BridgeError(403, "not_allowlisted", "当前项目已不在授权范围。")
            self._thread_meta[thread_id] = meta
        return await self._build_live_snapshot(thread_id, loaded_ids, sub)

    def _load_bots_toml_meta(self) -> dict[str, dict[str, str]]:
        path = self.config.bots_toml
        if not path.is_file():
            return {}
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        meta: dict[str, dict[str, str]] = {}
        for section in ("bots", "squads"):
            tbl = data.get(section)
            if isinstance(tbl, dict):
                for key, val in tbl.items():
                    if isinstance(val, dict):
                        meta[str(key)] = {
                            "displayName": str(val.get("name") or key),
                            "kind": "squad" if section == "squads" else "bot",
                            "provider": str(val.get("provider") or ""),
                            "model": str(val.get("model") or ""),
                        }
        return meta

    def _discover_bots_from_disk(self) -> list[dict[str, Any]]:
        codex_home = self.config.codex_home
        cfg_path = codex_home / "config.toml"
        enabled_ids: set[str] = set()
        if cfg_path.is_file():
            try:
                cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
                plugins = cfg.get("plugins")
                if isinstance(plugins, dict):
                    for key, val in plugins.items():
                        if key.endswith("@righty") and isinstance(val, dict) and val.get("enabled"):
                            enabled_ids.add(key.removesuffix("@righty"))
            except (OSError, ValueError):
                return []

        cache_root = codex_home / "plugins" / "cache" / "righty"
        bots: list[dict[str, Any]] = []
        if cache_root.is_dir():
            for plugin_dir in sorted(cache_root.iterdir()):
                if not plugin_dir.is_dir():
                    continue
                bot_id = plugin_dir.name
                if enabled_ids and bot_id not in enabled_ids:
                    continue
                if not enabled_ids:
                    # Without config.toml enabling, don't advertise disabled plugins.
                    continue
                display_name = bot_id
                description = ""
                for ver_dir in sorted(plugin_dir.iterdir(), reverse=True):
                    manifest = ver_dir / ".codex-plugin" / "plugin.json"
                    if manifest.is_file():
                        try:
                            info = json.loads(manifest.read_text(encoding="utf-8"))
                            iface = info.get("interface") or {}
                            display_name = str(
                                iface.get("displayName") or info.get("name") or bot_id
                            )
                            description = str(
                                iface.get("shortDescription") or info.get("description") or ""
                            )
                        except (OSError, ValueError, AttributeError):
                            continue
                        break
                bots.append(
                    {
                        "id": bot_id,
                        "displayName": display_name,
                        "description": description,
                        "pluginUri": f"plugin://{bot_id}@righty",
                        "serverName": f"righty-{bot_id}",
                        "enabled": True,
                    }
                )
        return bots

    async def list_bots(
        self,
        thread_id: str | None = None,
        *,
        _mcp_override: dict[str, list[str]] | None = None,
    ) -> list[dict[str, Any]]:
        bots_by_id: dict[str, dict[str, Any]] = {}
        found_catalog = False
        try:
            if not self._catalog or time.monotonic() >= self._catalog[0]:
                result = await self._rpc_call("plugin/installed", {}, timeout=1.8)
                self._catalog = (time.monotonic() + 10, result)
            res = self._catalog[1]
            marketplaces = res.get("marketplaces") if isinstance(res, dict) else []
            for mp in marketplaces or []:
                if not isinstance(mp, dict) or mp.get("name") != "righty":
                    continue
                found_catalog = True
                for entry in mp.get("plugins") or []:
                    if (
                        not isinstance(entry, dict)
                        or not entry.get("enabled")
                        or entry.get("installed") is False
                    ):
                        continue
                    bot_id = str(entry.get("name") or "")
                    if not bot_id:
                        continue
                    iface = entry.get("interface") or {}
                    bots_by_id[bot_id] = {
                        "id": bot_id,
                        "displayName": str(iface.get("displayName") or bot_id),
                        "description": str(
                            iface.get("shortDescription") or entry.get("description") or ""
                        ),
                        "pluginUri": f"plugin://{bot_id}@righty",
                        "serverName": f"righty-{bot_id}",
                        "enabled": True,
                    }
        except BridgeError:
            pass
        # Some local installs have cache + config but no marketplace catalog.
        if not found_catalog:
            for item in self._discover_bots_from_disk():
                bots_by_id[item["id"]] = item

        toml_meta = self._load_bots_toml_meta()
        mcp_status = _mcp_override
        if mcp_status is None and thread_id and thread_id in self._resumed_threads:
            mcp_status = await self._fetch_righty_mcp_status(thread_id)

        bots: list[dict[str, Any]] = []
        for bot_id in sorted(bots_by_id):
            entry = dict(bots_by_id[bot_id])
            extra = toml_meta.get(bot_id)
            if extra:
                entry.setdefault("kind", extra["kind"])
                entry["provider"] = extra.get("provider") or None
                entry["model"] = extra.get("model") or None
            else:
                entry.setdefault("kind", "bot")
                entry["provider"] = None
                entry["model"] = None
            if mcp_status is not None:
                tools = mcp_status.get(bot_id, [])
                entry["mcpReady"] = bool(tools)
                entry["tools"] = tools
            else:
                entry["mcpReady"] = None
                entry["tools"] = []
            bots.append(entry)
        return bots

    async def list_models(self, thread_id: str | None, *, require_loaded: bool = False) -> list[dict[str, Any]]:
        thread = {}
        if thread_id:
            thread, _ = await self._ensure_thread_allowed(thread_id, require_loaded=require_loaded)
        elif not self.allowlist.snapshot()["cwds"]:
            raise BridgeError(403, "no_project", "尚未授权可新建会话的项目。")
        params = {"limit": 100}
        if thread.get("modelProvider"):
            params["modelProvider"] = thread["modelProvider"]
        result = await self._rpc_call("model/list", params, timeout=6.0)
        models = []
        for row in result.get("data", []):
            if row.get("hidden") or not row.get("model"):
                continue
            models.append({
                "id": row["model"],
                "name": row.get("displayName") or row["model"],
                "efforts": [e["reasoningEffort"] for e in row.get("supportedReasoningEfforts", [])],
                "defaultEffort": row.get("defaultReasoningEffort"),
                "tiers": [{"id": t["id"], "name": t["name"]} for t in row.get("serviceTiers", [])],
                "default": bool(row.get("isDefault")),
            })
        return models

    def _remember_settings(self, thread_id: str, settings: dict[str, Any]) -> dict[str, Any]:
        public = {k: settings.get(k) for k in ("model", "effort", "serviceTier")}
        self._settings[thread_id] = public
        self._broadcast(thread_id, "settings_updated", public)
        return public

    async def _model_options(self, thread_id: str | None, body: dict[str, Any]) -> dict[str, Any]:
        models = await self.list_models(thread_id, require_loaded=True)
        model = next((m for m in models if m["id"] == body.get("model")), None)
        effort, tier = body.get("effort"), body.get("serviceTier")
        if (not model or effort not in (model["efforts"] or [None])
                or tier not in [None, *(t["id"] for t in model["tiers"])]):
            raise BridgeError(400, "invalid_model_settings", "当前模型或选项不可用，请重新选择。")
        # Never forward arbitrary thread settings such as sandbox, cwd or approvals.
        return {"model": model["id"], "effort": effort, "serviceTier": tier}

    async def update_model(self, thread_id: str, body: dict[str, Any]) -> dict[str, Any]:
        settings = await self._model_options(thread_id, body)
        await self._rpc_call("thread/settings/update", {"threadId": thread_id, **settings})
        return self._remember_settings(thread_id, settings)

    async def _resolve_bot(self, bot_id: str | None) -> dict[str, Any] | None:
        if not bot_id:
            return None
        clean = bot_id.strip()
        if not clean:
            return None
        bots = await self.list_bots()
        for b in bots:
            if b["id"] == clean:
                return b
        raise BridgeError(400, "unknown_bot", f"未找到已启用的 Righty Bot：{clean}")

    async def steer(
        self,
        thread_id: str,
        text: str,
        expected_turn_id: str,
        client_message_id: str | None = None,
        bot_id: str | None = None,
        files: list[Path] | None = None,
    ) -> dict[str, Any]:
        if bot_id:
            raise BridgeError(
                400,
                "bot_requires_new_turn_or_queue",
                "引用机器人时无法插话，请直接发送。",
            )
        if not expected_turn_id or not expected_turn_id.strip():
            raise BridgeError(400, "missing_expected_turn_id", "立即补充必须携带当前轮次 ID。")

        await self._ensure_thread_allowed(thread_id, require_loaded=True)
        # Ensure we are joined on this connection epoch.
        if thread_id not in self._resumed_threads:
            snap = await self._build_live_snapshot(thread_id)
            current_turn = snap.get("activeTurnId")
        else:
            current_turn = self._active_turn_ids.get(thread_id)

        if current_turn != expected_turn_id:
            raise BridgeError(
                409,
                "stale_turn",
                "当前轮次已变化，请确认是否改为开启新轮。",
                extra={"currentTurnId": current_turn},
            )

        try:
            user_input = build_user_input(text, None, files)
        except ValueError as exc:
            raise BridgeError(400, "invalid_input", str(exc)) from exc

        params: dict[str, Any] = {
            "threadId": thread_id,
            "input": user_input,
            "expectedTurnId": expected_turn_id,
        }
        if client_message_id:
            params["clientUserMessageId"] = client_message_id

        try:
            res = await self._rpc_call("turn/steer", params)
        except BridgeError as exc:
            if exc.code == "codex_rpc_error" and _is_stale_turn_error(exc.message):
                raise BridgeError(
                    409,
                    "stale_turn",
                    "当前轮次已结束或已切换，请确认是否改为开启新轮。",
                    extra={"currentTurnId": self._active_turn_ids.get(thread_id)},
                ) from exc
            raise
        return {
            "ok": True,
            "turnId": res.get("turnId") if isinstance(res, dict) else expected_turn_id,
        }

    async def continue_thread(
        self, thread_id: str, text: str, client_message_id: str | None = None,
        bot_id: str | None = None, files: list[Path] | None = None,
        *, settings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Only an explicit send may reopen idle history. Never request a handoff."""
        async with self._send_locks.setdefault(thread_id, asyncio.Lock()):
            if not text.strip() and not files:
                raise BridgeError(400, "invalid_input", "消息内容不能为空。")
            _, loaded = await self._ensure_thread_allowed(thread_id)
            if thread_id not in loaded:
                try:
                    # Let Codex acquire its own writer lock. A different server may
                    # still own it even when thread/read reports an interrupted turn.
                    result = await self._rpc_call("thread/resume", {"threadId": thread_id})
                except BridgeError as exc:
                    if exc.code != "codex_rpc_error" or "active writer" not in exc.message.lower():
                        raise
                    queued = await self.enqueue(thread_id, text, client_message_id, bot_id, files)
                    return {**queued, "disposition": "desktop"}
                thread = result.get("thread") or {}
                if thread.get("id") != thread_id or not self.allowlist.is_allowed(thread_id, thread.get("cwd")):
                    raise BridgeError(403, "project_changed", "会话归属已变化，未发送消息。")
                self._thread_meta[thread_id] = {k: v for k, v in thread.items() if k != "turns"}
                self._resumed_threads.add(thread_id)
                self._active_turn_ids[thread_id] = _extract_active_turn_id(thread)
                self._settings[thread_id] = {
                    "model": result.get("model"), "effort": result.get("reasoningEffort"),
                    "serviceTier": result.get("serviceTier"),
                }
            try:
                sent = await self._start_turn_locked(thread_id, text, client_message_id, bot_id, files, settings=settings)
            except BridgeError as exc:
                if exc.code != "turn_active":
                    raise
                queued = await self.enqueue(thread_id, text, client_message_id, bot_id, files)
                return {**queued, "disposition": "busy"}
            return {**sent, "disposition": "started"}

    async def start_turn(
        self,
        thread_id: str,
        text: str,
        client_message_id: str | None = None,
        bot_id: str | None = None,
        files: list[Path] | None = None,
    ) -> dict[str, Any]:
        async with self._send_locks.setdefault(thread_id, asyncio.Lock()):
            return await self._start_turn_locked(thread_id, text, client_message_id, bot_id, files)

    async def _start_turn_locked(
        self, thread_id: str, text: str, client_message_id: str | None,
        bot_id: str | None, files: list[Path] | None, *, settings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        await self._ensure_thread_allowed(thread_id, require_loaded=True)
        if thread_id not in self._resumed_threads:
            snap = await self._build_live_snapshot(thread_id)
            active_turn = snap.get("activeTurnId")
        else:
            active_turn = self._active_turn_ids.get(thread_id)

        if active_turn:
            raise BridgeError(
                409,
                "turn_active",
                "当前正在回复，请重新发送或插话。",
                extra={"currentTurnId": active_turn},
            )

        bot = await self._resolve_bot(bot_id)
        try:
            user_input = build_user_input(text, bot, files)
        except ValueError as exc:
            raise BridgeError(400, "invalid_input", str(exc)) from exc

        params: dict[str, Any] = {
            "threadId": thread_id,
            "input": user_input,
        }
        if client_message_id:
            params["clientUserMessageId"] = client_message_id

        if settings is not None:
            # Only apply a phone selection after Codex has granted the writer lock.
            await self.update_model(thread_id, settings)
        res = await self._rpc_call("turn/start", params)
        turn = (
            res.get("turn") if isinstance(res, dict) and isinstance(res.get("turn"), dict) else {}
        )
        turn_id = str(turn.get("id") or "") or None
        if turn_id:
            self._active_turn_ids[thread_id] = turn_id
        return {
            "ok": True,
            "turn": normalize_turn(turn),
            "bot": bot["id"] if bot else None,
        }

    async def enqueue(
        self,
        thread_id: str,
        text: str,
        client_message_id: str | None = None,
        bot_id: str | None = None,
        files: list[Path] | None = None,
    ) -> dict[str, Any]:
        await self._ensure_thread_allowed(thread_id, require_loaded=False)
        bot = await self._resolve_bot(bot_id)
        try:
            user_input = build_user_input(text, bot, files)
        except ValueError as exc:
            raise BridgeError(400, "invalid_input", str(exc)) from exc

        cid = (client_message_id or str(uuid.uuid4())).strip()
        # Coordinate the check and insertion across concurrent requests.
        async with self._queue_locks.setdefault(thread_id, asyncio.Lock()):
            return await self._add_to_queue(thread_id, user_input, cid)

    async def _add_to_queue(
        self, thread_id: str, user_input: list[dict[str, Any]], cid: str
    ) -> dict[str, Any]:
        existing = await self._fetch_queue(thread_id, required=True)
        for item in existing:
            if item.get("clientUserMessageId") == cid:
                return {
                    "ok": True,
                    "duplicate": True,
                    "queuedSubmission": item,
                    "queue": existing,
                }

        res = await self._rpc_call(
            "thread/queue/add",
            {
                "threadId": thread_id,
                "input": user_input,
                "clientUserMessageId": cid,
            },
        )
        raw_sub = res.get("queuedSubmission") if isinstance(res, dict) else {}
        queued = normalize_queued_submission(raw_sub if isinstance(raw_sub, dict) else {})
        queue = await self._fetch_queue(thread_id)
        self._broadcast(thread_id, "queue_updated", {"threadId": thread_id, "queue": queue})
        return {
            "ok": True,
            "duplicate": False,
            "queuedSubmission": queued,
            "queue": queue,
        }

    async def _queue_result(self, thread_id: str) -> dict[str, Any]:
        queue = await self._fetch_queue(thread_id, required=True)
        self._broadcast(thread_id, "queue_updated", {"threadId": thread_id, "queue": queue})
        return {"ok": True, "queue": queue}

    async def change_queued(
        self, thread_id: str, submission_id: str, revision: str, *,
        text: str | None = None, expected_turn_id: str | None = None,
    ) -> dict[str, Any]:
        """Use only server-held inputs. Never take attachment paths from the phone."""
        steering = expected_turn_id is not None
        async with self._queue_locks.setdefault(thread_id, asyncio.Lock()):
            await self._ensure_thread_allowed(thread_id, require_loaded=steering)
            if steering:
                if thread_id not in self._resumed_threads or not self._active_turn_ids.get(thread_id):
                    await self._build_live_snapshot(thread_id)
                if not expected_turn_id or self._active_turn_ids.get(thread_id) != expected_turn_id:
                    raise BridgeError(409, "stale_turn", "当前轮次已变化，未插话。")
            result = await self._rpc_call("thread/queue/list", {"threadId": thread_id})
            sub = next((s for s in result.get("data", []) if s.get("id") == submission_id), None)
            entry = normalize_queued_submission(sub) if sub else None
            if not entry or entry["revision"] != revision or not sub.get("input"):
                raise BridgeError(409, "queue_changed", "排队消息已变化，请重新确认。")
            if steering and any(m["isRighty"] for m in entry["mentions"]):
                raise BridgeError(400, "bot_requires_new_turn_or_queue", "引用机器人时无法插话，请直接发送。")
            target = {"threadId": thread_id, "queuedSubmissionId": submission_id}
            inputs = sub["input"]
            if not steering:
                parts = queue_text_parts(inputs)
                if not parts or not isinstance(text, str) or not text.strip():
                    raise BridgeError(400, "invalid_edit", "请填写可编辑的消息正文。")
                body = parts[0] + text.strip() + parts[2]
                updated = [{**entry, "text": body} if entry["type"] == "text" else entry
                           for entry in inputs]
                await self._rpc_call("thread/queue/update", {**target, "input": updated})
                return await self._queue_result(thread_id)

            # Other clients may omit the client ID. Prepare a complete payload
            # before taking the item, including a stable ID for possible requeue.
            payload = {
                "threadId": thread_id,
                "clientUserMessageId": entry["clientUserMessageId"].strip() or str(uuid.uuid4()),
                "input": inputs,
            }
            if sub.get("responsesapiClientMetadata"):
                payload["responsesapiClientMetadata"] = sub["responsesapiClientMetadata"]
            # queue/start only starts an idle turn. Claim this item before steering
            # to avoid a second delivery when the owner drains the queue concurrently.
            if (await self._rpc_call("thread/queue/delete", target)).get("deleted") is not True:
                raise BridgeError(409, "queue_changed", "消息已离开队列，未重复发送。")
            try:
                await self._rpc_call("turn/steer", {**payload, "expectedTurnId": expected_turn_id})
            except BridgeError as exc:
                if exc.code != "codex_rpc_error" or "RPC timeout" in exc.message:
                    # Transport failure can mean the server already accepted the steer.
                    raise BridgeError(503, "steer_unknown", "插话结果未确认，请先核对会话。") from exc
                try:
                    await self._rpc_call("thread/queue/add", payload)
                except BridgeError as restore:
                    raise BridgeError(503, "steer_unknown", "恢复排队未确认，请先核对会话。") from restore
                raise BridgeError(409, "steer_requeued", "当前回复未接收插话，已重新提交到队列。") from exc
            return await self._queue_result(thread_id)

    async def withdraw_queued(self, thread_id: str, submission_id: str) -> dict[str, Any]:
        async with self._queue_locks.setdefault(thread_id, asyncio.Lock()):
            return await self._withdraw_queued(thread_id, submission_id)

    async def _withdraw_queued(self, thread_id: str, submission_id: str) -> dict[str, Any]:
        if not submission_id or not submission_id.strip():
            raise BridgeError(400, "invalid_submission_id", "缺少排队消息 ID。")
        await self._ensure_thread_allowed(thread_id, require_loaded=False)
        result = await self._rpc_call(
            "thread/queue/delete",
            {"threadId": thread_id, "queuedSubmissionId": submission_id},
        )
        if result.get("deleted") is not True:
            raise BridgeError(409, "queue_changed", "消息已离开队列，无法撤回。请刷新会话确认。")
        return await self._queue_result(thread_id)

    async def interrupt_turn(
        self, thread_id: str, expected_turn_id: str | None = None
    ) -> dict[str, Any]:
        await self._ensure_thread_allowed(thread_id, require_loaded=True)
        if thread_id not in self._resumed_threads or not self._active_turn_ids.get(thread_id):
            await self._build_live_snapshot(thread_id)
        active = self._active_turn_ids.get(thread_id)
        if not active:
            raise BridgeError(409, "no_active_turn", "当前没有正在执行的轮次。")
        if not expected_turn_id or expected_turn_id != active:
            raise BridgeError(
                409,
                "stale_turn",
                "当前轮次已变化，请刷新后再试。",
                extra={"currentTurnId": active},
            )
        await self._rpc_call("turn/interrupt", {"threadId": thread_id, "turnId": active})
        return {"ok": True, "turnId": active}

    @staticmethod
    def _validate_answers(questions: list[dict], answers: Any) -> list[str]:
        if not isinstance(answers, list) or len(questions) != len(answers) or not questions:
            raise BridgeError(400, "missing_answers", "请回答所有问题。")
        result = []
        for question, answer in zip(questions, answers):
            if not isinstance(answer, str) or not answer.strip() or len(answer) > 8000:
                raise BridgeError(400, "invalid_answer", "回答为空或过长。")
            if not question["other"] and not any(o["label"] == answer for o in question["options"]):
                raise BridgeError(400, "invalid_choice", "请选择有效选项。")
            result.append(answer)
        return result

    async def answer_question(self, thread_id: str, turn_id: str, item_id: str, answers: Any,
                              expected_turn_id: str | None = None) -> dict:
        """Reconstruct the desktop async reply from an authorized, current question."""
        async with self._answer_locks.setdefault(thread_id, asyncio.Lock()):
            await self._ensure_thread_allowed(thread_id)
            thread = await self._read_thread_readonly(thread_id, include_turns=True)
            if thread.get("id") != thread_id or not self.allowlist.is_allowed(thread_id, thread.get("cwd")):
                raise BridgeError(403, "not_allowlisted", "当前项目已不在授权范围。")
            key = (thread_id, item_id)
            now = time.monotonic()
            self._sent_answers = {k: expiry for k, expiry in self._sent_answers.items() if expiry > now}
            questions = []
            answered = key in self._sent_answers
            for turn in thread.get("turns") or []:
                for item in turn.get("items") or []:
                    if turn.get("id") == turn_id and item.get("id") == item_id and item.get("type") == "agentMessage":
                        questions = question_list(item.get("questions"))
                    if item.get("type") == "userMessage":
                        text, _ = normalize_user_input_list(item.get("content"))
                        if item_id in reply_ids(text):
                            answered = True
            if not questions or answered:
                raise BridgeError(409, "question_closed", "问题已回答或已失效。")
            values = self._validate_answers(questions, answers)
            queued = await self._fetch_queue(thread_id, required=True)
            if any(item_id in reply_ids(entry["text"]) for entry in queued):
                raise BridgeError(409, "answer_queued", "回答已在队列中。")
            replies = [{
                "questionItemId": json.dumps(["request_user_input_async", item_id, n], separators=(",", ":")),
                "question": q["title"], "answer": values[n],
            } for n, q in enumerate(questions)]
            body = json.dumps(replies, ensure_ascii=False, separators=(",", ":")).replace("<", r"\u003c")
            message = f"<send_user_message_question_reply>\n{body}\n</send_user_message_question_reply>"
            cid = str(uuid.uuid4())
            if expected_turn_id and expected_turn_id == turn_id:
                res = await self.steer(thread_id, message, expected_turn_id, cid)
                res["disposition"] = "steered"
            else:
                res = await self.continue_thread(thread_id, message, cid)
            if res.get("disposition") in ("started", "steered"):
                # Cover the brief gap before thread/read reflects an accepted answer.
                self._sent_answers[key] = time.monotonic() + 60
            return res

    async def respond_approval(
        self,
        thread_id: str,
        request_id_str: str,
        option_id: str,
        connection_epoch: int,
        answers: Any = None,
    ) -> dict[str, Any]:
        await self._ensure_thread_allowed(thread_id, require_loaded=True)
        async with self._approval_lock:
            if not self.rpc.connected:
                raise BridgeError(
                    503, "codex_disconnected", "本地 Codex 共享服务暂未连接，请等待重连。"
                )
            if connection_epoch != self.rpc.epoch:
                raise BridgeError(
                    409,
                    "stale_connection_epoch",
                    "连接已重连，请等待服务端重放最新审批请求后再操作。",
                )
            app = self._approvals.get((thread_id, request_id_str))
            if app is None:
                raise BridgeError(
                    409,
                    "approval_not_found",
                    "该审批请求已失效或已被其他端处理。",
                )
            if app.responded:
                raise BridgeError(
                    409,
                    "approval_already_handled",
                    "该审批请求已提交处理。",
                )
            if app.connection_epoch != self.rpc.epoch:
                raise BridgeError(
                    409,
                    "stale_connection_epoch",
                    "审批请求所属连接已过期，请等待重放。",
                )
            if app.kind == "question":
                questions = app.questions or []
                values = self._validate_answers(questions, answers)
                payload = {"answers": {q["id"]: {"answers": [value]}
                                       for q, value in zip(questions, values)}}
            else:
                selected = next((o for o in app.options if o.id == option_id), None)
                if selected is None:
                    raise BridgeError(400, "invalid_approval_option", "无效的审批选项。")
                payload = selected.payload
            # Mark handled BEFORE sending so concurrent clicks never double-submit.
            app.responded = True
            raw_id = app.raw_request_id
            expected_epoch = app.connection_epoch

        try:
            await self.rpc.respond_server_request(raw_id, payload, expected_epoch=expected_epoch)
        except CodexDisconnectedError as exc:
            async with self._approval_lock:
                self._approvals.pop((thread_id, request_id_str), None)
            raise BridgeError(
                503,
                "codex_disconnected",
                "提交期间连接断开，请等待重连后确认审批状态。",
            ) from exc

        async with self._approval_lock:
            self._approvals.pop((thread_id, request_id_str), None)
        self._broadcast(
            thread_id,
            "approval_resolved",
            {"threadId": thread_id, "requestId": request_id_str, "handledByMobile": True},
        )
        return {"ok": True, "requestId": request_id_str, "optionId": option_id}
