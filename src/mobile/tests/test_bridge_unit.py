"""Bridge unit & HTTPS server tests using a fake in-memory Codex RPC client."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import ssl
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from righty_mobile.bridge import BridgeError, RightyMobileBridge
from righty_mobile.codex_rpc import (
    CodexDisconnectedError,
    CodexRpcError,
    CodexUnixRpcClient,
)
from righty_mobile.config import BridgeConfig
from righty_mobile.models import normalize_item
from righty_mobile.server import create_app
from righty_mobile.store import AllowlistStore, AuthStore
from righty_mobile.tls import ensure_tls_cert


class FakeCodexRpc:
    """In-memory mock matching CodexUnixRpcClient's contract."""

    def __init__(self) -> None:
        self.epoch = 1
        self.connected = True
        self.last_error: str | None = None
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.server_responses: list[tuple[Any, dict[str, Any], int]] = []
        self.loaded_ids: set[str] = {"t-live"}
        self.threads: dict[str, dict[str, Any]] = {
            "t-live": {
                "id": "t-live",
                "name": "实时会话",
                "preview": "正在处理",
                "cwd": "/tmp/proj-a",
                "status": {"type": "active", "activeFlags": []},
                "updatedAt": 200,
                "turns": [
                    {
                        "id": "turn-1",
                        "status": "inProgress",
                        "items": [
                            {
                                "id": "u1",
                                "type": "userMessage",
                                "content": [{"type": "text", "text": "hello live"}],
                            }
                        ],
                    }
                ],
            },
            "t-hist": {
                "id": "t-hist",
                "name": "历史会话",
                "preview": "旧会话快照",
                "cwd": "/tmp/proj-a",
                "status": {"type": "notLoaded"},
                "updatedAt": 100,
                "turns": [
                    {
                        "id": "turn-h1",
                        "status": "interrupted",
                        "items": [
                            {
                                "id": "uh1",
                                "type": "userMessage",
                                "content": [{"type": "text", "text": "old msg"}],
                            }
                        ],
                    }
                ],
            },
            "t-secret": {
                "id": "t-secret",
                "name": "未授权会话",
                "preview": "secret content",
                "cwd": "/tmp/proj-secret",
                "status": {"type": "idle"},
                "updatedAt": 300,
                "turns": [],
            },
        }
        self.queues: dict[str, list[dict[str, Any]]] = {"t-live": [], "t-hist": [], "t-secret": []}
        self.plugins = [
            {
                "name": "tasker",
                "enabled": True,
                "description": "Tasker helper",
                "interface": {"displayName": "Tasker", "shortDescription": "轻量任务"},
            }
        ]
        self.on_notification = None
        self.on_server_request = None
        self.on_connect = None
        self.on_disconnect = None

    def start(self) -> None:
        pass

    async def close(self) -> None:
        self.connected = False

    async def call(
        self, method: str, params: dict[str, Any] | None = None, timeout: float = 15.0
    ) -> Any:
        p = dict(params or {})
        self.calls.append((method, p))
        if not self.connected:
            raise CodexDisconnectedError("disconnected")

        if method == "thread/loaded/list":
            return {"data": sorted(self.loaded_ids)}
        if method == "thread/list":
            return {"data": list(self.threads.values())}
        if method == "thread/read":
            tid = p["threadId"]
            return {"thread": self.threads[tid]}
        if method == "thread/resume":
            tid = p["threadId"]
            if tid not in self.loaded_ids:
                raise CodexRpcError(-32000, "already has an active writer")
            return {"thread": self.threads[tid]}
        if method == "thread/queue/list":
            return {"data": list(self.queues.get(p["threadId"], []))}
        if method == "thread/queue/add":
            tid = p["threadId"]
            qid = f"q-{len(self.queues[tid]) + 1}"
            sub = {
                "id": qid,
                "clientUserMessageId": p["clientUserMessageId"],
                "input": p["input"],
            }
            self.queues[tid].append(sub)
            return {"queuedSubmission": sub}
        if method == "thread/queue/update":
            sub = next(q for q in self.queues[p["threadId"]] if q["id"] == p["queuedSubmissionId"])
            sub["input"] = p["input"]
            return {"queuedSubmission": sub}
        if method == "thread/queue/delete":
            tid = p["threadId"]
            sid = p["queuedSubmissionId"]
            before = len(self.queues[tid])
            self.queues[tid] = [q for q in self.queues[tid] if q["id"] != sid]
            return {"deleted": len(self.queues[tid]) < before}
        if method == "model/list":
            return {"data": [{"model": "lab", "displayName": "Lab", "defaultReasoningEffort": "high",
                              "supportedReasoningEfforts": [{"reasoningEffort": "high"}],
                              "serviceTiers": [{"id": "priority", "name": "Fast"}]},
                             {"model": "hidden", "hidden": True}]}
        if method == "thread/settings/update":
            return {}
        if method == "plugin/installed":
            return {"marketplaces": [{"name": "righty", "plugins": self.plugins}]}
        if method == "mcpServerStatus/list":
            return {
                "data": [
                    {
                        "name": "righty-tasker",
                        "tools": {"run_tasker": {"name": "run_tasker"}},
                    }
                ]
            }
        if method == "turn/steer":
            tid = p["threadId"]
            t = self.threads[tid]
            active = t["turns"][-1]["id"] if t["status"]["type"] == "active" else None
            if p.get("expectedTurnId") != active:
                raise CodexRpcError(-32000, f"expected active turn id {active}")
            return {"turnId": active}
        if method == "turn/start":
            tid = p["threadId"]
            new_turn = {"id": "turn-new", "status": "inProgress", "items": []}
            self.threads[tid]["status"] = {"type": "active", "activeFlags": []}
            self.threads[tid]["turns"].append(new_turn)
            return {"turn": new_turn}
        if method == "turn/interrupt":
            return {}
        raise CodexRpcError(-32601, f"Unhandled mock method: {method}")

    async def respond_server_request(
        self, request_id: Any, result: dict[str, Any], expected_epoch: int
    ) -> None:
        if not self.connected or expected_epoch != self.epoch:
            raise CodexDisconnectedError("stale epoch")
        await asyncio.sleep(0.02)
        self.server_responses.append((request_id, result, expected_epoch))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(self.format(record))


