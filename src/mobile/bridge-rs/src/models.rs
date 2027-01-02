//! Data normalization models for Righty Mobile.

use crate::media::{attachment_label_re, is_image, item_sources, markdown_images, public_files};
use crate::{Error, Result};
use regex::Regex;
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::PathBuf;
use std::sync::OnceLock;

fn plugin_path_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^plugin://([^@/]+)@righty$").unwrap())
}

fn browser_activity_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r#"^ {0,3}::browser-complete\{title="((?:[^"\\\r\n]|\\.)*)"\}\s*$"#).unwrap()
    })
}

fn ansi_csi_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\x1b\[[0-?]*[ -/]*[@-~]").unwrap())
}

fn control_chars_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]").unwrap())
}

fn reply_tag_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?s)^\s*<send_user_message_question_reply>(.*)</send_user_message_question_reply>\s*$",
        )
        .unwrap()
    })
}

fn is_failed_status(s: &str) -> bool {
    matches!(
        s,
        "failed" | "error" | "interrupted" | "cancelled" | "timed_out"
    )
}

fn s(v: Option<&Value>) -> &str {
    v.and_then(Value::as_str).unwrap_or("")
}

fn value_to_str(v: &Value) -> String {
    match v {
        Value::Null => String::new(),
        Value::String(s) => s.clone(),
        Value::Bool(b) => if *b { "True" } else { "False" }.into(),
        other => other.to_string(),
    }
}

fn truncate_chars(text: &str, limit: usize) -> String {
    if text.chars().count() > limit {
        let mut out: String = text.chars().take(limit).collect();
        out.push('…');
        out
    } else {
        text.to_string()
    }
}

fn tail_chars(text: &str, limit: usize) -> &str {
    let count = text.chars().count();
    if count <= limit {
        return text;
    }
    let start = text
        .char_indices()
        .nth(count - limit)
        .map(|(i, _)| i)
        .unwrap_or(0);
    &text[start..]
}

fn stringify_preview(value: Option<&Value>, limit: usize) -> String {
    let Some(v) = value else {
        return String::new();
    };
    let text = match v {
        Value::Null => return String::new(),
        Value::String(s) => s.clone(),
        other => serde_json::to_string_pretty(other).unwrap_or_else(|_| other.to_string()),
    };
    truncate_chars(&text, limit)
}

fn command_preview(value: &str) -> String {
    let recent = tail_chars(value, 4096);
    let stripped = ansi_csi_re().replace_all(recent, "");
    let normalized = stripped.replace('\r', "\n");
    let cleaned = control_chars_re().replace_all(&normalized, "");
    tail_chars(&cleaned, 1200).to_string()
}

pub fn input(text: &str, bot: Option<&Value>, files: &[PathBuf]) -> Result<Value> {
    let mut body = text.trim().to_string();
    let mut images: Vec<Value> = Vec::new();
    for path in files {
        if is_image(path) {
            images.push(json!({"type": "localImage", "path": path.to_string_lossy()}));
        } else {
            let name = path
                .file_name()
                .and_then(|n| n.to_str())
                .unwrap_or("attachment");
            body.push_str(&format!("\n\n[附件：{name}](<{}>)", path.to_string_lossy()));
        }
    }
    let body = body.trim().to_string();
    let body = if body.is_empty() && !images.is_empty() {
        "请查看图片。".to_string()
    } else {
        body
    };
    if body.is_empty() {
        return Err(Error::new(400, "invalid_input", "消息内容不能为空。"));
    }
    let Some(bot_val) = bot else {
        let mut out = vec![json!({"type": "text", "text": body, "text_elements": []})];
        out.extend(images);
        return Ok(Value::Array(out));
    };
    let bot_id = bot_val
        .get("id")
        .map(value_to_str)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| Error::new(400, "invalid_input", "无效的机器人配置。"))?;
    let display = bot_val
        .get("displayName")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .unwrap_or(&bot_id)
        .to_string();
    let plugin_uri = format!("plugin://{bot_id}@righty");
    let marker = format!("[@{display}]({plugin_uri})");
    let full_text = if body.contains(&plugin_uri) {
        body
    } else {
        format!("{marker} {body}")
    };
    let mut out = vec![
        json!({"type": "text", "text": full_text, "text_elements": []}),
        json!({"type": "mention", "name": display, "path": plugin_uri}),
    ];
    out.extend(images);
    Ok(Value::Array(out))
}

