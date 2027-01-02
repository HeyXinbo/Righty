"""Data normalization models for Righty Mobile."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any
from pathlib import Path

from .preview import public_files
from .attachments import ATTACHMENT_LABEL, is_image, item_sources, markdown_images

PLUGIN_PATH_RE = re.compile(r"^plugin://([^@/]+)@righty$")
BROWSER_ACTIVITY = re.compile(r' {0,3}::browser-complete\{title="((?:[^"\\\r\n]|\\.)*)"\}\s*')
FAILED_STATUSES = frozenset({"failed", "error", "interrupted", "cancelled", "timed_out"})


def request_id_key(raw_id: Any) -> str:
    """Stable string key preserving exact JSON type distinction (e.g. int 1 vs str '1')."""
    if isinstance(raw_id, bool):
        return f"b:{raw_id}"
    if isinstance(raw_id, int):
        return f"i:{raw_id}"
    return f"s:{raw_id}"


def build_user_input(text: str, bot: dict[str, Any] | None = None,
                     files: list[Path] | None = None) -> list[dict[str, Any]]:
    body = (text or "").strip()
    images = []
    for path in files or []:
        if is_image(path):
            images.append({"type": "localImage", "path": str(path)})
        else:
            body += f"\n\n[附件：{path.name}](<{path}>)"
    body = body.strip()
    if not body and images:
        body = "请查看图片。"
    if not body:
        raise ValueError("消息内容不能为空。")
    if not bot:
        return [{"type": "text", "text": body, "text_elements": []}, *images]

    bot_id = str(bot["id"])
    display = str(bot.get("displayName") or bot_id)
    plugin_uri = f"plugin://{bot_id}@righty"
    marker = f"[@{display}]({plugin_uri})"
    if plugin_uri not in body:
        full_text = f"{marker} {body}"
    else:
        full_text = body
    return [
        {"type": "text", "text": full_text, "text_elements": []},
        {"type": "mention", "name": display, "path": plugin_uri},
        *images,
    ]


def normalize_user_input_list(
    items: list[dict[str, Any]] | None,
) -> tuple[str, list[dict[str, Any]]]:
    texts: list[str] = []
    mentions: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    for entry in items or []:
        if not isinstance(entry, dict):
            continue
        etype = entry.get("type")
        if etype == "text":
            txt = str(entry.get("text") or "")
            if txt:
                texts.append(ATTACHMENT_LABEL.sub(r"📎 \1", txt))
        elif etype == "mention":
            path = str(entry.get("path") or "")
            name = str(entry.get("name") or path)
            match = PLUGIN_PATH_RE.match(path)
            if path and path not in seen_paths:
                seen_paths.add(path)
                mentions.append(
                    {
                        "name": name,
                        "path": path,
                        "botId": match.group(1) if match else None,
                        "isRighty": bool(match),
                        "stage": "mentioned",
                        "label": f"已发出引用 @{name}",
                    }
                )
        elif etype == "image":
            texts.append("[图片]")
        elif etype == "localImage":
            texts.append("[本地图片]")

    return "\n".join(texts).strip(), mentions


def _extract_mcp_json_payload(result: Any) -> dict[str, Any] | None:
    if isinstance(result, dict):
        if isinstance(result.get("structuredContent"), dict):
            return result["structuredContent"]
        content = result.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    raw = block.get("text")
                    if isinstance(raw, str):
                        raw_s = raw.strip()
                        if raw_s.startswith("{") and raw_s.endswith("}"):
                            try:
                                parsed = json.loads(raw_s)
                                if isinstance(parsed, dict):
                                    return parsed
                            except json.JSONDecodeError:
                                continue
        if "status" in result and isinstance(result.get("status"), str):
            return result
    return None


def _build_righty_status(item: dict[str, Any]) -> dict[str, Any] | None:
    server = str(item.get("server") or "")
    if not server.startswith("righty-"):
        return None
    bot_id = server.removeprefix("righty-")
    tool = str(item.get("tool") or "")
    raw_status = str(item.get("status") or "")
    error = item.get("error")
    result = item.get("result")
    payload = _extract_mcp_json_payload(result)
    is_error_flag = isinstance(result, dict) and bool(result.get("isError"))
    payload_status = str(payload.get("status") or "").lower() if payload else ""
    worker_run_id = (
        payload.get("worker_run_id") or payload.get("workerRunId") or payload.get("run_id")
        if isinstance(payload, dict)
        else None
    )

    if raw_status == "inProgress":
        return {
            "botId": bot_id,
            "tool": tool,
            "status": raw_status,
            "stage": "tool_running",
            "label": "已调用工具，执行中",
            "detail": None,
            "workerRunId": worker_run_id,
        }

    if error or is_error_flag or raw_status == "failed" or payload_status in FAILED_STATUSES:
        detail = None
        if isinstance(error, dict):
            detail = str(error.get("message") or json.dumps(error, ensure_ascii=False))
        elif error:
            detail = str(error)
        elif isinstance(payload, dict):
            detail = str(
                payload.get("error")
                or payload.get("message")
                or payload.get("summary")
                or payload_status
            )
        return {
            "botId": bot_id,
            "tool": tool,
            "status": raw_status or payload_status or "failed",
            "stage": "bot_failed",
            "label": "机器人执行失败",
            "detail": detail,
            "workerRunId": worker_run_id,
        }

    if payload_status == "requires_host_execution":
        return {
            "botId": bot_id,
            "tool": tool,
            "status": payload_status,
            "stage": "tool_returned",
            "label": "工具已返回，等待宿主执行",
            "detail": None,
            "workerRunId": worker_run_id,
        }

    if raw_status == "completed" and payload_status != "completed":
        return {
            "botId": bot_id,
            "tool": tool,
            "status": payload_status or raw_status,
            "stage": "tool_returned",
            "label": "工具已返回，尚未确认机器人完成",
            "detail": None,
            "workerRunId": worker_run_id,
        }

    if raw_status == "completed":
        return {
            "botId": bot_id,
            "tool": tool,
            "status": raw_status,
            "stage": "bot_succeeded",
            "label": "机器人执行成功",
            "detail": None,
            "workerRunId": worker_run_id,
        }

    return {
        "botId": bot_id,
        "tool": tool,
        "status": raw_status or "unknown",
        "stage": "tool_called",
        "label": "已调用工具",
        "detail": None,
        "workerRunId": worker_run_id,
    }


def _stringify_preview(value: Any, limit: int = 800) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, indent=2)
        except TypeError:
            text = str(value)
    if len(text) > limit:
        return text[:limit] + "…"
    return text


def command_preview(value: str) -> str:
    """Only send the recent terminal text, without colour or cursor controls."""
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", (value or "")[-4096:])
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text.replace("\r", "\n"))[-1200:]


def question_list(value: Any, *, native: bool = False) -> list[dict]:
    """Accept only protocol questions. Never infer actions from Markdown lists."""
    if not isinstance(value, list) or not value or len(value) > 32:
        return []
    result = []
    for q in value:
        if not isinstance(q, dict):
            return []
        title = q.get("question" if native else "title")
        options = q.get("options") or []
        if not isinstance(title, str) or not title.strip() or not isinstance(options, list):
            return []
        if native and (not isinstance(q.get("id"), str) or not q.get("id")):
            return []
        choices = []
        for opt in options:
            label = opt.get("label") if native and isinstance(opt, dict) else opt
            if not isinstance(label, str) or not label.strip():
                return []
            choices.append({"label": label, "description": str(opt.get("description") or "")
                            if isinstance(opt, dict) else ""})
        result.append({"title": title, "options": choices,
                       "other": not native or not choices or bool(q.get("isOther")),
                       "secret": native and bool(q.get("isSecret")),
                       "id": q.get("id") if native else None})
    return result


def reply_ids(text: str) -> set[str]:
    """Identify async replies by Codex call ID, including those outside the current page."""
    match = re.fullmatch(r"\s*<send_user_message_question_reply>(.*)</send_user_message_question_reply>\s*",
                         text, flags=re.S)
    if not match:
        return set()
    try:
        answers = json.loads(match[1])
        if not isinstance(answers, list):
            return set()
        keys = [json.loads(a["questionItemId"]) for a in answers]
        return {key[1] for key in keys if isinstance(key, list) and len(key) == 3
                and key[0] == "request_user_input_async" and isinstance(key[1], str)}
    except (KeyError, TypeError, ValueError, RecursionError):
        return set()


def mark_answered(turns: list[dict]) -> None:
    asks = {}
    for turn in turns:
        for item in turn["items"]:
            if item.get("questions"):
                asks[item["id"]] = item
            if item["type"] == "userMessage":
                for key in reply_ids(item.get("text", "")):
                    if key in asks:
                        asks[key]["answered"] = True


def normalize_item(item: dict[str, Any]) -> dict[str, Any]:
    itype = str(item.get("type") or "unknown")
    item_id = str(item.get("id") or "")

    if itype == "userMessage":
        text, mentions = normalize_user_input_list(item.get("content"))
        return {
            "id": item_id,
            "type": itype,
            "text": text,
            "mentions": mentions,
            "clientId": item.get("clientId"),
            "imageCount": len(item_sources(item)),
            "files": public_files(item),
        }

    if itype in ("imageGeneration", "imageView"):
        return {"type": itype, "id": item_id, "status": item.get("status"),
                "imageCount": 0 if item.get("failure") else 1}

    if itype == "agentMessage":
        text = str(item.get("text") or "")
        questions = question_list(item.get("questions"))
        if questions and item_id:
            return {"id": item_id, "type": itype, "phase": item.get("phase"),
                    "text": text, "questions": questions, "markdownImages": []}
        activity = BROWSER_ACTIVITY.fullmatch(text)
        if activity:
            title = activity[1].replace(r'\"', '"')
            label = "浏览器不可用" if "browser access unavailable" in title.lower() else "浏览器操作结束"
            # Older APKs render text as Markdown. Keep arbitrary titles out of it.
            return {"id": item_id, "type": itype, "phase": item.get("phase"),
                    "text": label, "browserActivity": title, "markdownImages": []}
        return {
            "id": item_id,
            "type": itype,
            "text": str(item.get("text") or ""),
            "phase": item.get("phase"),
            "markdownImages": markdown_images(str(item.get("text") or "")),
            "files": public_files(item),
        }

    if itype == "mcpToolCall":
        righty_status = _build_righty_status(item)
        result = item.get("result")
        preview = _stringify_preview(result, 1000)
        error = _stringify_preview(item.get("error"), 600) if item.get("error") else None
        failure = None
        if item.get("status") == "failed" and item.get("server") == "cua_repl":
            if "Sky Computer Use native pipe startup failed" in (error or "") + preview:
                failure = "电脑控制连接失败"
                error = "Mac 未能启动电脑控制通道，浏览器或桌面操作未执行。"
                # The remaining payload contains tool instructions, not user output.
                preview = ""
            elif "native pipe closed before response" in (error or "") + preview:
                failure = "桌面工具连接中断"
                error = "Mac 的桌面工具连接已中断，请在桌面版核对操作结果。"
                preview = ""
        return {
            "id": item_id,
            "type": itype,
            "server": str(item.get("server") or ""),
            "tool": str(item.get("tool") or ""),
            "status": str(item.get("status") or ""),
            "durationMs": item.get("durationMs"),
            "argumentsPreview": _stringify_preview(item.get("arguments"), 400),
            "resultPreview": preview,
            "error": error,
            "failureLabel": failure,
            "rightyStatus": righty_status,
        }

    if itype == "commandExecution":
        return {
            "id": item_id,
            "type": itype,
            "command": str(item.get("command") or ""),
            "cwd": str(item.get("cwd") or ""),
            "status": str(item.get("status") or ""),
            "exitCode": item.get("exitCode"),
            "durationMs": item.get("durationMs"),
            "outputPreview": command_preview(item.get("aggregatedOutput")),
        }

    if itype == "fileChange":
        changes = item.get("changes") or []
        paths = []
        if isinstance(changes, list):
            for ch in changes[:20]:
                if isinstance(ch, dict):
                    paths.append(str(ch.get("path") or ""))
        return {
            "id": item_id,
            "type": itype,
            "status": str(item.get("status") or ""),
            "paths": [p for p in paths if p],
            "files": public_files(item),
            "changeCount": len(changes) if isinstance(changes, list) else 0,
            # Diffs are the recorded changes. File preview separately reads the current file.
            "patches": [
                {"path": str(c.get("path") or ""), "diff": _stringify_preview(c["diff"], 8000)}
                for c in changes[:10]
                if isinstance(c, dict) and c.get("diff")
            ],
        }

    if itype == "reasoning":
        summary = item.get("summary")
        if isinstance(summary, list):
            text = "\n".join(str(x) for x in summary if x)
        else:
            text = str(summary or "")
        return {
            "id": item_id,
            "type": itype,
            "text": text.strip(),
        }

    if itype == "plan":
        return {
            "id": item_id,
            "type": itype,
            "text": str(item.get("text") or ""),
        }

    if itype == "webSearch":
        return {
            "id": item_id,
            "type": itype,
            "query": str(item.get("query") or ""),
        }

    return {
        "id": item_id,
        "type": itype,
        "status": item.get("status"),
    }


def normalize_turn(turn: dict[str, Any]) -> dict[str, Any]:
    raw_items = turn.get("items") or []
    items = [normalize_item(i) for i in raw_items if isinstance(i, dict)]
    return {
        "id": str(turn.get("id") or ""),
        "status": str(turn.get("status") or ""),
        "items": items,
        "durationMs": turn.get("durationMs"),
        "error": turn.get("error"),
    }


def queue_text_parts(inputs: list[dict[str, Any]]) -> tuple[str, str, str] | None:
    """Separate editable text from Righty's generated mention and upload links."""
    texts = [entry for entry in inputs if entry.get("type") == "text"]
    if len(texts) != 1 or texts[0].get("text_elements") or texts[0].get("textElements"):
        return None
    body = texts[0].get("text") or ""
    prefix = ""
    for entry in inputs:
        if entry.get("type") == "mention":
            marker = f"[@{entry.get('name')}]({entry.get('path')})"
            if body.startswith(marker):
                prefix, body = marker + " ", body[len(marker):].lstrip()
    suffix = ""
    while match := next((m for m in ATTACHMENT_LABEL.finditer(body) if m.end() == len(body)), None):
        suffix = "\n\n" + match.group() + suffix
        body = body[:match.start()].rstrip()
    if ATTACHMENT_LABEL.search(body):
        return None
    return prefix, body, suffix


