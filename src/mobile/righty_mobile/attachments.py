"""Private mobile uploads and read-only image access for authorized Codex items."""
from __future__ import annotations

import base64
import binascii
import os
import re
import secrets
import stat
import time
from pathlib import Path
from urllib.parse import unquote

REMOTE_ATTACHMENTS = Path("/tmp").resolve() / "codex-remote-attachments"
FILE_LIMIT = 20 * 1024 * 1024
TOTAL_LIMIT = 40 * 1024 * 1024
COUNT_LIMIT = 6
RETENTION = 7 * 86400
MARKDOWN_IMAGE = re.compile(r"!\[([^\]\n]*)\]\(((?:[^()\n]|\([^()\n]*\))+)\)")
UPLOAD_ID = re.compile(r"[a-f0-9]{32}")
ATTACHMENT_LABEL = re.compile(r"\[附件：([^\]\n]+)\]\(</[^>\n]*/uploads/[a-f0-9-]+/[a-f0-9]{32}/[^>\n]+>\)")


def image_type(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def is_image(path: Path) -> bool:
    with path.open("rb") as stream:
        return bool(image_type(stream.read(12)))


def upload_name(raw: str) -> str:
    name = re.sub(r"[^\w .+-]", "_", unquote(raw)).strip(". ")
    if not name:
        return "attachment"
    return name if len(name.encode()) <= 220 else name[:42] + Path(name).suffix[:10]


def prune_uploads(root: Path) -> int:
    """Count stored bytes and expire only files in generated upload directories."""
    used = 0
    for path in root.glob("*/*/*"):
        if (not UPLOAD_ID.fullmatch(path.parent.name) or path.parent.is_symlink()
                or path.parent.parent.is_symlink() or path.is_symlink() or not path.is_file()):
            continue
        try:
            info = path.stat()
            if info.st_mtime < time.time() - RETENTION:
                path.unlink()
                path.parent.rmdir()
            else:
                used += info.st_size
        except OSError:
            continue
    return used


def reserve_upload(root: Path, device_id: str, name: str) -> Path:
    folder = root / device_id / secrets.token_hex(16)
    folder.mkdir(mode=0o700, parents=True)
    return folder / upload_name(name)


def resolve_uploads(root: Path, device_id: str, ids: list[str]) -> list[Path]:
    if not isinstance(ids, list) or len(ids) > COUNT_LIMIT:
        raise ValueError("每次最多可发送 6 个附件。")
    files = []
    total = 0
    for key in ids:
        if not isinstance(key, str) or not UPLOAD_ID.fullmatch(key):
            raise ValueError("无效的附件。")
        folder = root / device_id / key
        paths = list(folder.iterdir())
        if (len(paths) != 1 or folder.resolve() != root.resolve() / device_id / key
                or paths[0].is_symlink() or not paths[0].is_file()):
            raise ValueError("附件已失效，请重新选择。")
        total += paths[0].stat().st_size
        if total > TOTAL_LIMIT:
            raise ValueError("附件总大小不能超过 40 MB。")
        files.append(paths[0])
    return files


def markdown_images(text: str) -> list[str]:
    result = []
    for match in MARKDOWN_IMAGE.finditer(text):
        path = re.sub(r"""\s+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\))$""", "", match.group(2))
        result.append(path.strip("<>"))
    return result


def item_sources(item: dict) -> list[dict]:
    kind = item.get("type")
    if kind == "userMessage":
        return [e for e in item.get("content") or [] if isinstance(e, dict)
                and e.get("type") in ("image", "localImage")]
    if kind == "imageGeneration":
        return [{"path": item.get("savedPath"), "fileId": item.get("fileId"), "result": item.get("result")}]
    if kind == "imageView":
        return [{"path": item.get("path")}]
    return []


def inline_image(value: str) -> bytes:
    if value.startswith("data:"):
        value = value.partition(",")[2]
    if not value or len(value) > FILE_LIMIT * 4 // 3 + 4:
        return b""
    try:
        return base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        return b""


def _thread_image(path: Path, codex_home: Path, thread_id: str) -> bool:
    """Check the resolved target, never a directory supplied by the phone."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", thread_id):
        return False
    # /tmp itself is a symlink on macOS. Do not resolve the per-thread
    # directory as a trusted root: a symlink there must not widen access.
    if path.is_relative_to(REMOTE_ATTACHMENTS / thread_id):
        return True
    visualizations = codex_home.resolve() / "visualizations"
    if not path.is_relative_to(visualizations):
        return False
    parts = path.relative_to(visualizations).parts
    return (len(parts) >= 5 and parts[3] == thread_id and
            re.fullmatch(r"[0-9]{4}/[0-9]{2}/[0-9]{2}", "/".join(parts[:3])) is not None)


def local_image(value: str, cwd: str, roots: list[Path], codex_home: Path, thread_id: str) -> bytes:
    # Never fetch network URLs or treat user-supplied query parameters as paths.
    if not value or "://" in value:
        return b""
    decoded = unquote(value)
    if "\0" in decoded or ".." in Path(decoded).parts:
        return b""
    path = Path(decoded)
    if not path.is_absolute():
        if not cwd:
            return b""
        path = Path(cwd) / path
    try:
        path = path.resolve(strict=True)
        if not (_thread_image(path, codex_home, thread_id)
                or any(path.is_relative_to(root.resolve()) for root in roots)):
            return b""
        if not stat.S_ISREG(path.stat().st_mode) or path.stat().st_size > FILE_LIMIT:
            return b""
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return b""
            return f.read(FILE_LIMIT + 1)
    except (ValueError, RuntimeError, OSError):
        return b""