fn normalize_user_input_list(items: Option<&Vec<Value>>) -> (String, Vec<Value>) {
    let mut texts: Vec<String> = Vec::new();
    let mut mentions: Vec<Value> = Vec::new();
    let mut seen_paths: HashSet<String> = HashSet::new();

    if let Some(arr) = items {
        for entry in arr {
            let Some(obj) = entry.as_object() else {
                continue;
            };
            match s(obj.get("type")) {
                "text" => {
                    let txt = obj.get("text").map(value_to_str).unwrap_or_default();
                    if !txt.is_empty() {
                        texts.push(
                            attachment_label_re()
                                .replace_all(&txt, "📎 $1")
                                .into_owned(),
                        );
                    }
                }
                "mention" => {
                    let path = obj.get("path").map(value_to_str).unwrap_or_default();
                    let name = obj
                        .get("name")
                        .map(value_to_str)
                        .filter(|n| !n.is_empty())
                        .unwrap_or_else(|| path.clone());
                    if !path.is_empty() && seen_paths.insert(path.clone()) {
                        let bot_id = plugin_path_re()
                            .captures(&path)
                            .and_then(|c| c.get(1))
                            .map(|m| m.as_str().to_string());
                        let is_righty = bot_id.is_some();
                        mentions.push(json!({
                            "name": name,
                            "path": path,
                            "botId": bot_id,
                            "isRighty": is_righty,
                            "stage": "mentioned",
                            "label": format!("已发出引用 @{name}"),
                        }));
                    }
                }
                "image" => texts.push("[图片]".into()),
                "localImage" => texts.push("[本地图片]".into()),
                _ => {}
            }
        }
    }
    (texts.join("\n").trim().to_string(), mentions)
}

fn extract_mcp_json_payload(result: Option<&Value>) -> Option<Value> {
    let obj = result?.as_object()?;
    if let Some(sc) = obj.get("structuredContent").filter(|v| v.is_object()) {
        return Some(sc.clone());
    }
    if let Some(content) = obj.get("content").and_then(Value::as_array) {
        for block in content {
            if block.get("type").and_then(Value::as_str) == Some("text")
                && let Some(raw) = block.get("text").and_then(Value::as_str)
            {
                let trimmed = raw.trim();
                if trimmed.starts_with('{')
                    && trimmed.ends_with('}')
                    && let Ok(parsed @ Value::Object(_)) = serde_json::from_str::<Value>(trimmed)
                {
                    return Some(parsed);
                }
            }
        }
    }
    if obj.get("status").and_then(Value::as_str).is_some() {
        return Some(Value::Object(obj.clone()));
    }
    None
}