def normalize_queued_submission(sub: dict[str, Any]) -> dict[str, Any]:
    inputs = sub.get("input") or []
    text, mentions = normalize_user_input_list(inputs)
    parts = queue_text_parts(inputs)
    revision = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    return {
        "id": str(sub.get("id") or ""),
        "clientUserMessageId": str(sub.get("clientUserMessageId") or ""),
        "text": text,
        "mentions": mentions,
        "editText": parts[1] if parts else None,
        "revision": revision,
    }


def normalize_thread_summary(thread: dict[str, Any], is_live: bool) -> dict[str, Any]:
    status_obj = thread.get("status")
    status_type = (
        str(status_obj.get("type") or "") if isinstance(status_obj, dict) else str(status_obj or "")
    )
    active_flags = list(status_obj.get("activeFlags") or []) if isinstance(status_obj, dict) else []
    preview = ATTACHMENT_LABEL.sub(r"📎 \1", str(thread.get("preview") or "").strip())
    name = str(thread.get("name") or "").strip()
    title = name or (preview.splitlines()[0][:64] if preview else str(thread.get("id") or ""))
    return {
        "id": str(thread.get("id") or ""),
        "title": title,
        "preview": preview[:160],
        "cwd": thread.get("cwd"),
        "updatedAt": thread.get("updatedAt"),
        "createdAt": thread.get("createdAt"),
        "mode": "live" if is_live else "history",
        "statusType": status_type or ("loaded" if is_live else "notLoaded"),
        "activeFlags": active_flags,
        "model": thread.get("model"),
        "reasoningEffort": thread.get("reasoningEffort"),
        "modelProvider": thread.get("modelProvider"),
    }


