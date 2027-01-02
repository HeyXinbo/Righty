"""Read only files referenced by a specific, authorized Codex item."""
from __future__ import annotations

import csv
import hashlib
import io
import os
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

from .attachments import ATTACHMENT_LABEL, FILE_LIMIT, REMOTE_ATTACHMENTS, image_type

# Keep the same href as the chat message for matching markdown-it tokens.
_LINK = re.compile(r'(?<!!)\[[^\]\n]*\]\((<[^>\n]+>|(?:[^()\s<>]|\([^()\n]*\))+)(?:\s+(?:"[^"\n]*"|\'[^\'\n]*\'))?\)')
_LINES = re.compile(r"(?:#L?|:)([0-9]{1,7})(?:[-:]L?[0-9]{1,7})?$")
_TEXT = set("""
txt md markdown rst csv tsv json jsonl xml yaml yml toml ini sql graphql py js jsx mjs cjs ts tsx
vue svelte dart go rs java kt kts swift rb php sh zsh bash fish lua c h cpp cc cxx hpp m mm cs
scala r css scss less html htm diff patch gradle dockerfile plist proto properties log tex svg
""".split())
_IMAGES = {"png", "gif", "webp", "jpg", "jpeg"}
_OFFICE = {"docx", "pptx", "xlsx"}
_TEXT_LIMIT = 512 * 1024
_SENSITIVE = re.compile(r"(^|[._-])(secret[s]?|credentials?|password[s]?|tokens?|private[-_]?key|id_rsa|id_ed25519)([._-]|$)", re.I)


class PreviewError(Exception):
    """Safe user-facing error, never include filesystem errors or paths."""


@dataclass(frozen=True)
class Reference:
    path: Path
    href: str = ""
    line: int = 0

    @property
    def key(self):
        return hashlib.sha256(os.fsencode(self.path)).hexdigest()[:32]

    @property
    def extension(self):
        return self.path.suffix[1:].lower() or self.path.name.lower()

    def public(self):
        result = {"name": self.path.name, "ref": self.key}
        if self.href:
            result.update(href=self.href, line=self.line)
        return result


def _sources(item):
    kind = item.get("type")
    if kind == "userMessage":
        for part in item.get("content") or []:
            if isinstance(part, dict) and part.get("type") == "text":
                text = part.get("text") or ""
                for match in re.finditer(r"(?m)^## [^\n]+?: (/(?:private/)?tmp/codex-remote-attachments/[^\n]+)$", text):
                    yield match[1], "", 0
                for match in ATTACHMENT_LABEL.finditer(text):
                    yield match[0].split("](<", 1)[1][:-2], "", 0
    elif kind == "agentMessage":
        text = item.get("text") or ""
        if "](" not in text:
            return
        text = re.sub(r"(?ms)^ {0,3}(`{3,}|~{3,})[^\n]*\n.*?(?:^ {0,3}\1[ \t]*$|\Z)", "", text)
        text = re.sub(r"`[^`\n]*`", "", text)
        for match in _LINK.finditer(text):
            href = match[1].strip("<>")
            if href.startswith(("//", "#")) or len(href) > 4096:
                continue
            link = href.removeprefix("file://") if href.startswith("file:///") else href
            line = _LINES.search(link)
            raw = (link[:line.start()] if line else link).partition("#")[0]
            if re.match(r"^[a-zA-Z][\w+.-]*:", raw):
                continue
            yield unquote(raw), href, int(line[1]) if line else 0
    elif kind == "fileChange":
        for change in (item.get("changes") or [])[:20]:
            if isinstance(change, dict) and (change.get("kind") or {}) != "delete" and not (
                    isinstance(change.get("kind"), dict) and change["kind"].get("type") == "delete"):
                yield change.get("path"), "", 0


def references(item):
    result = []
    for raw, href, line in _sources(item):
        if not raw or not isinstance(raw, str) or len(raw) > 4096 or "\\" in raw or re.search(r"[\0-\x1f]", raw):
            continue
        ref = Reference(Path(raw), href, line)
        if ".." in ref.path.parts or ref.path.name.startswith(".") or _SENSITIVE.search(ref.path.name):
            continue
        if (ref.extension in _TEXT | _IMAGES | _OFFICE | {"pdf"} or
                ref.path.name.lower() in {"dockerfile", "makefile", "readme", "license"}):
            result.append(ref)
        if len(result) >= 48:
            break
    return result


def public_files(item):
    if item.get("type") == "fileChange":
        return [{**ref.public(), "path": str(ref.path)} for ref in references(item)]
    return [ref.public() for ref in references(item)]


DOCUMENTS = {"md", "markdown", "html", "htm"}


class OutsideProject(ValueError):
    """The reference is eligible for a separate, local approval."""