fn build_righty_status(item: &Value) -> Option<Value> {
    let server = s(item.get("server"));
    let bot_id = server.strip_prefix("righty-")?;
    let tool = s(item.get("tool"));
    let raw_status = s(item.get("status"));
    let error = item.get("error").filter(|v| !v.is_null());
    let result = item.get("result");
    let payload = extract_mcp_json_payload(result);
    let is_error_flag = result
        .and_then(|r| r.get("isError"))
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let payload_status = payload
        .as_ref()
        .and_then(|p| p.get("status"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_ascii_lowercase();
    let worker_run_id = payload
        .as_ref()
        .and_then(|p| {
            p.get("worker_run_id")
                .or_else(|| p.get("workerRunId"))
                .or_else(|| p.get("run_id"))
        })
        .cloned()
        .unwrap_or(Value::Null);

    if raw_status == "inProgress" {
        return Some(json!({
            "botId": bot_id,
            "tool": tool,
            "status": raw_status,
            "stage": "tool_running",
            "label": "已调用工具，执行中",
            "detail": Value::Null,
            "workerRunId": worker_run_id,
        }));
    }

    let truthy_error = error.is_some_and(|e| match e {
        Value::Bool(false) => false,
        Value::String(st) => !st.is_empty(),
        Value::Object(m) => !m.is_empty(),
        Value::Array(a) => !a.is_empty(),
        _ => true,
    });

    if truthy_error || is_error_flag || raw_status == "failed" || is_failed_status(&payload_status)
    {
        let detail = if let Some(err) = error.filter(|_| truthy_error) {
            if let Some(msg) = err.get("message").and_then(Value::as_str) {
                Value::String(msg.to_string())
            } else {
                Value::String(value_to_str(err))
            }
        } else if let Some(p) = payload.as_ref() {
            let d = p
                .get("error")
                .filter(|v| !v.is_null() && v.as_str() != Some(""))
                .or_else(|| {
                    p.get("message")
                        .filter(|v| !v.is_null() && v.as_str() != Some(""))
                })
                .or_else(|| {
                    p.get("summary")
                        .filter(|v| !v.is_null() && v.as_str() != Some(""))
                })
                .map(value_to_str)
                .unwrap_or_else(|| payload_status.clone());
            Value::String(d)
        } else {
            Value::Null
        };
        let status = if !raw_status.is_empty() {
            raw_status
        } else if !payload_status.is_empty() {
            &payload_status
        } else {
            "failed"
        };
        return Some(json!({
            "botId": bot_id,
            "tool": tool,
            "status": status,
            "stage": "bot_failed",
            "label": "机器人执行失败",
            "detail": detail,
            "workerRunId": worker_run_id,
        }));
    }

    if payload_status == "requires_host_execution" {
        return Some(json!({
            "botId": bot_id,
            "tool": tool,
            "status": payload_status,
            "stage": "tool_returned",
            "label": "工具已返回，等待宿主执行",
            "detail": Value::Null,
            "workerRunId": worker_run_id,
        }));
    }

    if raw_status == "completed" && payload_status != "completed" {
        let status = if payload_status.is_empty() {
            raw_status
        } else {
            &payload_status
        };
        return Some(json!({
            "botId": bot_id,
            "tool": tool,
            "status": status,
            "stage": "tool_returned",
            "label": "工具已返回，尚未确认机器人完成",
            "detail": Value::Null,
            "workerRunId": worker_run_id,
        }));
    }

    if raw_status == "completed" {
        return Some(json!({
            "botId": bot_id,
            "tool": tool,
            "status": raw_status,
            "stage": "bot_succeeded",
            "label": "机器人执行成功",
            "detail": Value::Null,
            "workerRunId": worker_run_id,
        }));
    }

    let status = if raw_status.is_empty() {
        "unknown"
    } else {
        raw_status
    };
    Some(json!({
        "botId": bot_id,
        "tool": tool,
        "status": status,
        "stage": "tool_called",
        "label": "已调用工具",
        "detail": Value::Null,
        "workerRunId": worker_run_id,
    }))
}

pub(crate) fn question_list(value: Option<&Value>, native: bool) -> Vec<Value> {
    let Some(arr) = value.and_then(Value::as_array) else {
        return Vec::new();
    };
    if arr.is_empty() || arr.len() > 32 {
        return Vec::new();
    }
    let mut result = Vec::with_capacity(arr.len());
    for q in arr {
        let Some(obj) = q.as_object() else {
            return Vec::new();
        };
        let title = obj
            .get(if native { "question" } else { "title" })
            .and_then(Value::as_str)
            .unwrap_or("");
        if title.trim().is_empty() {
            return Vec::new();
        }
        let options = match obj.get("options") {
            None | Some(Value::Null) => &[][..],
            Some(Value::Array(a)) => a.as_slice(),
            Some(_) => return Vec::new(),
        };
        let id_val = if native {
            match obj.get("id").and_then(Value::as_str) {
                Some(id) if !id.is_empty() => Value::String(id.to_string()),
                _ => return Vec::new(),
            }
        } else {
            Value::Null
        };
        let mut choices = Vec::with_capacity(options.len());
        for opt in options {
            let (label, desc) = if native && let Some(o) = opt.as_object() {
                (
                    o.get("label").and_then(Value::as_str).unwrap_or(""),
                    o.get("description").map(value_to_str).unwrap_or_default(),
                )
            } else if let Some(l) = opt.as_str() {
                (l, String::new())
            } else {
                return Vec::new();
            };
            if label.trim().is_empty() {
                return Vec::new();
            }
            choices.push(json!({"label": label, "description": desc}));
        }
        let is_other = !native
            || choices.is_empty()
            || obj.get("isOther").and_then(Value::as_bool).unwrap_or(false);
        let is_secret = native
            && obj
                .get("isSecret")
                .and_then(Value::as_bool)
                .unwrap_or(false);
        result.push(json!({
            "title": title,
            "options": choices,
            "other": is_other,
            "secret": is_secret,
            "id": id_val,
        }));
    }
    result
}

pub(crate) fn reply_ids(text: &str) -> HashSet<String> {
    let mut ids = HashSet::new();
    let Some(cap) = reply_tag_re().captures(text) else {
        return ids;
    };
    let Ok(Value::Array(answers)) = serde_json::from_str::<Value>(cap.get(1).unwrap().as_str())
    else {
        return ids;
    };
    for ans in answers {
        let Some(qid_str) = ans.get("questionItemId").and_then(Value::as_str) else {
            return HashSet::new();
        };
        let Ok(Value::Array(key)) = serde_json::from_str::<Value>(qid_str) else {
            return HashSet::new();
        };
        if key.len() == 3
            && key[0].as_str() == Some("request_user_input_async")
            && let Some(call_id) = key[1].as_str()
        {
            ids.insert(call_id.to_string());
        }
    }
    ids
}

pub fn mark_answered(turns: &mut [Value]) {
    let mut asks: HashMap<String, (usize, usize)> = HashMap::new();
    let mut answered_keys: Vec<String> = Vec::new();

    for (ti, turn) in turns.iter().enumerate() {
        let Some(items) = turn.get("items").and_then(Value::as_array) else {
            continue;
        };
        for (ii, item) in items.iter().enumerate() {
            let has_questions = item
                .get("questions")
                .and_then(Value::as_array)
                .is_some_and(|a| !a.is_empty());
            if has_questions && let Some(id) = item.get("id").and_then(Value::as_str) {
                asks.insert(id.to_string(), (ti, ii));
            }
            if item.get("type").and_then(Value::as_str) == Some("userMessage") {
                let text = s(item.get("text"));
                for key in reply_ids(text) {
                    if asks.contains_key(&key) {
                        answered_keys.push(key);
                    }
                }
            }
        }
    }

    for key in answered_keys {
        if let Some(&(ti, ii)) = asks.get(&key)
            && let Some(item) = turns
                .get_mut(ti)
                .and_then(|t| t.get_mut("items"))
                .and_then(Value::as_array_mut)
                .and_then(|a| a.get_mut(ii))
                .and_then(Value::as_object_mut)
        {
            item.insert("answered".into(), Value::Bool(true));
        }
    }
}

pub fn item(raw: &Value) -> Value {
    let itype = raw
        .get("type")
        .and_then(Value::as_str)
        .filter(|t| !t.is_empty())
        .unwrap_or("unknown");
    let item_id = raw.get("id").map(value_to_str).unwrap_or_default();

    match itype {
        "userMessage" => {
            let (text, mentions) =
                normalize_user_input_list(raw.get("content").and_then(Value::as_array));
            json!({
                "id": item_id,
                "type": itype,
                "text": text,
                "mentions": mentions,
                "clientId": raw.get("clientId").cloned().unwrap_or(Value::Null),
                "imageCount": item_sources(raw).len(),
                "files": public_files(raw),
            })
        }
        "imageGeneration" | "imageView" => {
            let failed = raw.get("failure").is_some_and(|v| {
                !v.is_null() && v.as_bool() != Some(false) && v.as_str() != Some("")
            });
            json!({
                "type": itype,
                "id": item_id,
                "status": raw.get("status").cloned().unwrap_or(Value::Null),
                "imageCount": if failed { 0 } else { 1 },
            })
        }
        "agentMessage" => {
            let text = s(raw.get("text"));
            let phase = raw.get("phase").cloned().unwrap_or(Value::Null);
            let questions = question_list(raw.get("questions"), false);
            if !questions.is_empty() && !item_id.is_empty() {
                return json!({
                    "id": item_id,
                    "type": itype,
                    "phase": phase,
                    "text": text,
                    "questions": questions,
                    "markdownImages": [],
                });
            }
            if let Some(cap) = browser_activity_re().captures(text) {
                let title = cap.get(1).unwrap().as_str().replace("\\\"", "\"");
                let label = if title
                    .to_ascii_lowercase()
                    .contains("browser access unavailable")
                {
                    "浏览器不可用"
                } else {
                    "浏览器操作结束"
                };
                return json!({
                    "id": item_id,
                    "type": itype,
                    "phase": phase,
                    "text": label,
                    "browserActivity": title,
                    "markdownImages": [],
                });
            }
            json!({
                "id": item_id,
                "type": itype,
                "text": text,
                "phase": phase,
                "markdownImages": markdown_images(text),
                "files": public_files(raw),
            })
        }
        "mcpToolCall" => {
            let righty_status = build_righty_status(raw).unwrap_or(Value::Null);
            let mut preview = stringify_preview(raw.get("result"), 1000);
            let raw_err = raw.get("error").filter(|v| !v.is_null());
            let mut error = raw_err.and_then(|e| {
                let st = stringify_preview(Some(e), 600);
                if st.is_empty() { None } else { Some(st) }
            });
            let mut failure: Option<&str> = None;
            if s(raw.get("status")) == "failed" && s(raw.get("server")) == "cua_repl" {
                let combined = format!("{}{}", error.as_deref().unwrap_or(""), preview);
                if combined.contains("Sky Computer Use native pipe startup failed") {
                    failure = Some("电脑控制连接失败");
                    error = Some("Mac 未能启动电脑控制通道，浏览器或桌面操作未执行。".into());
                    preview.clear();
                } else if combined.contains("native pipe closed before response") {
                    failure = Some("桌面工具连接中断");
                    error = Some("Mac 的桌面工具连接已中断，请在桌面版核对操作结果。".into());
                    preview.clear();
                }
            }
            json!({
                "id": item_id,
                "type": itype,
                "server": s(raw.get("server")),
                "tool": s(raw.get("tool")),
                "status": s(raw.get("status")),
                "durationMs": raw.get("durationMs").cloned().unwrap_or(Value::Null),
                "argumentsPreview": stringify_preview(raw.get("arguments"), 400),
                "resultPreview": preview,
                "error": error,
                "failureLabel": failure,
                "rightyStatus": righty_status,
            })
        }
        "commandExecution" => json!({
            "id": item_id,
            "type": itype,
            "command": s(raw.get("command")),
            "cwd": s(raw.get("cwd")),
            "status": s(raw.get("status")),
            "exitCode": raw.get("exitCode").cloned().unwrap_or(Value::Null),
            "durationMs": raw.get("durationMs").cloned().unwrap_or(Value::Null),
            "outputPreview": command_preview(s(raw.get("aggregatedOutput"))),
        }),
        "fileChange" => {
            let changes = raw
                .get("changes")
                .and_then(Value::as_array)
                .map(Vec::as_slice)
                .unwrap_or(&[]);
            let paths: Vec<String> = changes
                .iter()
                .take(20)
                .filter_map(|ch| {
                    let p = ch.get("path").and_then(Value::as_str).unwrap_or("");
                    if p.is_empty() {
                        None
                    } else {
                        Some(p.to_string())
                    }
                })
                .collect();
            let patches: Vec<Value> = changes
                .iter()
                .take(10)
                .filter_map(|ch| {
                    let diff = ch.get("diff")?;
                    let diff_preview = stringify_preview(Some(diff), 8000);
                    if diff_preview.is_empty() {
                        return None;
                    }
                    Some(json!({
                        "path": s(ch.get("path")),
                        "diff": diff_preview,
                    }))
                })
                .collect();
            json!({
                "id": item_id,
                "type": itype,
                "status": s(raw.get("status")),
                "paths": paths,
                "files": public_files(raw),
                "changeCount": changes.len(),
                "patches": patches,
            })
        }
        "reasoning" => {
            let text = match raw.get("summary") {
                Some(Value::Array(arr)) => arr
                    .iter()
                    .map(value_to_str)
                    .filter(|x| !x.is_empty())
                    .collect::<Vec<_>>()
                    .join("\n"),
                Some(other) => value_to_str(other),
                None => String::new(),
            };
            json!({
                "id": item_id,
                "type": itype,
                "text": text.trim(),
            })
        }
        "plan" => json!({
            "id": item_id,
            "type": itype,
            "text": s(raw.get("text")),
        }),
        "webSearch" => json!({
            "id": item_id,
            "type": itype,
            "query": s(raw.get("query")),
        }),
        _ => json!({
            "id": item_id,
            "type": itype,
            "status": raw.get("status").cloned().unwrap_or(Value::Null),
        }),
    }
}

pub fn turn(raw: &Value) -> Value {
    let items: Vec<Value> = raw
        .get("items")
        .and_then(Value::as_array)
        .map(|arr| arr.iter().filter(|i| i.is_object()).map(item).collect())
        .unwrap_or_default();
    json!({
        "id": s(raw.get("id")),
        "status": s(raw.get("status")),
        "items": items,
        "durationMs": raw.get("durationMs").cloned().unwrap_or(Value::Null),
        "error": raw.get("error").cloned().unwrap_or(Value::Null),
    })
}

pub(crate) fn queue_text_parts(inputs: &[Value]) -> Option<(String, String, String)> {
    let texts: Vec<&Value> = inputs
        .iter()
        .filter(|e| e.get("type").and_then(Value::as_str) == Some("text"))
        .collect();
    if texts.len() != 1 {
        return None;
    }
    let has_elems = |k: &str| {
        texts[0]
            .get(k)
            .and_then(Value::as_array)
            .is_some_and(|a| !a.is_empty())
    };
    if has_elems("text_elements") || has_elems("textElements") {
        return None;
    }
    let mut body = s(texts[0].get("text")).to_string();
    let mut prefix = String::new();
    for entry in inputs {
        if entry.get("type").and_then(Value::as_str) == Some("mention") {
            let marker = format!("[@{}]({})", s(entry.get("name")), s(entry.get("path")));
            if let Some(rest) = body.strip_prefix(&marker) {
                prefix = format!("{marker} ");
                body = rest.trim_start().to_string();
            }
        }
    }
    let mut suffix = String::new();
    let re = attachment_label_re();
    while let Some(m) = re.find_iter(&body).find(|m| m.end() == body.len()) {
        suffix = format!("\n\n{}{suffix}", m.as_str());
        body = body[..m.start()].trim_end().to_string();
    }
    if re.is_match(&body) {
        return None;
    }
    Some((prefix, body, suffix))
}

fn canonicalize_json(v: &Value) -> Value {
    match v {
        Value::Object(m) => {
            let sorted: BTreeMap<String, Value> = m
                .iter()
                .map(|(k, val)| (k.clone(), canonicalize_json(val)))
                .collect();
            let mut out = Map::new();
            for (k, val) in sorted {
                out.insert(k, val);
            }
            Value::Object(out)
        }
        Value::Array(a) => Value::Array(a.iter().map(canonicalize_json).collect()),
        other => other.clone(),
    }
}

pub fn queued(raw: &Value) -> Value {
    let inputs = raw
        .get("input")
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[]);
    let (text, mentions) = normalize_user_input_list(Some(&inputs.to_vec()));
    let edit_text = queue_text_parts(inputs).map(|(_, body, _)| body);
    let canonical = serde_json::to_string(&canonicalize_json(&Value::Array(inputs.to_vec())))
        .unwrap_or_else(|_| "[]".into());
    let revision = hex::encode(Sha256::digest(canonical.as_bytes()));
    json!({
        "id": s(raw.get("id")),
        "clientUserMessageId": s(raw.get("clientUserMessageId")),
        "text": text,
        "mentions": mentions,
        "editText": edit_text,
        "revision": revision,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn builds_user_input_with_images_files_and_bot() {
        let tmp = tempfile::tempdir().unwrap();
        let img = tmp.path().join("pic.png");
        fs::write(&img, b"\x89PNG\r\n\x1a\n1234").unwrap();
        let doc = tmp.path().join("notes.txt");
        fs::write(&doc, b"hello").unwrap();

        assert!(input("   ", None, &[]).is_err());

        let only_img = input("", None, std::slice::from_ref(&img)).unwrap();
        assert_eq!(only_img[0]["text"], "请查看图片。");
        assert_eq!(only_img[1]["type"], "localImage");

        let bot = json!({"id": "tasker", "displayName": "Tasker"});
        let with_bot = input("运行", Some(&bot), &[doc]).unwrap();
        let arr = with_bot.as_array().unwrap();
        assert!(
            arr[0]["text"]
                .as_str()
                .unwrap()
                .starts_with("[@Tasker](plugin://tasker@righty) 运行")
        );
        assert!(
            arr[0]["text"]
                .as_str()
                .unwrap()
                .contains("[附件：notes.txt](<")
        );
        assert_eq!(arr[1]["type"], "mention");
        assert_eq!(arr[1]["path"], "plugin://tasker@righty");
    }

    #[test]
    fn normalizes_agent_messages_questions_and_browser_activity() {
        let q = item(&json!({
            "id": "ask-1",
            "type": "agentMessage",
            "text": "请选择",
            "questions": [{"title": "方向", "options": ["A", "B"]}],
        }));
        assert_eq!(q["questions"][0]["title"], "方向");
        assert_eq!(q["questions"][0]["options"][0]["label"], "A");

        let mut turns = vec![json!({
            "id": "t1",
            "items": [
                q,
                item(&json!({
                    "id": "u1",
                    "type": "userMessage",
                    "content": [{
                        "type": "text",
                        "text": r#"<send_user_message_question_reply>[{"questionItemId":"[\"request_user_input_async\",\"ask-1\",0]","answer":"A"}]</send_user_message_question_reply>"#,
                    }],
                })),
            ],
        })];
        mark_answered(&mut turns);
        assert_eq!(turns[0]["items"][0]["answered"], true);

        let br = item(&json!({
            "id": "b1",
            "type": "agentMessage",
            "text": r#"::browser-complete{title="Checked \"docs\""}"#,
        }));
        assert_eq!(br["text"], "浏览器操作结束");
        assert_eq!(br["browserActivity"], r#"Checked "docs""#);
    }

    #[test]
    fn normalizes_command_preview_and_mcp_status() {
        let long_out = format!("{}hello \x1b[32mworld\x1b[0m\r\n", "x".repeat(5000));
        let cmd = item(&json!({
            "id": "c1",
            "type": "commandExecution",
            "command": "echo",
            "status": "completed",
            "aggregatedOutput": long_out,
        }));
        let out = cmd["outputPreview"].as_str().unwrap();
        assert_eq!(out.chars().count(), 1200);
        assert!(!out.contains('\x1b'));
        assert!(out.ends_with("hello world\n\n"));

        let mcp = item(&json!({
            "id": "m1",
            "type": "mcpToolCall",
            "server": "righty-tasker",
            "tool": "run",
            "status": "completed",
            "result": {"structuredContent": {"status": "completed", "worker_run_id": "wr-1"}},
        }));
        assert_eq!(mcp["rightyStatus"]["stage"], "bot_succeeded");
        assert_eq!(mcp["rightyStatus"]["workerRunId"], "wr-1");

        let cua = item(&json!({
            "id": "m2",
            "type": "mcpToolCall",
            "server": "cua_repl",
            "tool": "act",
            "status": "failed",
            "error": "Sky Computer Use native pipe startup failed",
        }));
        assert_eq!(cua["failureLabel"], "电脑控制连接失败");
        assert_eq!(cua["resultPreview"], "");
    }

    #[test]
    fn normalizes_queued_edit_text_and_revision() {
        let raw = json!({
            "id": "q-1",
            "clientUserMessageId": "cid-1",
            "input": [{
                "type": "text",
                "text": "old\n\n[附件：doc.txt](</tmp/s/uploads/aa-bb/0123456789abcdef0123456789abcdef/doc.txt>)",
            }],
        });
        let q = queued(&raw);
        assert_eq!(q["editText"], "old");
        assert_eq!(q["revision"].as_str().unwrap().len(), 64);
        assert!(q["text"].as_str().unwrap().contains("📎 doc.txt"));
        assert!(!q.to_string().contains("/uploads/"));
    }

    #[test]
    fn normalizes_turn_and_unicode_truncation() {
        let raw = json!({
            "id": "turn-1",
            "status": "completed",
            "items": [{"id": "r1", "type": "reasoning", "summary": ["思考1", "思考2"]}],
        });
        let t = turn(&raw);
        assert_eq!(t["items"][0]["text"], "思考1\n思考2");

        let long_zh = "中文".repeat(600);
        let preview = stringify_preview(Some(&Value::String(long_zh)), 100);
        assert_eq!(preview.chars().count(), 101);
        assert!(preview.ends_with('…'));
    }
}