@dataclass(frozen=True)
class ApprovalOption:
    id: str
    label: str
    style: str
    payload: dict[str, Any]

    def public_dict(self) -> dict[str, Any]:
        return {"id": self.id, "label": self.label, "style": self.style}


@dataclass
class PendingApproval:
    key: str
    raw_request_id: Any
    thread_id: str
    turn_id: str | None
    item_id: str | None
    method: str
    kind: str
    title: str
    command: str | None
    cwd: str | None
    reason: str | None
    grant_root: str | None
    permissions_preview: str | None
    options: list[ApprovalOption]
    connection_epoch: int
    started_at_ms: int | None
    responded: bool = False
    questions: list[dict] | None = None

    def public_dict(self) -> dict[str, Any]:
        return {
            "requestId": self.key,
            "questions": self.questions,
            "threadId": self.thread_id,
            "turnId": self.turn_id,
            "itemId": self.item_id,
            "method": self.method,
            "kind": self.kind,
            "title": self.title,
            "command": self.command,
            "cwd": self.cwd,
            "reason": self.reason,
            "grantRoot": self.grant_root,
            "permissionsPreview": self.permissions_preview,
            "options": [opt.public_dict() for opt in self.options],
            "connectionEpoch": self.connection_epoch,
            "startedAtMs": self.started_at_ms,
            "responded": self.responded,
        }