def read_file(ref, *, thread_id, cwd, projects, home, uploads, device_id, user_upload,
              approved_document=None, all_directories=False):
    """Never follow symlinks inside a grant, including intermediate directories."""
    path = ref.path
    if not path.is_absolute():
        if not cwd:
            raise ValueError
        path = Path(cwd) / path
    if ".." in path.parts or not re.fullmatch("[a-zA-Z0-9_-]+", thread_id):
        raise ValueError
    # macOS has fixed aliases for these top-level directories. Never resolve
    # a caller-controlled component of a path to expand its permissions.
    if path.is_relative_to("/tmp") or (sys.platform == "darwin" and path.parts[1:2] in (("var",), ("etc",))):
        alias = Path("/") / path.parts[1]
        path = alias.resolve() / path.relative_to(alias)
    roots = []
    linked_document = False
    # A text typed by a phone must not be usable as a project file reference.
    if path.is_relative_to(uploads):
        parts = path.relative_to(uploads).parts
        if len(parts) == 3 and parts[0] == device_id and re.fullmatch("[0-9a-f]{32}", parts[1]):
            roots.append(uploads)
    elif path.is_relative_to(REMOTE_ATTACHMENTS):
        if path.is_relative_to(REMOTE_ATTACHMENTS / thread_id):
            roots.append(REMOTE_ATTACHMENTS)
    elif not user_upload and path.is_relative_to(home / "visualizations"):
        visuals = home / "visualizations"
        parts = path.relative_to(visuals).parts
        if len(parts) >= 5 and parts[3] == thread_id and re.fullmatch(r"\d{4}/\d\d/\d\d", "/".join(parts[:3])):
            roots.append(visuals)
    elif (all_directories and not user_upload and path.is_absolute()
          and not path.is_relative_to(home) and not path.is_relative_to(uploads.parent)):
        # Only for paths recovered from the authorized thread by the server.
        # This is a read grant, independent of the Codex project allowlist.
        roots.append(Path("/"))
    elif not user_upload and cwd and Path(cwd).is_absolute():
        project = Path(cwd).resolve()
        if str(project) in projects:
            roots.append(project)
            linked_document = ref.extension in DOCUMENTS and ref.path.is_absolute()
    root = next((r for r in roots if path.is_relative_to(r) and path != r), None)
    if not root and linked_document and path.is_relative_to(Path.home() / "Documents"):
        if any(p.startswith(".") or _SENSITIVE.search(p) or re.search(r"[\u202a-\u202e\u2066-\u2069]", p)
               for p in path.relative_to(Path.home()).parts):
            raise ValueError
        if path != approved_document:
            raise OutsideProject
        # Open every component below the home directory with O_NOFOLLOW.
        root = Path.home()
    if not root:
        raise ValueError
    parts = path.relative_to(root).parts
    if any(p.startswith(".") or _SENSITIVE.search(p) for p in parts):
        raise ValueError
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    # Roots can be under .local/.codex, but paths below a grant may never
    # traverse hidden directories or another symlink.
    fd = os.open(root, flags | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        with os.fdopen(os.open(parts[-1], flags, dir_fd=fd), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError
            if info.st_size > FILE_LIMIT:
                raise PreviewError("文件超过 20 MB，无法预览")
            binary = ref.extension in _IMAGES | _OFFICE | {"pdf"}
            data = stream.read((FILE_LIMIT if binary else _TEXT_LIMIT) + 1)
            if len(data) > FILE_LIMIT:
                raise ValueError
            return data, info.st_size
    finally:
        os.close(fd)


def linked_image(value, **scope):
    """Use the same component-by-component file checks as a document link."""
    if not value or "://" in value:
        return b""
    try:
        ref = Reference(Path(unquote(value)))
        if ref.extension not in _IMAGES:
            return b""
        data, _ = read_file(ref, user_upload=False, all_directories=True, **scope)
        return data
    except (OSError, ValueError, RuntimeError, PreviewError):
        return b""


def pdf_page(data: bytes, page: int):
    if not data.startswith(b"%PDF-") or sys.platform != "darwin":
        raise PreviewError("无法预览此 PDF")
    if getattr(sys, "frozen", False):
        command = [str(Path(sys.executable).with_name("righty-preview"))]
    else:
        command = ["/usr/bin/xcrun", "swift", str(Path(__file__).resolve().parents[1] / "macos/preview.swift")]
    try:
        output = subprocess.run([*command, str(page)], input=data, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=12, check=True).stdout
        if output == b"locked":
            raise PreviewError("无法预览加密 PDF")
        count, _, image = output.partition(b"\n")
        if not count.isdigit() or image_type(image) != "image/jpeg":
            raise ValueError
        return image, int(count)
    except (ValueError, OSError, subprocess.SubprocessError):
        raise PreviewError("无法预览此 PDF") from None


def preview(ref, data, page):
    ext = ref.extension
    if ext == "pdf":
        return pdf_page(data, page)
    if ext in _OFFICE:
        from .office import document_page
        return document_page(ext, data, page)
    if page != 1:
        raise ValueError
    if ext in _IMAGES:
        if not image_type(data):
            raise PreviewError("无法预览此文件")
        return data, 1
    truncated = len(data) > _TEXT_LIMIT
    body = data[:_TEXT_LIMIT]
    try:
        encoding = "utf-16" if body.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        text = body.decode(encoding, errors="replace" if truncated else "strict")
        if "\0" in text:
            raise ValueError
    except ValueError:
        raise PreviewError("无法预览此文件") from None
    if ext in {"html", "htm"}:
        from .html_document import document
        return document(text, truncated)
    if ext in {"csv", "tsv"}:
        try:
            rows = []
            for row in csv.reader(io.StringIO(text, newline=""), delimiter="," if ext == "csv" else "\t"):
                if len(rows) >= 300:
                    truncated = True
                    break
                truncated |= len(row) > 48
                rows.append(row[:48])
            return {"kind": "table", "rows": rows, "truncated": truncated}
        except csv.Error:
            pass
    kind = "text" if ext in {"txt", "rst", "readme", "license"} else "code"
    if ext in {"md", "markdown"}:
        kind = "markdown"
    return {"kind": kind, "text": text, "truncated": truncated}