class TestBridgeAndHttpsServer(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_after_creating_thread_reuses_allocated_id(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            allow = AllowlistStore(root / "allowlist.json")
            allow.add_cwd(str(root))
            rpc = FakeCodexRpc()
            bridge = RightyMobileBridge(BridgeConfig(state_dir=root, codex_home=root),
                                        AuthStore(root / "auth.json"), allow, rpc=rpc)
            creates = []
            old_call = rpc.call

            async def slow(method, params, timeout=15):
                if method == "thread/start":
                    creates.append(method)
                    rpc.threads["new"] = {"cwd": str(root), "id": "new", "turns": []}
                    return {"thread": rpc.threads["new"]}
                if method == "turn/start":
                    creates.append(method)
                    raise CodexRpcError(None, "RPC timeout calling turn/start")
                return await old_call(method, params, timeout)

            rpc.call = slow
            target = (await bridge.list_threads(project_view=True))["projects"][0]["id"]
            body = {"targetId": target, "text": "text", "clientUserMessageId": "request"}
            expected = {"status": "unconfirmed", "threadId": "new"}
            self.assertEqual(await bridge.create_thread("phone", body), expected)
            self.assertEqual(bridge.creation_status("phone", "request"), expected)
            self.assertEqual(await bridge.create_thread("phone", body), expected)
            self.assertEqual(creates, ["thread/start", "turn/start"])

    async def test_command_progress_reopen_and_interruption(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            allow = AllowlistStore(root / "allowlist.json")
            allow.add_cwd("/tmp/proj-a")
            rpc = FakeCodexRpc()
            bridge = RightyMobileBridge(BridgeConfig(state_dir=root), AuthStore(root / "auth.json"),
                                        allow, rpc=rpc)
            sub = bridge.subscribe("t-live", "phone")
            await bridge.get_thread_snapshot("t-live")
            data = {"threadId": "t-live", "turnId": "turn-1", "itemId": "cmd"}
            await bridge._on_notification("item/started", {**data, "item": {
                "type": "commandExecution", "id": "cmd", "command": "echo test"}})
            self.assertEqual(sub.queue.get_nowait()[0], "item_started")
            for index in range(400):
                await bridge._on_notification("item/commandExecution/outputDelta", {
                    **data, "delta": f"test \x1b[32m{index}\x1b[0m\n"})
            await asyncio.sleep(0.2)
            self.assertEqual(sub.queue.qsize(), 2)
            self.assertEqual(sub.queue.get_nowait()[0], "command_output")
            preview = sub.queue.get_nowait()[1]["outputPreview"]
            self.assertLessEqual(len(preview), 1200)
            self.assertNotIn("\x1b", preview)
            self.assertTrue(preview.endswith("test 399\n"))
            snap = await bridge.get_thread_snapshot("t-live")
            command = snap["turns"][-1]["items"][-1]
            self.assertEqual(command["outputPreview"], preview)
            self.assertGreaterEqual(command["elapsedMs"], 150)
            await bridge._on_notification("turn/completed", {**data, "turn": {
                "id": "turn-1", "status": "interrupted"}})
            await bridge._on_notification("item/commandExecution/outputDelta", {**data, "delta": "late"})
            self.assertFalse(bridge._commands)
            self.assertEqual(sub.queue.get_nowait()[0], "turn_completed")
            self.assertTrue(sub.queue.empty())

    async def test_stream_overlap_and_turn_order(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            allow = AllowlistStore(root / "allowlist.json")
            allow.add_cwd("/tmp/proj-a")
            rpc = FakeCodexRpc()
            bridge = RightyMobileBridge(BridgeConfig(state_dir=root), AuthStore(root / "auth.json"),
                                        allow, rpc=rpc)
            sub = bridge.subscribe("t-live", "phone")
            for text in ("Hello", " world", "!"):
                sub.queue.put_nowait(("agent_delta", {"itemId": "a", "turnId": "t", "delta": text}))
            sub.queue.put_nowait(("approval_requested", {}))
            bridge._reconcile_deltas(sub, {"turns": [{"id": "t", "items": [
                {"type": "agentMessage", "id": "a", "text": "Hello world"}]}]})
            self.assertEqual(sub.queue.get_nowait()[1]["delta"], "!")
            self.assertEqual(sub.queue.get_nowait()[0], "approval_requested")
            self.assertTrue(sub.queue.empty())
            rpc.threads["t-hist"]["turns"] = []
            old_call = rpc.call

            async def pages(method, params, timeout=15):
                if method == "thread/turns/list":
                    self.assertEqual(params["itemsView"], "full")
                    self.assertEqual(params["sortDirection"], "desc")
                    return {"data": [{"id": "last"}, {"id": "first"}]}
                return await old_call(method, params, timeout)

            rpc.call = pages
            snap = await bridge.get_thread_snapshot("t-hist")
            self.assertEqual([t["id"] for t in snap["turns"]], ["first", "last"])
            self.assertTrue((await bridge.interrupt_turn("t-live", "turn-1"))["ok"])
            await bridge._on_disconnect(rpc.epoch, "test")
            self.assertFalse(bridge._active_turn_ids)

    async def test_shared_queue_from_other_clients_and_rejoin(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            allow = AllowlistStore(root / "allowlist.json")
            allow.add_cwd("/tmp/proj-a")
            rpc = FakeCodexRpc()
            bridge = RightyMobileBridge(BridgeConfig(state_dir=root), AuthStore(root / "auth.json"),
                                        allow, rpc=rpc)
            tid = "t-live"
            await bridge.get_thread_snapshot(tid)
            await bridge._on_notification("thread/status/changed", {
                "threadId": tid, "status": {"type": "notLoaded"},
            })
            self.assertNotIn(tid, bridge._resumed_threads)
            await bridge.get_thread_snapshot(tid)
            self.assertEqual(sum(m == "thread/resume" for m, _ in rpc.calls), 2)
            bridge._active_turn_ids[tid] = None
            rpc.queues[tid].append({"id": "other", "input": [{"type": "text", "text": "from Mac"}]})
            entry, = await bridge._fetch_queue(tid)
            result = await bridge.change_queued(tid, entry["id"], entry["revision"], expected_turn_id="turn-1")
            self.assertEqual(result["queue"], [])
            payload, = [p for m, p in rpc.calls if m == "turn/steer"]
            self.assertTrue(payload["clientUserMessageId"])
            self.assertEqual(payload["input"][0]["text"], "from Mac")

            bot = (await bridge.enqueue(tid, "test", "bot-id", bot_id="tasker"))["queuedSubmission"]
            with self.assertRaises(BridgeError) as exc:
                await bridge.change_queued(tid, bot["id"], bot["revision"], expected_turn_id="turn-1")
            self.assertEqual(exc.exception.code, "bot_requires_new_turn_or_queue")
            self.assertEqual(await bridge._fetch_queue(tid), [bot])
            self.assertEqual(sum(m == "thread/queue/delete" for m, _ in rpc.calls), 1)

    async def test_pending_edit_and_steer_races(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            allow = AllowlistStore(root / "allowlist.json")
            allow.add_cwd("/tmp/proj-a")
            rpc = FakeCodexRpc()
            bridge = RightyMobileBridge(BridgeConfig(state_dir=root), AuthStore(root / "auth.json"),
                                        allow, rpc=rpc)
            tid = "t-live"
            bridge._resumed_threads.add(tid)
            bridge._active_turn_ids[tid] = "turn-1"
            upload = root / "uploads/aa-bb" / ("a" * 32) / "doc.txt"
            upload.parent.mkdir(parents=True)
            upload.write_text("test")
            msg = await bridge.enqueue(tid, "old", "fixed-id", files=[upload])
            item = msg["queuedSubmission"]
            self.assertEqual(item["editText"], "old")
            self.assertNotIn(str(upload), str(item))
            saved = await bridge.change_queued(tid, item["id"], item["revision"], text="new")
            self.assertIn(str(upload), rpc.queues[tid][0]["input"][0]["text"])
            rev = saved["queue"][0]["revision"]
            with self.assertRaises(BridgeError) as exc:
                await bridge.change_queued(tid, item["id"], rev, expected_turn_id="stale")
            self.assertEqual(exc.exception.code, "stale_turn")
            self.assertEqual(len(rpc.queues[tid]), 1)
            original = rpc.call
            mode = "stale"

            async def race(method, params=None, timeout=15):
                if method == "turn/steer":
                    self.assertEqual(params["clientUserMessageId"], "fixed-id")
                    self.assertIn("new", params["input"][0]["text"])
                    if mode == "timeout":
                        raise CodexRpcError(None, "RPC timeout calling turn/steer")
                    raise CodexRpcError(-32000, "no active turn")
                return await original(method, params, timeout)

            rpc.call = race
            with self.assertRaises(BridgeError) as exc:
                await bridge.change_queued(tid, item["id"], rev, expected_turn_id="turn-1")
            self.assertEqual(exc.exception.code, "steer_requeued")
            self.assertEqual(len(rpc.queues[tid]), 1)
            mode = "timeout"
            with self.assertRaises(BridgeError) as exc:
                await bridge.change_queued(tid, rpc.queues[tid][0]["id"], rev, expected_turn_id="turn-1")
            self.assertEqual(exc.exception.code, "steer_unknown")
            self.assertFalse(rpc.queues[tid])

    async def test_live_and_history_sends_serialize_only_the_same_thread(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            allow = AllowlistStore(root / "allowlist.json")
            allow.add_cwd("/tmp/proj-a")
            rpc = FakeCodexRpc()
            bridge = RightyMobileBridge(BridgeConfig(state_dir=root), AuthStore(root / "auth.json"),
                                        allow, rpc=rpc)
            bridge._resumed_threads.update(("t-live", "t-hist"))
            rpc.loaded_ids.add("t-hist")
            rpc.threads["t-live"]["status"] = {"type": "idle"}
            original = rpc.call
            pending, release = asyncio.Event(), asyncio.Event()

            async def hold(method, params, timeout=15):
                if method == "turn/start" and params["threadId"] == "t-live":
                    pending.set()
                    await release.wait()
                return await original(method, params, timeout)

            rpc.call = hold
            first = asyncio.create_task(bridge.start_turn("t-live", "one", "id1"))
            await asyncio.wait_for(pending.wait(), 2)
            second = asyncio.create_task(bridge.continue_thread("t-live", "two", "id2"))
            try:
                other = await asyncio.wait_for(bridge.start_turn("t-hist", "other", "id3"), 2)
                self.assertTrue(other["ok"])
                self.assertFalse(second.done())
            finally:
                release.set()
            self.assertTrue((await first)["ok"])
            self.assertEqual((await asyncio.wait_for(second, 2))["disposition"], "busy")
            starts = [p["threadId"] for method, p in rpc.calls if method == "turn/start"]
            self.assertEqual(starts, ["t-hist", "t-live"])

    async def test_async_question_answers_and_blocking_input(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            allow = AllowlistStore(root / "allowlist.json")
            allow.add_cwd("/tmp/proj-a")
            rpc = FakeCodexRpc()
            bridge = RightyMobileBridge(BridgeConfig(state_dir=root), AuthStore(root / "auth.json"),
                                        allow, rpc=rpc)
            ask = {"type": "agentMessage", "delivery": "async", "id": "call_42",
                   "questions": [{"title": "选择颜色", "options": ["蓝", "绿"]}, {"title": "备注"}],
                   "text": "选择颜色\n- 蓝\n- 绿"}
            self.assertNotIn("questions", normalize_item({**ask, "questions": None}))
            rpc.threads["t-hist"]["turns"][0]["items"].append(ask)
            snap = await bridge.get_thread_snapshot("t-hist")
            question = snap["turns"][0]["items"][-1]
            self.assertEqual(question["questions"][0]["options"][1]["label"], "绿")
            args = ("t-hist", "turn-h1", "call_42", ["绿", "<sample>"])
            with self.assertRaises(BridgeError):
                await bridge.answer_question(*args[:3], ["绿"])
            with self.assertRaises(BridgeError):
                await bridge.answer_question("t-secret", *args[1:])
            self.assertEqual((await bridge.answer_question(*args))["disposition"], "desktop")
            with self.assertRaises(BridgeError) as exc:
                await bridge.answer_question(*args)
            self.assertEqual(exc.exception.code, "answer_queued")
            self.assertEqual(len(rpc.queues["t-hist"]), 1)
            inputs = rpc.queues["t-hist"].pop()["input"]
            reply = json.loads(inputs[0]["text"].splitlines()[1])
            self.assertEqual(json.loads(reply[1]["questionItemId"]), ["request_user_input_async", "call_42", 1])
            self.assertEqual(reply[1]["answer"], "<sample>")
            rpc.threads["t-hist"]["turns"][0]["items"].append({"type":"userMessage","content":inputs})
            snap = await bridge.get_thread_snapshot("t-hist")
            self.assertTrue(snap["turns"][0]["items"][-2]["answered"])
            with self.assertRaises(BridgeError):
                await bridge.answer_question(*args)
            rpc.threads["t-live"]["turns"][0]["items"].append(ask)
            await bridge.get_thread_snapshot("t-live")
            live = await bridge.answer_question("t-live", "turn-1", "call_42", ["蓝", "OK"], "turn-1")
            self.assertEqual(live["disposition"], "steered")
            self.assertEqual(rpc.calls[-1][0], "turn/steer")
            await bridge._on_server_request(101, "item/tool/requestUserInput", {
                "threadId": "t-live", "turnId": "turn-1", "itemId": "item",
                "questions": [{"id": "color", "question": "颜色", "options": [{"label": "蓝"}]}],
            }, rpc.epoch)
            pending = (await bridge.get_thread_snapshot("t-live"))["approvals"][0]
            self.assertEqual(pending["kind"], "question")
            request = ("t-live", pending["requestId"], "", rpc.epoch)
            with self.assertRaises(BridgeError):
                await bridge.respond_approval(*request, ["其他"])
            with self.assertRaises(BridgeError):
                await bridge.respond_approval(*request[:-1], 0, ["蓝"])
            await bridge.respond_approval(*request, ["蓝"])
            with self.assertRaises(BridgeError):
                await bridge.respond_approval(*request, ["蓝"])
            self.assertEqual(rpc.server_responses, [(101, {"answers": {"color": {"answers": ["蓝"]}}}, rpc.epoch)])

    async def test_home_activity_after_bridge_restart_with_single_thread_grant(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            allow = AllowlistStore(root / "allowlist.json")
            allow.add_thread("t-live")
            rpc = FakeCodexRpc()
            rpc.loaded_ids.add("t-secret")
            bridge = RightyMobileBridge(BridgeConfig(state_dir=root, codex_home=root),
                                        AuthStore(root / "auth.json"), allow, rpc=rpc)
            # An already-open phone polls activity without requesting the list again.
            self.assertEqual(await bridge.thread_activity(), {
                "activity": {"t-live": "running"}, "liveThreadIds": ["t-live"],
            })
            self.assertEqual([p["threadId"] for m, p in rpc.calls if m == "thread/read"], ["t-live"])
            self.assertFalse(any(m == "thread/resume" or p.get("includeTurns") for m, p in rpc.calls))

    async def test_home_activity_shared_and_desktop(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "sessions").mkdir()
            path = root / "sessions" / "rollout-test-t-hist.jsonl"
            allow = AllowlistStore(root / "allowlist.json")
            allow.add_cwd("/tmp/proj-a")
            allow.add_thread("t-hist")
            rpc = FakeCodexRpc()
            rpc.threads["t-hist"].update(path=str(path), updatedAt=time.time())
            rpc.threads["t-secret"]["status"] = {"type": "active"}
            bridge = RightyMobileBridge(BridgeConfig(state_dir=root, codex_home=root),
                                        AuthStore(root / "auth.json"), allow, rpc=rpc)

            def event(kind):
                with path.open("a") as f:
                    f.write(json.dumps({"timestamp": datetime.now(UTC).isoformat(), "type": "event_msg",
                                        "payload": {"type": kind, "turn_id": "desktop"}}) + "\n")

            event("task_started")
            result = await bridge.list_threads(project_view=True)
            states = {"t-live": "running", "t-hist": "running"}
            self.assertEqual({t["id"]: t["activity"] for t in result["threads"]}, states)
            self.assertEqual(await bridge.thread_activity(), {"activity": states, "liveThreadIds": ["t-live"]})
            self.assertEqual(next(t["mode"] for t in result["threads"] if t["id"] == "t-hist"), "history")
            reader = bridge._desktop_activity.readers["t-hist"]
            event("task_complete")
            rpc.threads["t-live"]["status"]["activeFlags"] = ["waitingOnApproval"]
            self.assertEqual((await bridge.thread_activity())["activity"], {"t-live": "approval"})
            self.assertIs(bridge._desktop_activity.readers["t-hist"], reader)
            self.assertEqual(reader.offset, path.stat().st_size)
            rpc.threads["t-live"]["status"]["activeFlags"] = ["waitingOnUserInput"]
            self.assertEqual((await bridge.thread_activity())["activity"], {"t-live": "input"})
            rpc.threads["t-live"]["status"] = {"type": "idle"}
            self.assertEqual(await bridge.thread_activity(), {"activity": {}, "liveThreadIds": ["t-live"]})
            rpc.loaded_ids.remove("t-live")
            self.assertEqual(await bridge.thread_activity(), {"activity": {}, "liveThreadIds": []})
            self.assertFalse(any(m == "thread/resume" or p.get("includeTurns") for m, p in rpc.calls))

    async def test_list_by_last_update_before_paging_and_grouping(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            allow = AllowlistStore(root / "allowlist.json")
            rpc = FakeCodexRpc()
            for name in ("Alpha", "Beta", "Zeta"):
                (root / name).mkdir()
                allow.add_cwd(str(root / name))
            rpc.threads["t-live"].update(cwd=str(root / "Alpha"), updatedAt=10, createdAt=10)
            rpc.threads["t-hist"].update(cwd=str(root / "Zeta"), updatedAt=20, createdAt=1)
            bridge = RightyMobileBridge(BridgeConfig(state_dir=root, codex_home=root),
                                        AuthStore(root / "auth.json"), allow, rpc=rpc)
            for paged in (True, False):
                result = await bridge.list_threads(project_view=paged)
                self.assertEqual([t["id"] for t in result["threads"]], ["t-hist", "t-live"])
                self.assertEqual([t["project"]["order"] for t in result["threads"]], [0, 1])
                self.assertEqual([p["name"] for p in result["projects"]], ["Zeta", "Alpha", "Beta"])
            queries = [params for m, params in rpc.calls if m == "thread/list"]
            self.assertTrue(queries)
            for params in queries:
                self.assertEqual(params["sortKey"], "updated_at")
                self.assertEqual(params["sortDirection"], "desc")

    async def test_receipts_are_private_and_never_block_or_resend(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            allow = AllowlistStore(root / "allowlist.json")
            allow.add_cwd(td)
            rpc = FakeCodexRpc()
            bridge = RightyMobileBridge(BridgeConfig(state_dir=root), AuthStore(root / "auth.json"),
                                        allow, rpc=rpc)
            key = ("device", "message")
            async with bridge._create_locks.setdefault(key, asyncio.Lock()):
                self.assertEqual(bridge.creation_status(*key), {"status": "pending"})
                self.assertEqual(bridge.creation_status("other", "message"), {"status": "unknown"})
            bridge._created[key] = "tid"
            bridge._thread_meta["tid"] = {"cwd": td}
            self.assertEqual(bridge.creation_status(*key), {"status": "accepted", "threadId": "tid"})
            self.assertEqual(bridge.creation_status("other", "message"), {"status": "unknown"})
            allow.remove_cwd(td)
            with self.assertRaises(BridgeError) as denied:
                bridge.creation_status(*key)
            self.assertEqual(denied.exception.status_code, 403)
            self.assertFalse(rpc.calls)

    async def test_queue_notification_does_not_block_the_rpc_reader(self):
        sent = asyncio.Event()
        done = asyncio.Event()

        class Socket:
            async def send(self, message):
                sent.set()

        async def changed(method, params):
            await rpc.call("thread/queue/list", params)
            done.set()

        rpc = CodexUnixRpcClient(Path("unused"), on_notification=changed)
        rpc.connected = True
        rpc._ws = Socket()
        async with asyncio.timeout(2):
            # Only the reader can deliver the response the callback awaits.
            await rpc._handle_message(
                '{"method":"thread/queue/changed","params":{"threadId":"t"}}', rpc.epoch
            )
            await sent.wait()
            await rpc._handle_message('{"id":1,"result":{"data":[]}}', rpc.epoch)
            await done.wait()

    def test_desktop_activity_and_native_pipe_failure(self):
        marker = '::browser-complete{title="Confirmed browser access unavailable"}'
        item = normalize_item({"type": "agentMessage", "text": marker})
        self.assertEqual(item["text"], "浏览器不可用")
        self.assertIn("unavailable", item["browserActivity"])
        for text in ("说明 " + marker, "    " + marker, "~~~\n" + marker + "\n~~~"):
            self.assertEqual(normalize_item({"type": "agentMessage", "text": text})["text"], text)
        user = normalize_item({"type": "userMessage", "content": [{"type": "text", "text": marker}]})
        self.assertEqual(user["text"], marker)
        failed = normalize_item({"type": "mcpToolCall", "server": "cua_repl", "status": "failed",
                                 "result": {"content": [{"text": "Sky Computer Use native pipe startup failed"},
                                                        {"text": "internal help"}]}})
        self.assertEqual(failed["failureLabel"], "电脑控制连接失败")
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["resultPreview"], "")

    def test_righty_three_stage_normalization(self) -> None:
        user_item = normalize_item(
            {
                "id": "u1",
                "type": "userMessage",
                "content": [
                    {"type": "text", "text": "[@Tasker](plugin://tasker@righty) run check"},
                    {"type": "mention", "name": "Tasker", "path": "plugin://tasker@righty"},
                ],
            }
        )
        self.assertEqual(user_item["mentions"][0]["stage"], "mentioned")

        running = normalize_item(
            {
                "id": "m1",
                "type": "mcpToolCall",
                "server": "righty-tasker",
                "tool": "run_tasker",
                "status": "inProgress",
            }
        )
        self.assertEqual(running["rightyStatus"]["stage"], "tool_running")

        failed = normalize_item(
            {
                "id": "m2",
                "type": "mcpToolCall",
                "server": "righty-tasker",
                "tool": "run_tasker",
                "status": "completed",
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps({"status": "failed", "error": "boom"}),
                        }
                    ]
                },
            }
        )
        self.assertEqual(failed["rightyStatus"]["stage"], "bot_failed")
        self.assertEqual(failed["rightyStatus"]["detail"], "boom")

        for payload in ({}, {"status": "running"}, {"status": "requires_host_execution"}):
            pending = normalize_item(
                {
                    "id": "pending",
                    "type": "mcpToolCall",
                    "server": "righty-tasker",
                    "tool": "run_tasker",
                    "status": "completed",
                    "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
                }
            )
            self.assertEqual(pending["rightyStatus"]["stage"], "tool_returned")

        ok = normalize_item(
            {
                "id": "m3",
                "type": "mcpToolCall",
                "server": "righty-tasker",
                "tool": "run_tasker",
                "status": "completed",
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps({"status": "completed", "worker_run_id": "run-123"}),
                        }
                    ]
                },
            }
        )
        self.assertEqual(ok["rightyStatus"]["stage"], "bot_succeeded")
        self.assertEqual(ok["rightyStatus"]["workerRunId"], "run-123")

    async def test_https_api_security_locking_approvals_and_logs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            cert, key, _fp = ensure_tls_cert(state_dir)
            port = _free_port()
            cfg = BridgeConfig(
                host="127.0.0.1",
                port=port,
                state_dir=state_dir,
                codex_socket=state_dir / "unused.sock",
                codex_home=state_dir / "codex",
            )
            auth = AuthStore(state_dir / "auth.json")
            allow = AllowlistStore(state_dir / "allowlist.json")
            allow.add_cwd("/tmp/proj-a")
            fake_rpc = FakeCodexRpc()
            bridge = RightyMobileBridge(cfg, auth, allow, rpc=fake_rpc)  # type: ignore[arg-type]
            fake_rpc.on_notification = bridge._on_notification
            fake_rpc.on_server_request = bridge._on_server_request
            fake_rpc.on_connect = bridge._on_connect
            fake_rpc.on_disconnect = bridge._on_disconnect

            app = create_app(
                cfg,
                auth_store=auth,
                allowlist=allow,
                bridge=bridge,
                manage_lifecycle=False,
            )

            log_capture = _LogCapture()
            access_logger = logging.getLogger("righty_mobile.access")
            access_logger.addHandler(log_capture)
            access_logger.setLevel(logging.INFO)

            uv_config = uvicorn.Config(
                app,
                host="127.0.0.1",
                port=port,
                ssl_certfile=str(cert),
                ssl_keyfile=str(key),
                access_log=False,
                log_level="error",
            )
            server = uvicorn.Server(uv_config)
            loop = asyncio.get_running_loop()
            ready = threading.Event()

            def run_server() -> None:
                server_loop = asyncio.new_event_loop()
                asyncio.set_event_loop(server_loop)
                # Bridge callbacks must run on the server loop for Queue/Lock affinity.
                nonlocal loop
                loop = server_loop

                async def serve() -> None:
                    await server.serve()

                server_loop.call_later(0.05, ready.set)
                server_loop.run_until_complete(serve())

            # Actually run uvicorn on THIS event loop so FakeCodexRpc & bridge share the loop!
            serve_task = asyncio.create_task(server.serve())
            for _ in range(100):
                if server.started:
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(server.started)

            try:
                ssl_ctx = ssl.create_default_context(cafile=str(cert))
                base = f"https://127.0.0.1:{port}"
                pair_info = auth.create_pairing_code(label="unit-test", ttl_seconds=60)
                secret_msg = "TOP_SECRET_MESSAGE_BODY_XYZ"

                async with httpx.AsyncClient(base_url=base, verify=ssl_ctx, timeout=10.0) as client:
                    # 1. Unauthenticated rejected & raw RPC endpoint does not exist
                    r = await client.get("/api/threads")
                    self.assertEqual(r.status_code, 401)
                    self.assertEqual((await client.post("/rpc", json={})).status_code, 404)
                    self.assertEqual((await client.post("/api/rpc", json={})).status_code, 404)

                    # 2. Pair over HTTPS
                    r = await client.post(
                        "/api/pair/exchange",
                        json={"code": pair_info.code, "deviceName": "TestPhone"},
                    )
                    self.assertEqual(r.status_code, 200)
                    body = r.json()
                    csrf = body["csrfToken"]
                    device_id = body["device"]["id"]
                    raw_cookie = r.cookies.get("righty_mobile_session", "")
                    self.assertTrue(raw_cookie)
                    set_cookie = r.headers.get("set-cookie", "").lower()
                    self.assertIn("httponly", set_cookie)
                    self.assertIn("secure", set_cookie)
                    self.assertIn("content-security-policy", {k.lower() for k in r.headers})

                    # 3. Missing CSRF rejected on mutating request
                    r = await client.post(
                        "/api/threads/t-live/queue",
                        json={"text": secret_msg, "clientUserMessageId": "cid-1"},
                    )
                    self.assertEqual(r.status_code, 403)
                    headers = {"X-CSRF-Token": csrf}

                    # Phone uploads require pairing, CSRF and a server-issued ID.
                    self.assertEqual((await client.post("/api/attachments", content=b"doc")).status_code, 403)
                    doc = await client.post("/api/attachments", headers={
                        **headers, "X-File-Name": "..%2F..%2Freport.txt",
                    }, content=b"doc")
                    self.assertNotIn("/", doc.json()["name"])
                    self.assertNotIn(str(state_dir), doc.text)
                    forged = await client.post("/api/threads/t-hist/queue", headers=headers,
                                               json={"text": "file", "attachmentIds": ["/etc/passwd"]})
                    self.assertEqual(forged.status_code, 400)
                    denied = await client.get("/api/threads/t-secret/image?turn=turn-1&item=u1")
                    self.assertEqual(denied.status_code, 403)
                    fake_items = fake_rpc.threads["t-hist"]["turns"][0]["items"]
                    fake_items.append({"type": "agentMessage", "id": "md", "text": "![img](/etc/passwd)"})
                    blocked = await client.get("/api/threads/t-hist/image?turn=turn-h1&item=md&kind=markdown")
                    self.assertEqual(blocked.status_code, 404)
                    generated = cfg.codex_home / "generated_images"
                    generated.mkdir(parents=True)
                    png = b"\x89PNG\r\n\x1a\n" + b"sample"
                    (generated / "test image.png").write_bytes(png)
                    fake_items[-1]["text"] = f'![img](<{generated}/test image.png> "配图")'
                    fake_rpc.threads["t-hist"]["updatedAt"] += 1
                    url = "/api/threads/t-hist/image?turn=turn-h1&item=md&kind=markdown"
                    allowed = await client.get(url)
                    self.assertEqual(allowed.content, png)
                    self.assertEqual(allowed.headers["content-type"], "image/png")
                    self.assertEqual((await client.get(url + "&index=1")).status_code, 404)
                    outside = state_dir / "outside.png"
                    outside.write_bytes(png)
                    (generated / "link.png").symlink_to(outside)
                    fake_items[-1]["text"] = f"![img]({generated}/link.png)"
                    fake_rpc.threads["t-hist"]["updatedAt"] += 1
                    self.assertEqual((await client.get(url)).status_code, 404)
                    fake_items.pop()

                    # Codex Mobile photos and generated visualizations have dedicated
                    # per-thread directories outside the trusted project.
                    from unittest.mock import patch
                    remote = state_dir / "codex-remote-attachments"
                    charts = cfg.codex_home / "visualizations/2027/01/01"
                    with patch("righty_mobile.attachments.REMOTE_ATTACHMENTS", remote.resolve()):
                        for root in (remote, charts):
                            for owner in ("t-hist", "t-secret"):
                                (root / owner / "nested").mkdir(parents=True)
                                (root / owner / "nested/photo 1.png").write_bytes(png)
                            photo = root / "t-hist/nested/photo 1.png"
                            private = root / "t-secret/nested/photo 1.png"
                            link = photo.parent / "escape.png"
                            link.symlink_to(private)
                            for target, expected in [(photo, 200), (private, 404), (link, 404),
                                                     (photo.parent / "deleted.png", 404)]:
                                fake_items.extend([
                                    {"type": "userMessage", "id": "upload",
                                     "content": [{"type": "localImage", "path": str(target)}]},
                                    {"type": "agentMessage", "id": "md",
                                     "text": "![chart](<" + str(target).replace(" ", "%20") + ">)"},
                                    {"type": "imageView", "id": "view", "path": str(target)},
                                ])
                                fake_rpc.threads["t-hist"]["updatedAt"] += 1
                                for ref in ("upload", "md&kind=markdown", "view"):
                                    reply = await client.get("/api/threads/t-hist/image?turn=turn-h1&item=" + ref)
                                    self.assertEqual(reply.status_code, expected)
                                    if expected == 200:
                                        self.assertEqual(reply.content, png)
                                del fake_items[-3:]

                    # 4. Allowlist hides & blocks t-secret
                    r = await client.get("/api/threads")
                    self.assertEqual(r.status_code, 200)
                    ids = [t["id"] for t in r.json()["threads"]]
                    self.assertEqual(ids, ["t-live", "t-hist"])
                    self.assertEqual((await client.get("/api/activity")).json(), {
                        "activity": {"t-live": "running"}, "liveThreadIds": ["t-live"],
                    })
                    r = await client.get("/api/threads/t-secret")
                    self.assertEqual(r.status_code, 403)

                    # 5. History snapshot MUST NOT call thread/resume or allow steer/start
                    fake_rpc.calls.clear()
                    r = await client.get("/api/threads/t-hist")
                    self.assertEqual(r.status_code, 200)
                    self.assertEqual(r.json()["mode"], "history")
                    items = fake_rpc.threads["t-hist"]["turns"][0]["items"]
                    items.extend({"id": str(i), "type": "commandExecution",
                                  "aggregatedOutput": "x" * 1000} for i in range(120))
                    items.append({"id": "end", "type": "agentMessage", "text": "最新消息"})
                    path = "/api/threads/t-hist"

                    async def snapshots(query, count):
                        frames = []
                        async with client.stream("GET", path + "/events" + query,
                                                 headers={"Accept-Encoding": "gzip"}) as stream:
                            self.assertEqual(stream.headers.get("content-encoding"), "gzip")
                            async for line in stream.aiter_lines():
                                if line.startswith("data: "):
                                    frames.append(json.loads(line[6:]))
                                    if len(frames) == count:
                                        break
                        return frames

                    preview, full = await asyncio.wait_for(snapshots("", 2), 5)
                    self.assertTrue(preview["partial"])
                    self.assertEqual(preview["turns"][0]["items"][-1]["text"], "最新消息")
                    self.assertEqual(len(full["turns"][0]["items"]), len(items))
                    page, = await asyncio.wait_for(snapshots("?window=recent", 1), 5)
                    self.assertTrue(page["older"])
                    collected = page["turns"][0]["items"]
                    while page["older"]:
                        resp = await client.get(path, params={"window": "recent", "before": page["older"]},
                                                headers={"Accept-Encoding": "gzip;q=0"})
                        self.assertNotIn("content-encoding", resp.headers)
                        page = resp.json()
                        collected = page["turns"][0]["items"] + collected
                    self.assertEqual(collected, full["turns"][0]["items"])
                    self.assertEqual((await client.get(path + "?window=recent&before=missing:0")).status_code, 409)
                    del items[1:]

                    settings = {"model": "lab", "effort": "high", "serviceTier": "priority"}
                    url = "/api/threads/t-live/model"
                    self.assertEqual(len((await client.get("/api/threads/t-live/models")).json()["models"]), 1)
                    self.assertEqual((await client.post(url, json=settings)).status_code, 403)
                    self.assertEqual((await client.post(path + "/model", headers=headers, json=settings)).status_code, 409)
                    invalid = await client.post(url, headers=headers, json={**settings, "serviceTier": "bogus"})
                    self.assertEqual(invalid.status_code, 400)
                    r = await client.post(url, headers=headers, json={**settings, "cwd": "/tmp"})
                    self.assertEqual(r.json(), settings)
                    self.assertEqual(fake_rpc.calls[-1], ("thread/settings/update", {"threadId": "t-live", **settings}))
                    called_methods = [m for m, _ in fake_rpc.calls]
                    self.assertNotIn("thread/resume", called_methods)
                    self.assertNotIn("turn/start", called_methods)
                    self.assertNotIn("turn/steer", called_methods)
                    self.assertNotIn("thread/queue/start", called_methods)

                    r = await client.post(
                        "/api/threads/t-hist/steer",
                        headers=headers,
                        json={"text": "nope", "expectedTurnId": "turn-h1"},
                    )
                    self.assertEqual(r.status_code, 409)

                    # Idempotent queue + withdraw in history mode
                    r1 = await client.post(
                        "/api/threads/t-hist/queue",
                        headers=headers,
                        json={
                            "text": secret_msg,
                            "clientUserMessageId": "cid-dup",
                            "botId": "tasker",
                        },
                    )
                    self.assertEqual(r1.status_code, 200)
                    qid = r1.json()["queuedSubmission"]["id"]
                    r2 = await client.post(
                        "/api/threads/t-hist/queue",
                        headers=headers,
                        json={
                            "text": secret_msg,
                            "clientUserMessageId": "cid-dup",
                            "botId": "tasker",
                        },
                    )
                    self.assertEqual(r2.status_code, 200)
                    self.assertTrue(r2.json()["duplicate"])
                    self.assertEqual(len(fake_rpc.queues["t-hist"]), 1)

                    r_del = await client.delete(
                        f"/api/threads/t-hist/queue/{qid}",
                        headers=headers,
                    )
                    self.assertEqual(r_del.status_code, 200)
                    self.assertEqual(fake_rpc.queues["t-hist"], [])
                    again = await client.delete(f"/api/threads/t-hist/queue/{qid}", headers=headers)
                    self.assertEqual(again.status_code, 409)
                    self.assertEqual(again.json()["error"], "queue_changed")

                    # 6. Live mode checks loaded before resume; rejects bot on steer; rejects stale turn
                    fake_rpc.calls.clear()
                    r = await client.get("/api/threads/t-live")
                    self.assertEqual(r.status_code, 200)
                    self.assertEqual(r.json()["mode"], "live")
                    methods = [m for m, _ in fake_rpc.calls]
                    self.assertLess(
                        methods.index("thread/loaded/list"), methods.index("thread/resume")
                    )

                    r = await client.post(
                        "/api/threads/t-live/steer",
                        headers=headers,
                        json={"text": "hi", "expectedTurnId": "turn-1", "botId": "tasker"},
                    )
                    self.assertEqual(r.status_code, 400)

                    r = await client.post(
                        "/api/threads/t-live/steer",
                        headers=headers,
                        json={"text": "stale", "expectedTurnId": "turn-old"},
                    )
                    self.assertEqual(r.status_code, 409)
                    self.assertEqual(r.json()["error"], "stale_turn")

                    r = await client.post(
                        "/api/threads/t-live/turns",
                        headers=headers,
                        json={"text": "busy"},
                    )
                    self.assertEqual(r.status_code, 409)

                    # 7. Concurrent approval race -> only 1 RPC response sent!
                    await bridge._on_server_request(
                        42,
                        "item/commandExecution/requestApproval",
                        {
                            "threadId": "t-live",
                            "turnId": "turn-1",
                            "itemId": "fc-1",
                            "command": "rm -rf /nope",
                            "cwd": "/tmp/proj-a",
                            "availableDecisions": ["accept", "decline"],
                            "startedAtMs": int(time.time() * 1000),
                        },
                        fake_rpc.epoch,
                    )
                    res_a, res_b = await asyncio.gather(
                        client.post(
                            "/api/threads/t-live/approvals/i:42/respond",
                            headers=headers,
                            json={"optionId": "decline", "connectionEpoch": 1},
                        ),
                        client.post(
                            "/api/threads/t-live/approvals/i:42/respond",
                            headers=headers,
                            json={"optionId": "decline", "connectionEpoch": 1},
                        ),
                    )
                    codes = sorted([res_a.status_code, res_b.status_code])
                    self.assertEqual(codes, [200, 409])
                    self.assertEqual(len(fake_rpc.server_responses), 1)

                    # 8. Disconnect clears pending approvals & stale epoch rejected
                    await bridge._on_server_request(
                        99,
                        "item/commandExecution/requestApproval",
                        {
                            "threadId": "t-live",
                            "turnId": "turn-1",
                            "itemId": "fc-2",
                            "command": "echo hi",
                            "cwd": "/tmp/proj-a",
                            "availableDecisions": ["decline"],
                            "startedAtMs": int(time.time() * 1000),
                        },
                        fake_rpc.epoch,
                    )
                    fake_rpc.connected = False
                    await bridge._on_disconnect(fake_rpc.epoch, "drop")
                    fake_rpc.epoch += 1
                    fake_rpc.connected = True
                    await bridge._on_connect(fake_rpc.epoch)
                    r = await client.post(
                        "/api/threads/t-live/approvals/i:99/respond",
                        headers=headers,
                        json={"optionId": "decline", "connectionEpoch": 1},
                    )
                    self.assertEqual(r.status_code, 409)
                    self.assertEqual(r.json()["error"], "stale_connection_epoch")

                    # 9. Revocation kills active SSE stream and rejects API calls
                    sse_received: list[str] = []

                    async def consume_sse() -> None:
                        async with client.stream("GET", "/api/threads/t-live/events") as stream:
                            async for line in stream.aiter_lines():
                                if line.startswith("event:"):
                                    sse_received.append(line.split(":", 1)[1].strip())
                                    if sse_received[-1] == "auth_revoked":
                                        break

                    sse_task = asyncio.create_task(consume_sse())
                    for _ in range(50):
                        if "snapshot" in sse_received:
                            break
                        await asyncio.sleep(0.02)
                    self.assertIn("snapshot", sse_received)

                    auth.revoke_device(device_id)
                    await asyncio.wait_for(sse_task, timeout=3.0)
                    self.assertIn("auth_revoked", sse_received)
                    self.assertEqual((await client.get("/api/threads")).status_code, 401)
                    self.assertEqual((await client.get("/api/activity")).status_code, 401)

                # 10. Access logs contain zero secrets
                joined_logs = "\n".join(log_capture.records)
                self.assertIn("/api/threads", joined_logs)
                self.assertNotIn(pair_info.code, joined_logs)
                self.assertNotIn(raw_cookie, joined_logs)
                self.assertNotIn(csrf, joined_logs)
                self.assertNotIn(secret_msg, joined_logs)
            finally:
                access_logger.removeHandler(log_capture)
                server.should_exit = True
                await serve_task
                await bridge.close()


if __name__ == "__main__":
    unittest.main()