def _command_decision_option(decision: Any, idx: int) -> ApprovalOption | None:
    if isinstance(decision, str):
        mapping = {
            "accept": ("accept", "允许一次", "primary"),
            "acceptForSession": ("accept_session", "本会话允许", "secondary"),
            "decline": ("decline", "拒绝", "danger"),
            "cancel": ("cancel", "拒绝并中断", "danger"),
        }
        if decision in mapping:
            oid, label, style = mapping[decision]
            return ApprovalOption(
                id=oid,
                label=label,
                style=style,
                payload={"decision": decision},
            )
        return ApprovalOption(
            id=f"decision_{idx}",
            label=decision,
            style="secondary",
            payload={"decision": decision},
        )
    if isinstance(decision, dict):
        if "acceptWithExecpolicyAmendment" in decision:
            amend = decision["acceptWithExecpolicyAmendment"].get("execpolicy_amendment", [])
            rule = json.dumps(amend, ensure_ascii=False)
            label = f"按规则长期允许 ({rule})" if rule else "按规则长期允许"
            return ApprovalOption(
                id=f"execpolicy_{idx}",
                label=label,
                style="secondary",
                payload={"decision": decision},
            )
        if "applyNetworkPolicyAmendment" in decision:
            npa = decision["applyNetworkPolicyAmendment"].get("network_policy_amendment", {})
            action = str(npa.get("action") or "")
            host = str(npa.get("host") or "")
            is_allow = action.lower() == "allow"
            label = f"{'允许' if is_allow else '拒绝'}访问 {host}".strip()
            return ApprovalOption(
                id=f"netpolicy_{idx}",
                label=label,
                style="secondary" if is_allow else "danger",
                payload={"decision": decision},
            )
    return None


