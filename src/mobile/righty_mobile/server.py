"""Starlette HTTPS web bridge server for Righty Mobile."""

from __future__ import annotations

import asyncio
import base64
import gzip
import hmac
import json
import logging
import os
import time
import zlib
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from .reverse_proxy import PreviewProxy
from .web_preview import Previews
from .document_access import DocumentAccess
from .preview import OutsideProject, PreviewError, linked_image, preview, read_file, references
from .attachments import (
    FILE_LIMIT, image_type, inline_image, item_sources, local_image, markdown_images,
    prune_uploads, reserve_upload, resolve_uploads,
)
from .bridge import BridgeError, RightyMobileBridge
from .config import BridgeConfig
from .activity import DesktopActivity
from .history_images import RecordedImages
from .store import AllowlistStore, AuthStore, DeviceRecord, PairingError, RateLimitError

SESSION_COOKIE = "righty_mobile_session"
WEB_DIR = Path(__file__).resolve().parent / "web"
access_logger = logging.getLogger("righty_mobile.access")


def _extract_token(request: Request, cookie_name: str) -> tuple[str | None, str]:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        if tok:
            return tok, "bearer"
    cookie = request.cookies.get(cookie_name, "")
    if cookie:
        return cookie, "cookie"
    return None, "none"


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _sse_frame(event: str, data: dict[str, Any]) -> bytes:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {payload}\n\n".encode()


def _accepts_gzip(request: Request) -> bool:
    for entry in request.headers.get("accept-encoding", "").lower().split(","):
        encoding, _, options = entry.partition(";")
        if encoding.strip() == "gzip":
            if not options:
                return True
            try:
                name, _, value = options.partition("=")
                return name.strip() == "q" and 0 < float(value) <= 1
            except ValueError:
                return False
    return False


def _snapshot_page(snapshot: dict[str, Any], before: str | None = None) -> dict[str, Any]:
    """Walk backwards by turn and item so a single long tool run can span pages."""
    turns = snapshot["turns"]
    end = len(turns) - 1
    limit = None
    if before is not None:
        turn_id, _, offset = before.rpartition(":")
        end = next((i for i, turn in enumerate(turns) if turn["id"] == turn_id), -1)
        if end < 0 or not offset.isdecimal() or len(offset) > 10 or int(offset) > len(turns[end]["items"]):
            raise BridgeError(409, "history_changed", "历史记录已变化，请刷新会话。")
        limit = int(offset)
        if limit == 0:
            end -= 1
            limit = None

    page = []
    remaining = 64 * 1024
    count = 0
    older = None
    for i in range(end, -1, -1):
        turn = turns[i]
        items = turn["items"]
        stop = limit if i == end and limit is not None else len(items)
        start = stop
        while start and count < 80:
            size = len(json.dumps(items[start - 1], ensure_ascii=False).encode())
            if count and size > remaining:
                break
            remaining -= size
            count += 1
            start -= 1
        if start != stop or not stop:
            page.append({**turn, "items": items[start:stop]})
            older = f"{turn['id']}:{start}" if start or i else None
        if start or count >= 80 or remaining <= 0 or len(page) >= 12:
            break
    return {**snapshot, "turns": page[::-1], "older": older}


