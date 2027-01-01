"""Observe desktop-owned sessions without resuming them or sending raw tool payloads."""
from __future__ import annotations

import json
import os
import stat
import threading
import time
from datetime import datetime
from pathlib import Path

from .history_images import open_recording

_WINDOW = 2 * 1024 * 1024


class DesktopActivity:
    def __init__(self, home: Path, thread: dict):
        self.home = home.resolve()
        self.thread = thread
        self.signature = None
        self.offset = 0
        self._reset()

    def _reset(self):
        self.turn = None
        self.started = self.updated = 0
        self.calls = {}
        self.last = None

    def _consume(self, record):
        event = record.get("payload")
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        stamp = datetime.fromisoformat(record["timestamp"]).timestamp()
        if record.get("type") == "event_msg":
            if kind in ("task_complete", "turn_aborted"):
                self._reset()
                # Keep the reader's offset cached after a terminal event.
                self.updated = stamp
                return
            if kind == "task_started" or (kind == "item_completed" and
                    event.get("thread_id") == self.thread["id"] and not self.turn):
                self._reset()
                self.turn = event.get("turn_id")
                self.started = stamp
        elif self.turn and record.get("type") == "response_item":
            call_id = event.get("call_id")
            if kind in ("function_call", "custom_tool_call") and call_id:
                name = event.get("name")
                if name in ("exec_command", "shell", "shell_command", "exec", "wait", "write_stdin"):
                    self.calls[call_id] = stamp
                    if len(self.calls) > 32:
                        self.calls.pop(next(iter(self.calls)))
            elif kind in ("function_call_output", "custom_tool_call_output"):
                if self.calls.pop(call_id, None):
                    self.last = stamp
        self.updated = stamp

    def read(self) -> dict | None:
        """Only parse new complete records. Re-check file identity on every poll."""
        try:
            with os.fdopen(open_recording(self.home, self.thread), "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    return None
                key = (info.st_dev, info.st_ino)
                size = info.st_size
                if key != self.signature or size < self.offset or size - self.offset > _WINDOW:
                    self._reset()
                    self.signature = key
                    self.offset = max(0, size - _WINDOW)
                stream.seek(self.offset)
                data = stream.read(size - self.offset)
                end = data.rfind(b"\n") + 1
                self.offset += end
                for line in data[:end].split(b"\n"):
                    if not line or len(line) > 128 * 1024:
                        continue
                    try:
                        self._consume(json.loads(line))
                    except (TypeError, ValueError, KeyError, AttributeError, OverflowError, RecursionError):
                        continue
        except (OSError, ValueError, TypeError, RuntimeError):
            return None
        if not self.turn or not self.started or time.time() - self.updated > 300:
            return None
        start = max(self.calls.values(), default=self.started)
        return {"stage": "waiting" if time.time() - self.updated > 60 else
                "command" if self.calls else "working",
                "startedAt": start, "lastCommandAt": self.last}


class DesktopActivityIndex:
    """Keep incremental readers for recently updated, authorized desktop sessions."""

    def __init__(self, home: Path):
        self.home = home
        self.readers = {}
        self.lock = threading.Lock()

    def statuses(self, threads: list[dict]) -> dict[str, str]:
        with self.lock:
            result = {}
            cutoff = time.time() - 300
            for thread in threads:
                tid, path = thread["id"], thread.get("path")
                if not path:
                    continue
                reader = self.readers.get(tid)
                if not reader or reader.thread["path"] != path:
                    reader = DesktopActivity(self.home, {"id": tid, "path": path})
                    if len(self.readers) >= 128:
                        self.readers.pop(next(iter(self.readers)))
                    self.readers[tid] = reader
                activity = reader.read()
                if activity:
                    result[tid] = "waiting" if activity["stage"] == "waiting" else "running"
            for tid, reader in list(self.readers.items()):
                if reader.updated < cutoff:
                    del self.readers[tid]
            return result
