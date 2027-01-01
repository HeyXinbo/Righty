"""Recover recorded image-view results without opening arbitrary original paths."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import threading
from collections import OrderedDict
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .attachments import FILE_LIMIT, image_type, inline_image

_MAX_LINE = 2 * FILE_LIMIT
_Index = dict[tuple[str, str, str], tuple[int, bytes, int]]


def _image_urls(payload: dict) -> list[str]:
    output = payload.get("output")
    if not isinstance(output, list):
        return []
    return [part.get("image_url", "") for part in output
            if isinstance(part, dict) and part.get("type") == "input_image"]


def _recorded_path(value: str) -> str:
    if value.startswith("file://"):
        uri = urlsplit(value)
        return unquote(uri.path) if not uri.netloc else ""
    return value


def _index(stream, size: int, tid: str) -> _Index:
    """Match a batch of ImageView events to its ordered tool output, never by filename alone."""
    first = json.loads(stream.readline(_MAX_LINE))
    if first.get("type") != "session_meta" or first["payload"].get("id") != tid:
        return {}
    offsets: _Index = {}
    pending = []
    call_id = None
    while (position := stream.tell()) < size:
        line = stream.readline(min(_MAX_LINE, size - position))
        if not line.endswith(b"\n"):  # partial append or oversized record
            break
        if not any(tag in line for tag in (b'"ImageView"', b'"function_call', b'"custom_tool_call')):
            continue
        record = json.loads(line)
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = payload.get("type")
        if record.get("type") == "event_msg" and kind == "item_completed":
            item = payload.get("item") or {}
            if item.get("type") == "ImageView":
                if payload.get("thread_id") != tid:
                    pending.clear()
                    continue
                pending.append((payload["turn_id"], item["id"], _recorded_path(item["path"])))
            continue
        if record.get("type") != "response_item":
            continue
        if kind in ("custom_tool_call", "function_call"):
            # A yielded exec can deliver its images with the following wait.
            if payload.get("name") != "wait":
                pending.clear()
            call_id = payload.get("call_id")
        elif kind in ("custom_tool_call_output", "function_call_output"):
            batch, pending = pending, []
            if not batch or not call_id or payload.get("call_id") != call_id:
                continue
            turn = (payload.get("internal_chat_message_metadata_passthrough") or {}).get("turn_id")
            urls = _image_urls(payload)
            if len(urls) != len(batch) or not all(key[0] == turn for key in batch):
                continue
            digest = hashlib.sha256(line).digest()
            for index, key in enumerate(batch):
                offsets[key] = (position, digest, index)
    return offsets


def open_recording(home: Path, thread: dict) -> int:
    tid, filename = thread.get("id"), thread.get("path")
    if not filename or not tid or not re.fullmatch(r"[A-Za-z0-9_-]+", tid):
        raise ValueError("Missing recording")
    path = Path(filename).resolve(strict=True)
    if (not path.name.startswith("rollout-") or not path.name.endswith(f"-{tid}.jsonl")
            or not any(path.is_relative_to(home / folder)
                       for folder in ("sessions", "archived_sessions"))):
        raise ValueError("Unexpected recording")
    return os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)


class RecordedImages:
    """Cache only byte offsets for recent sessions. Read from the same verified file descriptor."""

    def __init__(self, codex_home: Path):
        self.home = codex_home.resolve()
        self._indexes: OrderedDict[tuple, _Index] = OrderedDict()
        self._lock = threading.Lock()

    def read(self, thread: dict, turn_id: str, item_id: str, original: str) -> bytes:
        tid = thread.get("id")
        try:
            fd = open_recording(self.home, thread)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    return b""
                signature = (tid, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                with self._lock:
                    if signature not in self._indexes:
                        self._indexes[signature] = _index(stream, info.st_size, tid)
                        if len(self._indexes) > 6:
                            self._indexes.popitem(last=False)
                    self._indexes.move_to_end(signature)
                    ref = self._indexes[signature].get((turn_id, item_id, original))
                if not ref:
                    return b""
                offset, digest, index = ref
                stream.seek(offset)
                line = stream.readline(_MAX_LINE)
                if hashlib.sha256(line).digest() != digest:
                    return b""
                url = _image_urls(json.loads(line)["payload"])[index]
                if not isinstance(url, str) or not url.startswith("data:image/"):
                    return b""
                data = inline_image(url)
                return data if len(data) <= FILE_LIMIT and image_type(data) else b""
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, IndexError, AttributeError):
            return b""