def normalize_approval(
    raw_id: Any,
    method: str,
    params: dict[str, Any],
    connection_epoch: int,
) -> PendingApproval | None:
    if method not in (
        "item/tool/requestUserInput",
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
        "item/permissions/requestApproval",
    ):
        return None

    thread_id = str(params.get("threadId") or "")
    if not thread_id:
        return None

    key = request_id_key(raw_id)
    turn_id = str(params["turnId"]) if params.get("turnId") else None
    item_id = str(params["itemId"]) if params.get("itemId") else None
    started_at_ms = params.get("startedAtMs")
    reason = str(params["reason"]) if params.get("reason") else None
    cwd = str(params["cwd"]) if params.get("cwd") else None
    command = str(params["command"]) if params.get("command") else None
    grant_root = str(params["grantRoot"]) if params.get("grantRoot") else None
    permissions_preview: str | None = None
    options: list[ApprovalOption] = []

    questions = None
    if method == "item/tool/requestUserInput":
        kind = "question"
        title = "待回复"
        questions = question_list(params.get("questions"), native=True)
        if not questions:
            return None
    elif method == "item/commandExecution/requestApproval":
        kind = "command"
        title = "命令执行审批"
        details = {
            key: params[key]
            for key in ("additionalPermissions", "networkApprovalContext")
            if params.get(key)
        }
        if details:
            permissions_preview = json.dumps(details, ensure_ascii=False, indent=2)
        raw_decisions = params.get("availableDecisions")
        if isinstance(raw_decisions, list):
            for idx, dec in enumerate(raw_decisions):
                opt = _command_decision_option(dec, idx)
                if opt is not None:
                    options.append(opt)
        else:
            options = [
                ApprovalOption("accept", "允许一次", "primary", {"decision": "accept"}),
                ApprovalOption("decline", "拒绝", "danger", {"decision": "decline"}),
                ApprovalOption("cancel", "拒绝并中断", "danger", {"decision": "cancel"}),
            ]
    elif method == "item/fileChange/requestApproval":
        kind = "file_change"
        title = "文件修改审批"
        options = [
            ApprovalOption("accept", "允许一次", "primary", {"decision": "accept"}),
            ApprovalOption(
                "accept_session", "本会话允许", "secondary", {"decision": "acceptForSession"}
            ),
            ApprovalOption("decline", "拒绝", "danger", {"decision": "decline"}),
            ApprovalOption("cancel", "拒绝并中断", "danger", {"decision": "cancel"}),
        ]
    else:
        kind = "permissions"
        title = "额外权限审批"
        requested_perms = params.get("permissions") or {}
        permissions_preview = json.dumps(requested_perms, ensure_ascii=False, indent=2)
        options = [
            ApprovalOption(
                "grant_turn",
                "本轮允许",
                "primary",
                {"permissions": requested_perms, "scope": "turn"},
            ),
            ApprovalOption(
                "grant_session",
                "本会话允许",
                "secondary",
                {"permissions": requested_perms, "scope": "session"},
            ),
            ApprovalOption(
                "deny",
                "拒绝",
                "danger",
                {"permissions": {}, "scope": "turn"},
            ),
        ]

    return PendingApproval(
        key=key,
        raw_request_id=raw_id,
        thread_id=thread_id,
        turn_id=turn_id,
        item_id=item_id,
        method=method,
        kind=kind,
        title=title,
        command=command,
        cwd=cwd,
        reason=reason,
        grant_root=grant_root,
        permissions_preview=permissions_preview,
        options=options,
        connection_epoch=connection_epoch,
        started_at_ms=started_at_ms if isinstance(started_at_ms, int) else None,
        questions=questions,
    )