def _recent_snapshot(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    """A short first event for legacy clients, followed by the full snapshot."""
    turns = []
    remaining = 16 * 1024
    count = 0
    for turn in reversed(snapshot["turns"]):
        messages = []
        for item in reversed(turn["items"]):
            if item["type"] not in ("userMessage", "agentMessage") or not item.get("text"):
                continue
            size = len(item["text"].encode())
            if size > remaining:
                if not count:
                    # Mark an excerpt explicitly. The complete text follows in the next event.
                    messages.append({**item, "text": item["text"][:4000] + "…"})
                remaining = 0
                break
            messages.append(item)
            remaining -= size
            count += 1
            if count >= 12:
                break
        if messages or turn["id"] == snapshot.get("activeTurnId"):
            turns.append({**turn, "items": messages[::-1]})
        if not remaining or count >= 12:
            break
    if not turns:
        return None
    return {**snapshot, "turns": turns[::-1], "partial": True}


async def _read_json_body(request: Request) -> dict[str, Any]:
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 256 * 1024:
            raise BridgeError(413, "body_too_large", "请求内容过长，请分段发送。")
        data.extend(chunk)
    try:
        body = json.loads(data)
    except Exception as exc:
        raise BridgeError(400, "invalid_json", "请求体不是有效的 JSON。") from exc
    if not isinstance(body, dict):
        raise BridgeError(400, "invalid_json", "请求体必须是 JSON 对象。")
    return body


def create_app(
    config: BridgeConfig,
    *,
    auth_store: AuthStore | None = None,
    allowlist: AllowlistStore | None = None,
    bridge: RightyMobileBridge | None = None,
    manage_lifecycle: bool = True,
    cookie_name: str = SESSION_COOKIE,
    preview_hosts: tuple[str, ...] = (),
    preview_parent: str | None = None,
    documents: DocumentAccess | None = None,
) -> Starlette:
    config.validate()
    store = auth_store or AuthStore(config.state_dir / "auth.json")
    allow = allowlist or AllowlistStore(
        config.state_dir / "allowlist.json",
        extra_threads=config.allow_threads,
        extra_cwds=config.allow_cwds,
    )
    svc = bridge or RightyMobileBridge(config, store, allow)
    secure_cookie = not config.insecure_http_loopback
    web_previews = Previews(svc, store, allow)
    proxy = PreviewProxy(preview_hosts, preview_parent, web_previews.allowed)
    web_previews.proxy = proxy
    frame_sources = " ".join("https://" + host for host in preview_hosts)

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        if manage_lifecycle:
            await svc.start()
        try:
            yield
        finally:
            await proxy.close()
            await web_previews.close()
            if manage_lifecycle:
                await svc.close()

    async def require_auth(request: Request, *, check_csrf: bool = False) -> DeviceRecord:
        token, source = _extract_token(request, cookie_name)
        if not token:
            raise BridgeError(401, "unauthorized", "请先完成设备配对。")
        device = await asyncio.to_thread(store.authenticate, token, touch=True)
        if device is None:
            raise BridgeError(401, "unauthorized", "设备会话无效或已被撤销，请重新配对。")
        if check_csrf and source == "cookie":
            csrf_header = request.headers.get("x-csrf-token", "")
            if not csrf_header or not hmac.compare_digest(csrf_header, device.csrf_token):
                raise BridgeError(403, "csrf_invalid", "安全校验失败，请刷新页面后重试。")
        return device

    async def security_and_access_middleware(request: Request, call_next):
        start = time.monotonic()
        try:
            response: Response = await call_next(request)
        except BridgeError as exc:
            response = JSONResponse(exc.to_payload(), status_code=exc.status_code)
        elapsed_ms = (time.monotonic() - start) * 1000.0
        # Log ONLY method, path (no query string), status, and duration.
        access_logger.info(
            "%s %s %d %.1fms",
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
        )
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' blob: https:; connect-src 'self'; frame-ancestors 'none'; "
            f"frame-src 'self' {frame_sources}; base-uri 'none'; form-action 'self'",
        )
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    def handle_bridge_error(func):
        async def wrapper(request: Request):
            try:
                return await func(request)
            except BridgeError as exc:
                return JSONResponse(exc.to_payload(), status_code=exc.status_code)

        return wrapper

    # Static UI
    async def index(_request: Request) -> Response:
        return FileResponse(WEB_DIR / "index.html", media_type="text/html; charset=utf-8")

    async def manifest(_request: Request) -> Response:
        return FileResponse(WEB_DIR / "mobile.webmanifest", media_type="application/manifest+json")

    async def icon(_request: Request) -> Response:
        return FileResponse(WEB_DIR / "righty.svg", media_type="image/svg+xml")

    async def styles(_request: Request) -> Response:
        return FileResponse(WEB_DIR / "styles.css", media_type="text/css; charset=utf-8")

    # Static scripts are packaged with the bridge. No external script origins.
    scripts = {"/" + name: (WEB_DIR / name).read_bytes() for name in ("app.js", "web-preview.js", "locale.js", "markdown-it.min.js")}
    compressed = {url: gzip.compress(data, 5) for url, data in scripts.items()}

    async def script(request: Request) -> Response:
        path = request.url.path
        headers = {"Vary": "Accept-Encoding"}
        content = scripts[path]
        if _accepts_gzip(request):
            headers["Content-Encoding"] = "gzip"
            content = compressed[path]
        return Response(content, media_type="application/javascript; charset=utf-8", headers=headers)

    # Health & Auth
    @handle_bridge_error
    async def health(_request: Request) -> Response:
        return JSONResponse(svc.health())

    @handle_bridge_error
    async def pair_exchange(request: Request) -> Response:
        body = await _read_json_body(request)
        code = str(body.get("code") or "")
        device_name = str(body.get("deviceName") or "手机浏览器")
        try:
            device, raw_token = await asyncio.to_thread(store.exchange_pairing_code,
                code,
                device_name,
                client_key=_client_key(request),
            )
        except RateLimitError as exc:
            return JSONResponse({"error": "rate_limited", "message": str(exc)}, status_code=429)
        except PairingError as exc:
            return JSONResponse({"error": "pairing_failed", "message": str(exc)}, status_code=401)

        resp = JSONResponse(
            {
                "ok": True,
                "device": device.public_dict(),
                "csrfToken": device.csrf_token,
            }
        )
        resp.set_cookie(
            key=cookie_name,
            value=raw_token,
            httponly=True,
            secure=secure_cookie,
            samesite="strict",
            path="/",
            max_age=30 * 24 * 3600,
        )
        return resp

    @handle_bridge_error
    async def auth_me(request: Request) -> Response:
        device = await require_auth(request, check_csrf=False)
        return JSONResponse(
            {
                "ok": True,
                "device": device.public_dict(),
                "csrfToken": device.csrf_token,
            }
        )

    @handle_bridge_error
    async def auth_logout(request: Request) -> Response:
        device = await require_auth(request, check_csrf=True)
        store.revoke_device(device.id)
        svc.revoke_device_streams(device.id)
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(cookie_name, path="/", secure=secure_cookie, httponly=True, samesite="strict")
        return resp

    async def compressed_json(request: Request, payload: dict[str, Any]) -> Response:
        response = JSONResponse(payload)
        response.headers["Vary"] = "Accept-Encoding"
        if len(response.body) >= 4096 and _accepts_gzip(request):
            body = await asyncio.to_thread(gzip.compress, response.body, 3)
            return Response(body, media_type="application/json",
                            headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
        return response

    # Threads & Bots
    @handle_bridge_error
    async def list_threads(request: Request) -> Response:
        await require_auth(request, check_csrf=False)
        data = await svc.list_threads(
            project_view=request.query_params.get("view") == "projects",
            cursor=request.query_params.get("cursor") or None,
        )
        return await compressed_json(request, data)

    @handle_bridge_error
    async def thread_activity(request: Request) -> Response:
        await require_auth(request, check_csrf=False)
        return JSONResponse(await svc.thread_activity())

    recorded_images = RecordedImages(config.codex_home)
    upload_root = config.state_dir / "uploads"
    upload_lock = asyncio.Lock()
    active_uploads = 0

    def files_for(device: DeviceRecord, body: dict[str, Any]) -> list[Path]:
        try:
            return resolve_uploads(upload_root, device.id, body.get("attachmentIds", []))
        except (ValueError, OSError) as exc:
            raise BridgeError(400, "invalid_attachment", "附件不可用或超出限制，请重新选择。") from exc

    @handle_bridge_error
    async def upload(request: Request) -> Response:
        device = await require_auth(request, check_csrf=True)
        if not allow.has_any_rules():
            raise BridgeError(403, "no_project", "尚未授权会话或项目。")
        nonlocal active_uploads
        async with upload_lock:
            used = await asyncio.to_thread(prune_uploads, upload_root)
            if used + (active_uploads + 1) * FILE_LIMIT > 1024 ** 3:
                raise BridgeError(413, "quota", "Mac 的附件缓存空间不足。")
            path = reserve_upload(upload_root, device.id, request.headers.get("x-file-name", ""))
            active_uploads += 1
        try:
            size = 0
            try:
                async with asyncio.timeout(120):
                    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
                        async for chunk in request.stream():
                            size += len(chunk)
                            if size > FILE_LIMIT:
                                raise BridgeError(413, "too_large", "单个文件不能超过 20 MB。")
                            write = asyncio.create_task(asyncio.to_thread(f.write, chunk))
                            try:
                                await asyncio.shield(write)
                            except asyncio.CancelledError:
                                await write  # Don't close a descriptor still being written.
                                raise
                    if not size:
                        raise BridgeError(400, "empty_attachment", "不能发送空文件。")
                    if not store.is_device_active(device.id):
                        raise BridgeError(401, "revoked", "设备授权已撤销。")
            except BaseException as exc:
                path.unlink(missing_ok=True)
                path.parent.rmdir()
                if isinstance(exc, TimeoutError):
                    raise BridgeError(408, "upload_timeout", "上传超时，请重试。") from exc
                raise
            return JSONResponse({"id": path.parent.name, "name": path.name, "size": size})
        finally:
            active_uploads -= 1

    @handle_bridge_error
    async def web_preview(request: Request) -> Response:
        device = await require_auth(request, check_csrf=True)
        body = await _read_json_body(request)
        result = await web_previews.request(device.id, request.path_params["thread_id"], body)
        return JSONResponse(result, headers={"Cross-Origin-Resource-Policy": "same-origin"})

    preview_slots = asyncio.Semaphore(2)

    @handle_bridge_error
    async def thread_file(request: Request) -> Response:
        device = await require_auth(request)
        tid = request.path_params["thread_id"]
        query = request.query_params
        missing = BridgeError(404, "missing_file", "文件不存在或未获授权")
        page = query.get("page", "1")
        if (not page.isascii() or not page.isdigit() or len(page) > 6 or int(page) < 1
                or not all(query.get(k) for k in ("turn", "item", "ref"))
                or query.get("render", "html") != "html"
                or set(query) - {"turn", "item", "ref", "page", "render"}):
            raise missing
        async with preview_slots:
            await svc._ensure_thread_allowed(tid)
            thread = await svc.read_media_item(tid, query["turn"], query["item"])
            cwd = thread.get("cwd") or ""
            if thread.get("id") != tid or not allow.is_allowed(tid, cwd):
                raise missing
            turn = next((t for t in thread.get("turns") or [] if t.get("id") == query["turn"]), None)
            item = next((i for i in (turn or {}).get("items") or [] if i.get("id") == query["item"]), None)
            ref = next((f for f in references(item or {}) if f.key == query["ref"]), None)
            if not ref:
                raise missing
            projects = allow.snapshot()["cwds"]
            key = (device.id, tid, ref.path)
            approved = documents is not None and documents.allowed(key)
            try:
                data, size = await asyncio.to_thread(
                    read_file, ref, thread_id=tid, cwd=cwd, projects=projects, home=config.codex_home,
                    uploads=upload_root, device_id=device.id, user_upload=item["type"] == "userMessage",
                    approved_document=ref.path if approved else None,
                    all_directories=config.preview_all_directories and item["type"] in ("agentMessage", "fileChange"),
                )
                result = await asyncio.to_thread(preview, ref, data, int(page))
            except OutsideProject:
                if not documents or item["type"] != "agentMessage":
                    raise missing from None
                documents.request(key)
                raise BridgeError(403, "document_approval",
                                  "文件在项目外。请在 Mac 菜单栏的 Righty 中允许预览，然后重试。") from None
            except PreviewError as exc:
                raise BridgeError(422, "cannot_preview", str(exc)) from exc
            except PermissionError:
                if approved or config.preview_all_directories:
                    raise BridgeError(403, "mac_document_permission",
                                      "Mac 无法读取此文稿。请检查系统的文件访问权限，或将文件存入项目后重新发送链接。") from None
                raise missing from None
            except (OSError, ValueError, RuntimeError):
                raise missing from None
            if not store.is_device_active(device.id):
                raise BridgeError(401, "unauthorized", "设备会话无效或已被撤销，请重新配对。")
            if not allow.is_allowed(tid, cwd) or projects != allow.snapshot()["cwds"]:
                raise missing
            if approved and not documents.allowed(key):
                raise missing
            frame = result.pop("_frame", None) if isinstance(result, dict) else None
            if "render" in query:
                if not frame:
                    raise missing
                from .html_document import FRAME_HEADERS
                return Response(frame, media_type="text/html", headers=FRAME_HEADERS)
            if isinstance(result, tuple):
                image, count = result
                response = Response(image, media_type=image_type(image), headers={
                    "X-Page-Count": str(count), "X-File-Size": str(size)})
            else:
                response = await compressed_json(request, {**result, "size": size})
            response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
            return response

    @handle_bridge_error
    async def thread_image(request: Request) -> Response:
        device = await require_auth(request, check_csrf=False)
        tid = request.path_params["thread_id"]
        query = request.query_params
        number = query.get("index", "0")
        missing = BridgeError(404, "missing_image", "图片已失效或不在授权目录中。")
        if not number.isdecimal() or len(number) > 5:
            raise missing
        index = int(number)
        turn_id, item_id = query.get("turn"), query.get("item")
        markdown = query.get("kind") == "markdown"
        if not turn_id or not item_id:
            raise missing
        key = (tid, turn_id, item_id, markdown, index)
        cached = svc._media.get(key)
        meta = await svc._read_thread_readonly(tid)
        cwd = meta.get("cwd") or ""
        if not allow.is_allowed(tid, cwd):
            raise BridgeError(403, "not_allowlisted", "该会话不在授权范围内。")
        if cached and cached[:2] == (cwd, meta.get("updatedAt")) and cached[1]:
            _, _, kind, source = cached
        else:
            raw = await svc.read_media_item(tid, turn_id, item_id)
            if raw.get("cwd") != cwd or not allow.is_allowed(tid, cwd):
                raise missing
            svc._remember_media(raw)
            turn = next((t for t in raw.get("turns", []) if t.get("id") == turn_id), None)
            item = next((i for i in (turn or {}).get("items", []) if i.get("id") == item_id), None)
            if not item:
                raise missing
            kind = item.get("type")
            if markdown:
                if kind != "agentMessage":
                    raise missing
                sources = [{"path": path} for path in markdown_images(item.get("text") or "")]
            else:
                sources = item_sources(item)
            if index >= len(sources):
                raise missing
            source = sources[index]
        roots = [config.codex_home / "generated_images"]
        if cwd and str(Path(cwd).resolve()) in allow.snapshot()["cwds"]:
            roots.append(Path(cwd))
        if kind == "userMessage":
            roots.extend([upload_root, config.codex_home / "attachments"])
        data = b""
        if kind == "imageView" and source.get("path") and meta.get("id") == tid:
            # Temporary screenshots are often overwritten between tool calls.
            data = await asyncio.to_thread(
                recorded_images.read, meta, turn_id, item_id, source["path"]
            )
        if not data and source.get("path"):
            data = await asyncio.to_thread(
                local_image, source["path"], cwd, roots, config.codex_home, tid
            )
        if (not data and config.preview_all_directories and source.get("path")
                and kind in ("agentMessage", "imageView", "imageGeneration")):
            data = await asyncio.to_thread(
                linked_image, source["path"], cwd=cwd, thread_id=tid, projects=allow.snapshot()["cwds"],
                home=config.codex_home, uploads=upload_root, device_id=device.id,
            )
        if not data:
            data = await asyncio.to_thread(inline_image, source.get("url") or source.get("result") or "")
        if not data and (source.get("fileId") or kind == "imageGeneration"):
            result = await svc._rpc_call("thread/images/read", {
                "threadId": tid, "turnId": turn_id, "itemId": item_id, "index": index,
            })
            data = await asyncio.to_thread(inline_image, result.get("url") or result.get("result") or "")
        mime = image_type(data)
        if (not mime or len(data) > FILE_LIMIT or not store.is_device_active(device.id)
                or not allow.is_allowed(tid, cwd)):
            raise missing
        return Response(data, media_type=mime, headers={"Cross-Origin-Resource-Policy": "same-origin"})

    @handle_bridge_error
    async def creation_status(request: Request) -> Response:
        device = await require_auth(request, check_csrf=False)
        key = request.query_params.get("messageId", "").strip()
        if not key or len(key) > 128:
            raise BridgeError(400, "invalid_message_id", "缺少有效的消息标识。")
        return JSONResponse(svc.creation_status(device.id, key))

    @handle_bridge_error
    async def create_thread(request: Request) -> Response:
        device = await require_auth(request, check_csrf=True)
        body = await _read_json_body(request)
        try:
            return JSONResponse(await svc.create_thread(device.id, body, files_for(device, body)))
        except BridgeError as exc:
            key = str(body.get("clientUserMessageId") or "").strip()
            if (device.id, key) not in svc._created and (device.id, key) not in svc._allocated:
                exc.extra["committed"] = False
            raise

    @handle_bridge_error
    async def list_bots(request: Request) -> Response:
        await require_auth(request, check_csrf=False)
        thread_id = request.query_params.get("threadId") or None
        if thread_id:
            await svc._ensure_thread_allowed(thread_id, require_loaded=False)
        bots = await svc.list_bots(thread_id=thread_id)
        return JSONResponse({"bots": bots})

    @handle_bridge_error
    async def list_models(request: Request) -> Response:
        await require_auth(request, check_csrf=False)
        return JSONResponse({"models": await svc.list_models(request.path_params.get("thread_id"))})

    @handle_bridge_error
    async def update_model(request: Request) -> Response:
        await require_auth(request, check_csrf=True)
        settings = await svc.update_model(request.path_params["thread_id"], await _read_json_body(request))
        return JSONResponse(settings)

    async def recent_page(tid, before=None, sub=None):
        cursor = None
        if before:
            try:
                pos = json.loads(base64.urlsafe_b64decode(before + "=" * (-len(before) % 4)))
                if not isinstance(pos, list) or len(pos) != 3:
                    raise ValueError
                cursor, turn, offset = pos
                if (cursor is not None and not isinstance(cursor, str) or
                        turn is not None and not isinstance(turn, str) or type(offset) is not int):
                    raise ValueError
                before = f"{turn}:{offset}" if turn else None
            except (ValueError, RecursionError) as exc:
                raise BridgeError(409, "history_changed", "历史记录已变化，请刷新会话。") from exc
        snapshot, following = await svc.recent(tid, cursor, sub)
        page = _snapshot_page(snapshot, before)
        if page["older"] or following:
            if page["older"]:
                turn, _, offset = page["older"].rpartition(":")
                pos = [cursor, turn, int(offset)]
            else:
                pos = [following, None, 0]
            data = json.dumps(pos, separators=(",", ":")).encode()
            page["older"] = base64.urlsafe_b64encode(data).decode().rstrip("=")
        return page

    @handle_bridge_error
    async def get_thread(request: Request) -> Response:
        await require_auth(request, check_csrf=False)
        thread_id = request.path_params["thread_id"]
        if request.query_params.get("window") == "recent":
            snapshot = await recent_page(thread_id, request.query_params.get("before"))
        else:
            snapshot = await svc.get_thread_snapshot(thread_id)
        return await compressed_json(request, snapshot)

    @handle_bridge_error
    async def thread_events(request: Request) -> Response:
        device = await require_auth(request, check_csrf=False)
        thread_id = request.path_params["thread_id"]
        # Subscribe before hydration so approvals, deltas and completions cannot
        # disappear while the bridge is fetching queue and plugin metadata.
        sub = svc.subscribe(thread_id, device.id)
        try:
            if request.query_params.get("window") == "recent":
                snapshot = await recent_page(thread_id, sub=sub)
            else:
                snapshot = await svc.get_thread_snapshot(thread_id, sub)
        except BaseException:
            svc.unsubscribe(sub)
            raise

        def authorized():
            cwd = svc._thread_meta.get(thread_id, {}).get("cwd")
            return store.is_device_active(device.id) and allow.is_allowed(thread_id, cwd)

        headers = {
            "Cache-Control": "no-cache, no-store, no-transform",
            "X-Accel-Buffering": "no",
            "Vary": "Accept-Encoding",
        }
        paged = request.query_params.get("window") == "recent"
        compressor = None
        if _accepts_gzip(request):
            headers["Content-Encoding"] = "gzip"
            compressor = zlib.compressobj(3, wbits=31)

        def encode(frame: bytes) -> bytes:
            # Flush each event, including small deltas and heartbeats, immediately.
            if compressor is None:
                return frame
            return compressor.compress(frame) + compressor.flush(zlib.Z_SYNC_FLUSH)

        async def event_stream(snapshot):
            last_ping = time.monotonic()
            try:
                if not authorized():
                    return
                full = _sse_frame("snapshot", snapshot)
                if not paged and len(full) >= 64 * 1024:
                    preview = _recent_snapshot(snapshot)
                    if preview:
                        yield encode(_sse_frame("snapshot", preview))
                    del preview
                    if not authorized():
                        yield encode(_sse_frame("auth_revoked", {"message": "授权已撤销"}))
                        if compressor is not None:
                            yield compressor.flush()
                        return
                yield encode(full)
                observer = None
                activity = None
                if snapshot.get("mode") == "history":
                    meta = svc._thread_meta.get(thread_id, {})
                    if meta.get("id") == thread_id and meta.get("path"):
                        observer = DesktopActivity(config.codex_home, meta)
                del full, snapshot
                while True:
                    if not authorized():
                        yield encode(_sse_frame(
                            "auth_revoked",
                            {"message": "设备或会话授权已撤销，请在 Mac 上确认。"},
                        ))
                        break
                    if await request.is_disconnected():
                        break
                    if observer:
                        current = await asyncio.to_thread(observer.read)
                        if current != activity and authorized():
                            activity = current
                            yield encode(_sse_frame("desktop_activity", {
                                "activity": activity, "serverTime": time.time(),
                            }))
                    try:
                        item = await asyncio.wait_for(sub.queue.get(), timeout=1.0)
                    except TimeoutError:
                        now = time.monotonic()
                        if now - last_ping >= 15.0:
                            last_ping = now
                            yield encode(b": ping\n\n")
                        continue
                    if not authorized():
                        yield encode(_sse_frame("auth_revoked", {"message": "设备或会话授权已撤销。"}))
                        break
                    if item is None:
                        break
                    ev_name, ev_data = item
                    if ev_name == "snapshot" and ev_data.get("mode") == "live":
                        observer = None
                    if paged and ev_name == "snapshot":
                        ev_data = _snapshot_page(ev_data)
                    yield encode(_sse_frame(ev_name, ev_data))
                    last_ping = time.monotonic()
                if compressor is not None:
                    yield compressor.flush()
            finally:
                svc.unsubscribe(sub)

        return StreamingResponse(
            event_stream(snapshot),
            media_type="text/event-stream",
            headers=headers,
        )

    @handle_bridge_error
    async def steer(request: Request) -> Response:
        device = await require_auth(request, check_csrf=True)
        thread_id = request.path_params["thread_id"]
        body = await _read_json_body(request)
        res = await svc.steer(
            thread_id,
            text=str(body.get("text") or ""),
            expected_turn_id=str(body.get("expectedTurnId") or ""),
            client_message_id=str(body.get("clientUserMessageId") or "") or None,
            bot_id=str(body.get("botId") or "") or None,
            files=files_for(device, body),
        )
        return JSONResponse(res)

    @handle_bridge_error
    async def start_turn(request: Request) -> Response:
        device = await require_auth(request, check_csrf=True)
        thread_id = request.path_params["thread_id"]
        body = await _read_json_body(request)
        continuing = request.url.path.endswith("/continue")
        operation = svc.continue_thread if continuing else svc.start_turn
        settings = body.get("settings")
        if settings is not None and not isinstance(settings, dict):
            raise BridgeError(400, "invalid_model_settings", "模型设置无效。")
        res = await operation(
            thread_id,
            text=str(body.get("text") or ""),
            client_message_id=str(body.get("clientUserMessageId") or "") or None,
            bot_id=str(body.get("botId") or "") or None,
            files=files_for(device, body),
            **({"settings": settings} if continuing else {}),
        )
        return JSONResponse(res)

    @handle_bridge_error
    async def enqueue(request: Request) -> Response:
        device = await require_auth(request, check_csrf=True)
        thread_id = request.path_params["thread_id"]
        body = await _read_json_body(request)
        res = await svc.enqueue(
            thread_id,
            text=str(body.get("text") or ""),
            client_message_id=str(body.get("clientUserMessageId") or "") or None,
            bot_id=str(body.get("botId") or "") or None,
            files=files_for(device, body),
        )
        return JSONResponse(res)

    @handle_bridge_error
    async def change_queue(request: Request) -> Response:
        await require_auth(request, check_csrf=True)
        body = await _read_json_body(request)
        steer = request.url.path.endswith("/steer")
        result = await svc.change_queued(
            request.path_params["thread_id"], request.path_params["submission_id"],
            str(body.get("revision") or ""), text=body.get("text") if not steer else None,
            expected_turn_id=str(body.get("expectedTurnId") or "") if steer else None,
        )
        return JSONResponse(result)

    @handle_bridge_error
    async def withdraw_queue(request: Request) -> Response:
        await require_auth(request, check_csrf=True)
        thread_id = request.path_params["thread_id"]
        submission_id = request.path_params["submission_id"]
        res = await svc.withdraw_queued(thread_id, submission_id)
        return JSONResponse(res)

    @handle_bridge_error
    async def interrupt_turn(request: Request) -> Response:
        await require_auth(request, check_csrf=True)
        thread_id = request.path_params["thread_id"]
        body = await _read_json_body(request)
        expected_turn = str(body.get("expectedTurnId") or "")
        res = await svc.interrupt_turn(thread_id, expected_turn_id=expected_turn)
        return JSONResponse(res)

    @handle_bridge_error
    async def answer_question(request: Request) -> Response:
        await require_auth(request, check_csrf=True)
        body = await _read_json_body(request)
        result = await svc.answer_question(
            request.path_params["thread_id"], str(body.get("turnId") or ""),
            str(body.get("itemId") or ""), body.get("answers"),
            str(body.get("expectedTurnId") or "") or None,
        )
        return JSONResponse(result)

    @handle_bridge_error
    async def respond_approval(request: Request) -> Response:
        await require_auth(request, check_csrf=True)
        thread_id = request.path_params["thread_id"]
        request_id_str = request.path_params["request_id"]
        body = await _read_json_body(request)
        option_id = str(body.get("optionId") or "")
        epoch = body.get("connectionEpoch")
        if not isinstance(epoch, int) or isinstance(epoch, bool):
            raise BridgeError(400, "invalid_connection_epoch", "缺少有效的 connectionEpoch。")
        res = await svc.respond_approval(thread_id, request_id_str, option_id, epoch, body.get("answers"))
        return JSONResponse(res)

    routes = [
        Route("/", index, methods=["GET"]),
        Route("/mobile.webmanifest", manifest, methods=["GET"]),
        Route("/righty.svg", icon, methods=["GET"]),
        Route("/styles.css", styles, methods=["GET"]),
        Route("/web-preview.js", script, methods=["GET"]),
        Route("/app.js", script, methods=["GET"]),
        Route("/locale.js", script, methods=["GET"]),
        Route("/markdown-it.min.js", script, methods=["GET"]),
        Route("/api/health", health, methods=["GET"]),
        Route("/api/pair/exchange", pair_exchange, methods=["POST"]),
        Route("/api/auth/me", auth_me, methods=["GET"]),
        Route("/api/auth/logout", auth_logout, methods=["POST"]),
        Route("/api/attachments", upload, methods=["POST"]),
        Route("/api/threads/{thread_id}/web-preview", web_preview, methods=["POST"]),
        Route("/api/threads/{thread_id}/file", thread_file, methods=["GET"]),
        Route("/api/threads/{thread_id}/image", thread_image, methods=["GET"]),
        Route("/api/activity", thread_activity, methods=["GET"]),
        Route("/api/threads", list_threads, methods=["GET"]),
        Route("/api/threads", create_thread, methods=["POST"]),
        Route("/api/creations", creation_status, methods=["GET"]),
        Route("/api/models", list_models, methods=["GET"]),
        Route("/api/threads/{thread_id}/models", list_models, methods=["GET"]),
        Route("/api/threads/{thread_id}/model", update_model, methods=["POST"]),
        Route("/api/bots", list_bots, methods=["GET"]),
        Route("/api/threads/{thread_id}", get_thread, methods=["GET"]),
        Route("/api/threads/{thread_id}/events", thread_events, methods=["GET"]),
        Route("/api/threads/{thread_id}/answers", answer_question, methods=["POST"]),
        Route("/api/threads/{thread_id}/steer", steer, methods=["POST"]),
        Route("/api/threads/{thread_id}/turns", start_turn, methods=["POST"]),
        Route("/api/threads/{thread_id}/continue", start_turn, methods=["POST"]),
        Route("/api/threads/{thread_id}/queue", enqueue, methods=["POST"]),
        Route("/api/threads/{thread_id}/queue/{submission_id}/edit", change_queue, methods=["POST"]),
        Route("/api/threads/{thread_id}/queue/{submission_id}/steer", change_queue, methods=["POST"]),
        Route("/api/threads/{thread_id}/queue/{submission_id}", withdraw_queue, methods=["DELETE"]),
        Route("/api/threads/{thread_id}/interrupt", interrupt_turn, methods=["POST"]),
        Route(
            "/api/threads/{thread_id}/approvals/{request_id}/respond",
            respond_approval,
            methods=["POST"],
        ),
    ]

    app = Starlette(routes=routes, lifespan=lifespan)
    app.add_middleware(BaseHTTPMiddleware, dispatch=security_and_access_middleware)
    app.state.preview_proxy = proxy
    app.state.bridge = svc
    app.state.auth_store = store
    app.state.allowlist = allow
    app.state.config = config
    return app
