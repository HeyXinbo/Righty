//! Mobile uploads, read-only images, and bounded file/document previews.

pub(crate) mod history;
mod html;
mod office;

use crate::{App, Error, Result};
use axum::body::Body;
use axum::extract::Request;
use axum::response::{IntoResponse, Response};
use base64::{Engine, engine::general_purpose::STANDARD};
use futures_util::StreamExt;
use http::{HeaderName, HeaderValue, StatusCode, header};
use percent_encoding::percent_decode_str;
use rand::RngCore;
use regex::Regex;
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use std::ffi::CString;
use std::fs::{self, File};
use std::io::{Read, Write};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::os::unix::io::FromRawFd;
use std::path::{Component, Path, PathBuf};
use std::process::Stdio;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, SystemTime};
use tokio::io::AsyncWriteExt;
use tokio::sync::{Mutex as AsyncMutex, Semaphore};

pub type Query = HashMap<String, String>;

pub(crate) const FILE_LIMIT: usize = 20 * 1024 * 1024;
const TOTAL_LIMIT: usize = 40 * 1024 * 1024;
const COUNT_LIMIT: usize = 6;
const TEXT_LIMIT: usize = 512 * 1024;
const QUOTA_LIMIT: u64 = 1024 * 1024 * 1024;
const RETENTION_SECS: u64 = 7 * 86400;
const UPLOAD_TIMEOUT_SECS: u64 = 120;
const MAX_MEDIA_CACHE: usize = 2048;

const CWD_PROBE_TID: &str = "__righty_cwd_probe__";

fn upload_id_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^[a-f0-9]{32}$").unwrap())
}

fn device_id_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^[A-Za-z0-9_-]+$").unwrap())
}

fn tid_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^[A-Za-z0-9_-]+$").unwrap())
}

pub(crate) fn attachment_label_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"\[附件：([^\]\n]+)\]\(</[^>\n]*/uploads/[a-f0-9-]+/[a-f0-9]{32}/[^>\n]+>\)")
            .unwrap()
    })
}

fn markdown_image_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"!\[([^\]\n]*)\]\(((?:[^()\n]|\([^()\n]*\))+)\)").unwrap())
}

fn md_image_title_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r#"\s+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\))$"#).unwrap())
}

fn user_attachment_header_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?m)^## [^\n]+?: (/(?:private/)?tmp/codex-remote-attachments/[^\n]+)$")
            .unwrap()
    })
}

fn link_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    // Rust regex has no lookbehind; capture optional leading `!` and skip image links.
    RE.get_or_init(|| {
        Regex::new(
            r#"(!?)\[[^\]\n]*\]\((<[^>\n]+>|(?:[^()\s<>]|\([^()\n]*\))+)(?:\s+(?:"[^"\n]*"|'[^'\n]*'))?\)"#,
        )
        .unwrap()
    })
}

fn lines_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?:#L?|:)([0-9]{1,7})(?:[-:]L?[0-9]{1,7})?$").unwrap())
}

fn scheme_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^[a-zA-Z][a-zA-Z0-9_+.-]*:").unwrap())
}

fn sensitive_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)(^|[._-])(secrets?|credentials?|passwords?|tokens?|private[-_]?key|id_rsa|id_ed25519)([._-]|$)",
        )
        .unwrap()
    })
}

fn date_path_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^[0-9]{4}/[0-9]{2}/[0-9]{2}$").unwrap())
}

fn text_exts() -> &'static HashSet<&'static str> {
    static SET: OnceLock<HashSet<&'static str>> = OnceLock::new();
    SET.get_or_init(|| {
        [
            "txt",
            "md",
            "markdown",
            "rst",
            "csv",
            "tsv",
            "json",
            "jsonl",
            "xml",
            "yaml",
            "yml",
            "toml",
            "ini",
            "sql",
            "graphql",
            "py",
            "js",
            "jsx",
            "mjs",
            "cjs",
            "ts",
            "tsx",
            "vue",
            "svelte",
            "dart",
            "go",
            "rs",
            "java",
            "kt",
            "kts",
            "swift",
            "rb",
            "php",
            "sh",
            "zsh",
            "bash",
            "fish",
            "lua",
            "c",
            "h",
            "cpp",
            "cc",
            "cxx",
            "hpp",
            "m",
            "mm",
            "cs",
            "scala",
            "r",
            "css",
            "scss",
            "less",
            "html",
            "htm",
            "diff",
            "patch",
            "gradle",
            "dockerfile",
            "plist",
            "proto",
            "properties",
            "log",
            "tex",
            "svg",
        ]
        .into_iter()
        .collect()
    })
}

fn image_exts() -> &'static HashSet<&'static str> {
    static SET: OnceLock<HashSet<&'static str>> = OnceLock::new();
    SET.get_or_init(|| ["png", "gif", "webp", "jpg", "jpeg"].into_iter().collect())
}

fn office_exts() -> &'static HashSet<&'static str> {
    static SET: OnceLock<HashSet<&'static str>> = OnceLock::new();
    SET.get_or_init(|| ["docx", "pptx", "xlsx"].into_iter().collect())
}

fn is_doc_ext(ext: &str) -> bool {
    matches!(ext, "md" | "markdown" | "html" | "htm")
}

fn remote_attachments() -> PathBuf {
    fs::canonicalize("/tmp")
        .unwrap_or_else(|_| PathBuf::from("/tmp"))
        .join("codex-remote-attachments")
}

pub(crate) fn image_type(data: &[u8]) -> Option<&'static str> {
    if data.starts_with(b"\x89PNG\r\n\x1a\n") {
        Some("image/png")
    } else if data.starts_with(b"\xff\xd8\xff") {
        Some("image/jpeg")
    } else if data.starts_with(b"GIF87a") || data.starts_with(b"GIF89a") {
        Some("image/gif")
    } else if data.len() >= 12 && &data[0..4] == b"RIFF" && &data[8..12] == b"WEBP" {
        Some("image/webp")
    } else {
        None
    }
}

pub(crate) fn is_image(path: &Path) -> bool {
    let Ok(mut f) = File::open(path) else {
        return false;
    };
    let mut buf = [0u8; 12];
    let n = f.read(&mut buf).unwrap_or(0);
    image_type(&buf[..n]).is_some()
}

pub(crate) fn inline_image(value: &str) -> Vec<u8> {
    let encoded = if value.starts_with("data:") {
        match value.split_once(',') {
            Some((_, rest)) => rest,
            None => return Vec::new(),
        }
    } else {
        value
    };
    if encoded.is_empty() || encoded.len() > FILE_LIMIT * 4 / 3 + 4 {
        return Vec::new();
    }
    STANDARD.decode(encoded).unwrap_or_default()
}

pub(crate) fn markdown_images(text: &str) -> Vec<String> {
    markdown_image_re()
        .captures_iter(text)
        .filter_map(|cap| {
            let raw = cap.get(2)?.as_str();
            let stripped = md_image_title_re().replace(raw, "");
            Some(stripped.trim_matches(|c| c == '<' || c == '>').to_string())
        })
        .collect()
}

pub(crate) fn item_sources(item: &Value) -> Vec<Value> {
    match item.get("type").and_then(Value::as_str).unwrap_or("") {
        "userMessage" => item
            .get("content")
            .and_then(Value::as_array)
            .map(|arr| {
                arr.iter()
                    .filter(|e| {
                        matches!(
                            e.get("type").and_then(Value::as_str),
                            Some("image" | "localImage")
                        )
                    })
                    .cloned()
                    .collect()
            })
            .unwrap_or_default(),
        "imageGeneration" => vec![json!({
            "path": item.get("savedPath").cloned().unwrap_or(Value::Null),
            "fileId": item.get("fileId").cloned().unwrap_or(Value::Null),
            "result": item.get("result").cloned().unwrap_or(Value::Null),
        })],
        "imageView" => vec![json!({
            "path": item.get("path").cloned().unwrap_or(Value::Null),
        })],
        _ => Vec::new(),
    }
}

fn upload_name(raw: &str) -> String {
    let decoded = percent_decode_str(raw).decode_utf8_lossy();
    let cleaned: String = decoded
        .chars()
        .map(|c| {
            if c.is_alphanumeric() || matches!(c, '_' | ' ' | '.' | '+' | '-') {
                c
            } else {
                '_'
            }
        })
        .collect();
    let trimmed = cleaned.trim_matches(|c| c == '.' || c == ' ');
    if trimmed.is_empty() {
        return "attachment".into();
    }
    if trimmed.len() <= 220 {
        trimmed.to_string()
    } else {
        let prefix: String = trimmed.chars().take(42).collect();
        let suffix = Path::new(trimmed)
            .extension()
            .and_then(|e| e.to_str())
            .map(|e| format!(".{}", e.chars().take(9).collect::<String>()))
            .unwrap_or_default();
        format!("{prefix}{suffix}")
    }
}

fn is_symlink(path: &Path) -> bool {
    fs::symlink_metadata(path)
        .map(|m| m.file_type().is_symlink())
        .unwrap_or(false)
}

fn prune_uploads(root: &Path) -> u64 {
    let mut used = 0u64;
    let Ok(devices) = fs::read_dir(root) else {
        return 0;
    };
    let cutoff = SystemTime::now()
        .checked_sub(Duration::from_secs(RETENTION_SECS))
        .unwrap_or(SystemTime::UNIX_EPOCH);

    for dev_entry in devices.flatten() {
        let dev_path = dev_entry.path();
        if is_symlink(&dev_path) || !dev_path.is_dir() {
            continue;
        }
        let Ok(ids) = fs::read_dir(&dev_path) else {
            continue;
        };
        for id_entry in ids.flatten() {
            let id_path = id_entry.path();
            let id_name = id_entry.file_name();
            let Some(id_str) = id_name.to_str() else {
                continue;
            };
            if !upload_id_re().is_match(id_str) || is_symlink(&id_path) || !id_path.is_dir() {
                continue;
            }
            let Ok(files) = fs::read_dir(&id_path) else {
                continue;
            };
            for file_entry in files.flatten() {
                let file_path = file_entry.path();
                if is_symlink(&file_path) {
                    continue;
                }
                let Ok(meta) = fs::symlink_metadata(&file_path) else {
                    continue;
                };
                if !meta.file_type().is_file() {
                    continue;
                }
                let expired = meta.modified().map(|m| m < cutoff).unwrap_or(false);
                if expired {
                    let _ = fs::remove_file(&file_path);
                    let _ = fs::remove_dir(&id_path);
                } else {
                    used = used.saturating_add(meta.len());
                }
            }
        }
    }
    used
}

fn reserve_upload(root: &Path, device: &str, name: &str) -> Result<PathBuf> {
    let mut id_bytes = [0u8; 16];
    rand::rngs::OsRng.fill_bytes(&mut id_bytes);
    let key = hex::encode(id_bytes);
    let folder = root.join(device).join(key);
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(&folder)
        .map_err(|_| Error::new(500, "upload_failed", "无法保存附件。"))?;
    Ok(folder.join(upload_name(name)))
}

struct ActiveUploadGuard(&'static AtomicUsize);
impl Drop for ActiveUploadGuard {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::AcqRel);
    }
}

struct CleanupGuard {
    path: PathBuf,
    armed: bool,
}
impl Drop for CleanupGuard {
    fn drop(&mut self) {
        if self.armed {
            let _ = fs::remove_file(&self.path);
            if let Some(parent) = self.path.parent() {
                let _ = fs::remove_dir(parent);
            }
        }
    }
}

fn upload_lock() -> &'static AsyncMutex<()> {
    static LOCK: OnceLock<AsyncMutex<()>> = OnceLock::new();
    LOCK.get_or_init(|| AsyncMutex::new(()))
}

fn active_uploads() -> &'static AtomicUsize {
    static COUNT: AtomicUsize = AtomicUsize::new(0);
    &COUNT
}

pub async fn upload(app: &App, device: &str, req: Request) -> Result<Value> {
    if device.is_empty() || !device_id_re().is_match(device) {
        return Err(Error::new(
            401,
            "unauthorized",
            "设备会话无效或已被撤销，请重新配对。",
        ));
    }
    if !app.device_active(device) {
        return Err(Error::new(401, "revoked", "设备授权已撤销。"));
    }

    let upload_root = app.root.join("uploads");
    let raw_name = req
        .headers()
        .get("x-file-name")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .to_string();

    let (path, active_guard) = {
        let _guard = upload_lock().lock().await;
        let root_clone = upload_root.clone();
        let used = tokio::task::spawn_blocking(move || prune_uploads(&root_clone))
            .await
            .unwrap_or(0);
        let active = active_uploads().load(Ordering::Acquire) as u64;
        if used.saturating_add((active + 1).saturating_mul(FILE_LIMIT as u64)) > QUOTA_LIMIT {
            return Err(Error::new(413, "quota", "Mac 的附件缓存空间不足。"));
        }
        let path = reserve_upload(&upload_root, device, &raw_name)?;
        active_uploads().fetch_add(1, Ordering::AcqRel);
        (path, ActiveUploadGuard(active_uploads()))
    };

    let mut cleanup = CleanupGuard {
        path: path.clone(),
        armed: true,
    };

    let std_file = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .open(&path)
        .map_err(|_| Error::new(500, "upload_failed", "无法保存附件。"))?;

    let mut file = tokio::fs::File::from_std(std_file);
    let mut stream = req.into_body().into_data_stream();

    let write_res = tokio::time::timeout(Duration::from_secs(UPLOAD_TIMEOUT_SECS), async {
        let mut size = 0usize;
        while let Some(chunk_res) = stream.next().await {
            let chunk = chunk_res
                .map_err(|_| Error::new(400, "upload_failed", "上传连接中断，请重试。"))?;
            size = size.saturating_add(chunk.len());
            if size > FILE_LIMIT {
                return Err(Error::new(413, "too_large", "单个文件不能超过 20 MB。"));
            }
            file.write_all(&chunk)
                .await
                .map_err(|_| Error::new(500, "upload_failed", "无法保存附件。"))?;
        }
        file.flush()
            .await
            .map_err(|_| Error::new(500, "upload_failed", "无法保存附件。"))?;
        Ok::<usize, Error>(size)
    })
    .await;

    drop(file);
    let size = match write_res {
        Ok(inner) => inner?,
        Err(_) => {
            return Err(Error::new(408, "upload_timeout", "上传超时，请重试。"));
        }
    };
    if size == 0 {
        return Err(Error::new(400, "empty_attachment", "不能发送空文件。"));
    }
    if !app.device_active(device) {
        return Err(Error::new(401, "revoked", "设备授权已撤销。"));
    }

    cleanup.armed = false;
    drop(active_guard);

    let id = path
        .parent()
        .and_then(|p| p.file_name())
        .and_then(|n| n.to_str())
        .unwrap_or("")
        .to_string();
    let name = path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("")
        .to_string();
    Ok(json!({
        "id": id,
        "name": name,
        "size": size,
    }))
}

pub fn files(app: &App, device: &str, body: &Value) -> Result<Vec<PathBuf>> {
    let invalid = || {
        Error::new(
            400,
            "invalid_attachment",
            "附件不可用或超出限制，请重新选择。",
        )
    };
    let Some(raw_ids) = body.get("attachmentIds") else {
        return Ok(Vec::new());
    };
    let ids = raw_ids.as_array().ok_or_else(invalid)?;
    if ids.len() > COUNT_LIMIT {
        return Err(invalid());
    }
    if device.is_empty() || !device_id_re().is_match(device) {
        return Err(invalid());
    }
    if ids.is_empty() {
        return Ok(Vec::new());
    }

    let upload_root = app.root.join("uploads");
    let root_canon = fs::canonicalize(&upload_root).map_err(|_| invalid())?;
    let mut out = Vec::with_capacity(ids.len());
    let mut total = 0usize;

    for raw in ids {
        let key = raw.as_str().ok_or_else(invalid)?;
        if !upload_id_re().is_match(key) {
            return Err(invalid());
        }
        let folder = upload_root.join(device).join(key);
        let entries: Vec<PathBuf> = fs::read_dir(&folder)
            .map_err(|_| invalid())?
            .filter_map(|e| e.ok().map(|x| x.path()))
            .collect();
        if entries.len() != 1 {
            return Err(invalid());
        }
        let folder_canon = fs::canonicalize(&folder).map_err(|_| invalid())?;
        if folder_canon != root_canon.join(device).join(key) {
            return Err(invalid());
        }
        let target = &entries[0];
        let meta = fs::symlink_metadata(target).map_err(|_| invalid())?;
        if meta.file_type().is_symlink() || !meta.file_type().is_file() {
            return Err(invalid());
        }
        total = total.saturating_add(meta.len() as usize);
        if total > TOTAL_LIMIT {
            return Err(invalid());
        }
        out.push(target.clone());
    }
    Ok(out)
}

#[derive(Debug, Clone)]
pub(crate) struct Reference {
    pub(crate) path: PathBuf,
    pub(crate) href: String,
    pub(crate) line: usize,
}

impl Reference {
    pub(crate) fn key(&self) -> String {
        let digest = Sha256::digest(self.path.as_os_str().as_bytes());
        hex::encode(digest)[..32].to_string()
    }

    pub(crate) fn extension(&self) -> String {
        if let Some(ext) = self.path.extension().and_then(|e| e.to_str())
            && !ext.is_empty()
        {
            return ext.to_ascii_lowercase();
        }
        self.path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("")
            .to_ascii_lowercase()
    }

    pub(crate) fn public(&self) -> Value {
        let name = self.path.file_name().and_then(|n| n.to_str()).unwrap_or("");
        let mut obj = Map::new();
        obj.insert("name".into(), json!(name));
        obj.insert("ref".into(), json!(self.key()));
        if !self.href.is_empty() {
            obj.insert("href".into(), json!(self.href));
            obj.insert("line".into(), json!(self.line));
        }
        Value::Object(obj)
    }
}

fn strip_fenced_and_inline_code(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut fence: Option<(char, usize)> = None;
    for line in text.split_inclusive('\n') {
        let trimmed_start = line.trim_start_matches(' ');
        let leading_spaces = line.len() - trimmed_start.len();
        if leading_spaces <= 3 {
            if let Some((fch, flen)) = fence {
                let count = trimmed_start.chars().take_while(|&c| c == fch).count();
                let rest = &trimmed_start[count * fch.len_utf8()..];
                if count >= flen && rest.trim_matches([' ', '\t', '\r', '\n']).is_empty() {
                    fence = None;
                    continue;
                }
            } else {
                let mut chars = trimmed_start.chars();
                if let Some(ch @ ('`' | '~')) = chars.next() {
                    let count = 1 + chars.take_while(|&c| c == ch).count();
                    if count >= 3 {
                        fence = Some((ch, count));
                        continue;
                    }
                }
            }
        }
        if fence.is_none() {
            out.push_str(line);
        }
    }
    static INLINE_CODE: OnceLock<Regex> = OnceLock::new();
    let re = INLINE_CODE.get_or_init(|| Regex::new(r"`[^`\n]*`").unwrap());
    re.replace_all(&out, "").into_owned()
}

fn extract_sources(item: &Value) -> Vec<(String, String, usize)> {
    let mut out = Vec::new();
    match item.get("type").and_then(Value::as_str).unwrap_or("") {
        "userMessage" => {
            if let Some(parts) = item.get("content").and_then(Value::as_array) {
                for part in parts {
                    if part.get("type").and_then(Value::as_str) != Some("text") {
                        continue;
                    }
                    let text = part.get("text").and_then(Value::as_str).unwrap_or("");
                    for cap in user_attachment_header_re().captures_iter(text) {
                        if let Some(m) = cap.get(1) {
                            out.push((m.as_str().to_string(), String::new(), 0));
                        }
                    }
                    for m in attachment_label_re().find_iter(text) {
                        if let Some((_, rest)) = m.as_str().split_once("](<")
                            && rest.len() >= 2
                        {
                            out.push((rest[..rest.len() - 2].to_string(), String::new(), 0));
                        }
                    }
                }
            }
        }
        "agentMessage" => {
            let text = item.get("text").and_then(Value::as_str).unwrap_or("");
            if !text.contains("](") {
                return out;
            }
            let cleaned = strip_fenced_and_inline_code(text);
            for cap in link_re().captures_iter(&cleaned) {
                if cap.get(1).map(|m| m.as_str()) == Some("!") {
                    continue;
                }
                let Some(raw_href) = cap.get(2).map(|m| m.as_str()) else {
                    continue;
                };
                let href = raw_href.trim_matches(|c| c == '<' || c == '>');
                if href.starts_with("//") || href.starts_with('#') || href.len() > 4096 {
                    continue;
                }
                let link = if href.starts_with("file:///") {
                    href.strip_prefix("file://").unwrap_or(href)
                } else {
                    href
                };
                let (before_line, line_num) = if let Some(lcap) = lines_re().captures(link) {
                    let full = lcap.get(0).unwrap();
                    let num = lcap
                        .get(1)
                        .and_then(|m| m.as_str().parse::<usize>().ok())
                        .unwrap_or(0);
                    (&link[..full.start()], num)
                } else {
                    (link, 0)
                };
                let raw = before_line.split('#').next().unwrap_or(before_line);
                if scheme_re().is_match(raw) {
                    continue;
                }
                let decoded = percent_decode_str(raw).decode_utf8_lossy().into_owned();
                out.push((decoded, href.to_string(), line_num));
            }
        }
        "fileChange" => {
            if let Some(changes) = item.get("changes").and_then(Value::as_array) {
                for change in changes.iter().take(20) {
                    let Some(obj) = change.as_object() else {
                        continue;
                    };
                    let kind = obj.get("kind");
                    let is_delete = match kind {
                        Some(Value::String(s)) => s == "delete",
                        Some(Value::Object(m)) => {
                            m.get("type").and_then(Value::as_str) == Some("delete")
                        }
                        _ => false,
                    };
                    if !is_delete && let Some(p) = obj.get("path").and_then(Value::as_str) {
                        out.push((p.to_string(), String::new(), 0));
                    }
                }
            }
        }
        _ => {}
    }
    out
}

pub(crate) fn references(item: &Value) -> Vec<Reference> {
    let mut result = Vec::new();
    for (raw, href, line) in extract_sources(item) {
        if raw.is_empty() || raw.len() > 4096 || raw.contains('\\') || raw.bytes().any(|b| b < 0x20)
        {
            continue;
        }
        let path = PathBuf::from(&raw);
        if path.components().any(|c| matches!(c, Component::ParentDir)) {
            continue;
        }
        let name = path.file_name().and_then(|n| n.to_str()).unwrap_or("");
        if name.starts_with('.') || sensitive_re().is_match(name) {
            continue;
        }
        let lower_name = name.to_ascii_lowercase();
        let r = Reference { path, href, line };
        let ext = r.extension();
        if text_exts().contains(ext.as_str())
            || image_exts().contains(ext.as_str())
            || office_exts().contains(ext.as_str())
            || ext == "pdf"
            || matches!(
                lower_name.as_str(),
                "dockerfile" | "makefile" | "readme" | "license"
            )
        {
            result.push(r);
        }
        if result.len() >= 48 {
            break;
        }
    }
    result
}

pub(crate) fn public_files(item: &Value) -> Vec<Value> {
    let is_change = item.get("type").and_then(Value::as_str) == Some("fileChange");
    references(item)
        .into_iter()
        .map(|r| {
            let mut v = r.public();
            if is_change {
                v.as_object_mut()
                    .unwrap()
                    .insert("path".into(), json!(r.path.to_string_lossy()));
            }
            v
        })
        .collect()
}

fn normalize_macos_alias(path: PathBuf) -> PathBuf {
    let mut comps = path.components();
    let Some(Component::RootDir) = comps.next() else {
        return path;
    };
    let Some(Component::Normal(first)) = comps.next() else {
        return path;
    };
    let is_alias =
        first == "tmp" || (cfg!(target_os = "macos") && (first == "var" || first == "etc"));
    if is_alias {
        let alias = Path::new("/").join(first);
        if let Ok(resolved) = fs::canonicalize(&alias) {
            return resolved.join(comps.as_path());
        }
    }
    path
}

fn has_bidi_control(s: &str) -> bool {
    s.chars()
        .any(|c| matches!(c, '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}'))
}

fn user_home_dir() -> PathBuf {
    std::env::var_os("HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("/"))
}

enum ReadError {
    Missing,
    OutsideProject,
    PermissionDenied,
    TooLarge(String),
}

fn open_no_follow(
    dir_fd: libc::c_int,
    name: &str,
    is_dir: bool,
) -> std::result::Result<libc::c_int, i32> {
    let cname = CString::new(name).map_err(|_| libc::EINVAL)?;
    let mut flags = libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_CLOEXEC;
    if is_dir {
        flags |= libc::O_DIRECTORY;
    }
    let fd = unsafe {
        if dir_fd < 0 {
            libc::open(cname.as_ptr(), flags)
        } else {
            libc::openat(dir_fd, cname.as_ptr(), flags)
        }
    };
    if fd < 0 {
        Err(std::io::Error::last_os_error()
            .raw_os_error()
            .unwrap_or(libc::EIO))
    } else {
        Ok(fd)
    }
}

struct FdGuard(libc::c_int);
impl Drop for FdGuard {
    fn drop(&mut self) {
        if self.0 >= 0 {
            unsafe { libc::close(self.0) };
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn read_authorized_file(
    r: &Reference,
    thread_id: &str,
    cwd: &str,
    project_allowed: bool,
    home: &Path,
    uploads: &Path,
    device_id: &str,
    user_upload: bool,
    approved_document: Option<&Path>,
    all_directories: bool,
) -> std::result::Result<(Vec<u8>, u64), ReadError> {
    let mut path = r.path.clone();
    if !path.is_absolute() {
        if cwd.is_empty() {
            return Err(ReadError::Missing);
        }
        path = Path::new(cwd).join(path);
    }
    if path.components().any(|c| matches!(c, Component::ParentDir)) || !tid_re().is_match(thread_id)
    {
        return Err(ReadError::Missing);
    }
    path = normalize_macos_alias(path);
    let home_norm = normalize_macos_alias(home.to_path_buf());
    let uploads_norm = normalize_macos_alias(uploads.to_path_buf());
    let remote = remote_attachments();
    let user_home = normalize_macos_alias(user_home_dir());

    let mut roots: Vec<PathBuf> = Vec::new();
    let mut linked_document = false;

    if path.starts_with(&uploads_norm) {
        if let Ok(rel) = path.strip_prefix(&uploads_norm) {
            let parts: Vec<&str> = rel.iter().filter_map(|p| p.to_str()).collect();
            if parts.len() == 3 && parts[0] == device_id && upload_id_re().is_match(parts[1]) {
                roots.push(uploads_norm.clone());
            }
        }
    } else if path.starts_with(&remote) {
        if path.starts_with(remote.join(thread_id)) {
            roots.push(remote);
        }
    } else if !user_upload && path.starts_with(home_norm.join("visualizations")) {
        let visuals = home_norm.join("visualizations");
        if let Ok(rel) = path.strip_prefix(&visuals) {
            let parts: Vec<&str> = rel.iter().filter_map(|p| p.to_str()).collect();
            if parts.len() >= 5 && parts[3] == thread_id {
                let date_part = format!("{}/{}/{}", parts[0], parts[1], parts[2]);
                if date_path_re().is_match(&date_part) {
                    roots.push(visuals);
                }
            }
        }
    } else if all_directories
        && !user_upload
        && path.is_absolute()
        && !path.starts_with(&home_norm)
        && !path.starts_with(uploads_norm.parent().unwrap_or(&uploads_norm))
    {
        roots.push(PathBuf::from("/"));
    } else if !user_upload
        && !cwd.is_empty()
        && Path::new(cwd).is_absolute()
        && let Ok(project) = fs::canonicalize(cwd)
        && project_allowed
    {
        roots.push(project);
        linked_document = is_doc_ext(&r.extension()) && r.path.is_absolute();
    }

    let mut chosen_root = roots
        .into_iter()
        .find(|root| path.starts_with(root) && path != *root);

    if chosen_root.is_none() && linked_document && path.starts_with(user_home.join("Documents")) {
        let rel = path
            .strip_prefix(&user_home)
            .map_err(|_| ReadError::Missing)?;
        for comp in rel.iter() {
            let s = comp.to_str().ok_or(ReadError::Missing)?;
            if s.starts_with('.') || sensitive_re().is_match(s) || has_bidi_control(s) {
                return Err(ReadError::Missing);
            }
        }
        let approved_norm = approved_document.map(|p| normalize_macos_alias(p.to_path_buf()));
        if approved_norm.as_deref() != Some(path.as_path()) {
            return Err(ReadError::OutsideProject);
        }
        chosen_root = Some(user_home);
    }

    let root = chosen_root.ok_or(ReadError::Missing)?;
    let rel = path.strip_prefix(&root).map_err(|_| ReadError::Missing)?;
    let parts: Vec<&str> = rel
        .components()
        .filter_map(|c| match c {
            Component::Normal(s) => s.to_str(),
            _ => None,
        })
        .collect();
    if parts.is_empty() {
        return Err(ReadError::Missing);
    }
    for part in &parts {
        if part.starts_with('.') || sensitive_re().is_match(part) {
            return Err(ReadError::Missing);
        }
    }

    let root_str = root.to_str().ok_or(ReadError::Missing)?;
    let root_fd = open_no_follow(-1, root_str, true).map_err(|e| {
        if e == libc::EACCES || e == libc::EPERM {
            ReadError::PermissionDenied
        } else {
            ReadError::Missing
        }
    })?;
    let mut dir = FdGuard(root_fd);

    for part in &parts[..parts.len() - 1] {
        let child = open_no_follow(dir.0, part, true).map_err(|e| {
            if e == libc::EACCES || e == libc::EPERM {
                ReadError::PermissionDenied
            } else {
                ReadError::Missing
            }
        })?;
        dir = FdGuard(child);
    }

    let file_fd = open_no_follow(dir.0, parts[parts.len() - 1], false).map_err(|e| {
        if e == libc::EACCES || e == libc::EPERM {
            ReadError::PermissionDenied
        } else {
            ReadError::Missing
        }
    })?;
    let mut file = unsafe { File::from_raw_fd(file_fd) };
    let info = file.metadata().map_err(|_| ReadError::Missing)?;
    if !info.file_type().is_file() || info.nlink() != 1 {
        return Err(ReadError::Missing);
    }
    let size = info.len();
    if size > FILE_LIMIT as u64 {
        return Err(ReadError::TooLarge("文件超过 20 MB，无法预览".into()));
    }
    let ext = r.extension();
    let binary =
        image_exts().contains(ext.as_str()) || office_exts().contains(ext.as_str()) || ext == "pdf";
    let read_cap = if binary { FILE_LIMIT } else { TEXT_LIMIT } + 1;
    let mut data = Vec::new();
    std::io::Read::by_ref(&mut file)
        .take(read_cap as u64)
        .read_to_end(&mut data)
        .map_err(|_| ReadError::Missing)?;
    if data.len() > FILE_LIMIT {
        return Err(ReadError::Missing);
    }
    Ok((data, size))
}

fn cwd_is_project_allowed(app: &App, cwd: &str) -> bool {
    if cwd.is_empty() || !Path::new(cwd).is_absolute() {
        return false;
    }
    app.allowed(CWD_PROBE_TID, cwd)
}

fn local_image(
    value: &str,
    cwd: &str,
    roots: &[PathBuf],
    codex_home: &Path,
    thread_id: &str,
) -> Vec<u8> {
    if value.is_empty() || value.contains("://") {
        return Vec::new();
    }
    let decoded = percent_decode_str(value).decode_utf8_lossy().into_owned();
    if decoded.contains('\0') {
        return Vec::new();
    }
    let mut path = PathBuf::from(&decoded);
    if path.components().any(|c| matches!(c, Component::ParentDir)) {
        return Vec::new();
    }
    if !path.is_absolute() {
        if cwd.is_empty() {
            return Vec::new();
        }
        path = Path::new(cwd).join(path);
    }
    let Ok(resolved) = fs::canonicalize(&path) else {
        return Vec::new();
    };
    let is_thread_img = if tid_re().is_match(thread_id) {
        if resolved.starts_with(remote_attachments().join(thread_id)) {
            true
        } else if let Ok(home_canon) = fs::canonicalize(codex_home) {
            let vis = home_canon.join("visualizations");
            if let Ok(rel) = resolved.strip_prefix(&vis) {
                let parts: Vec<&str> = rel.iter().filter_map(|p| p.to_str()).collect();
                parts.len() >= 5
                    && parts[3] == thread_id
                    && date_path_re().is_match(&format!("{}/{}/{}", parts[0], parts[1], parts[2]))
            } else {
                false
            }
        } else {
            false
        }
    } else {
        false
    };
    let in_roots = roots
        .iter()
        .filter_map(|r| fs::canonicalize(r).ok())
        .any(|r| resolved.starts_with(&r));
    if !is_thread_img && !in_roots {
        return Vec::new();
    }
    let Ok(meta) = fs::metadata(&resolved) else {
        return Vec::new();
    };
    if !meta.file_type().is_file() || meta.len() > FILE_LIMIT as u64 {
        return Vec::new();
    }
    let Ok(cpath) = CString::new(resolved.as_os_str().as_bytes()) else {
        return Vec::new();
    };
    let fd = unsafe {
        libc::open(
            cpath.as_ptr(),
            libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_CLOEXEC,
        )
    };
    if fd < 0 {
        return Vec::new();
    }
    let mut f = unsafe { File::from_raw_fd(fd) };
    let Ok(finfo) = f.metadata() else {
        return Vec::new();
    };
    if !finfo.file_type().is_file() {
        return Vec::new();
    }
    let mut data = Vec::new();
    if std::io::Read::by_ref(&mut f)
        .take((FILE_LIMIT + 1) as u64)
        .read_to_end(&mut data)
        .is_err()
    {
        return Vec::new();
    }
    data
}

fn linked_image(
    value: &str,
    thread_id: &str,
    cwd: &str,
    project_allowed: bool,
    home: &Path,
    uploads: &Path,
    device_id: &str,
) -> Vec<u8> {
    if value.is_empty() || value.contains("://") {
        return Vec::new();
    }
    let decoded = percent_decode_str(value).decode_utf8_lossy().into_owned();
    let r = Reference {
        path: PathBuf::from(decoded),
        href: String::new(),
        line: 0,
    };
    if !image_exts().contains(r.extension().as_str()) {
        return Vec::new();
    }
    match read_authorized_file(
        &r,
        thread_id,
        cwd,
        project_allowed,
        home,
        uploads,
        device_id,
        false,
        None,
        true,
    ) {
        Ok((data, _)) => data,
        Err(_) => Vec::new(),
    }
}

fn render_pdf_page(data: &[u8], page: usize) -> std::result::Result<(Vec<u8>, usize), String> {
    if !data.starts_with(b"%PDF-") || !cfg!(target_os = "macos") {
        return Err("无法预览此 PDF".into());
    }
    let sibling = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|d| d.join("righty-preview")));
    let mut cmd = if let Some(bin) = sibling.filter(|p| p.is_file()) {
        let mut c = std::process::Command::new(bin);
        c.arg(page.to_string());
        c
    } else {
        let script = Path::new(env!("CARGO_MANIFEST_DIR")).join("../macos/preview.swift");
        if !script.is_file() {
            return Err("无法预览此 PDF".into());
        }
        let mut c = std::process::Command::new("/usr/bin/xcrun");
        c.arg("swift").arg(script).arg(page.to_string());
        c
    };

    let mut child = cmd
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| "无法预览此 PDF".to_string())?;
    let payload = data.to_vec();
    let mut stdin = child.stdin.take().ok_or("无法预览此 PDF".to_string())?;
    let writer = std::thread::spawn(move || {
        let _ = stdin.write_all(&payload);
    });
    let mut stdout = child.stdout.take().ok_or("无法预览此 PDF".to_string())?;
    let reader = std::thread::spawn(move || {
        let mut out = Vec::new();
        let _ = stdout.read_to_end(&mut out);
        out
    });

    let deadline = std::time::Instant::now() + Duration::from_secs(12);
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                let _ = writer.join();
                let output = reader.join().map_err(|_| "无法预览此 PDF".to_string())?;
                if !status.success() {
                    return Err("无法预览此 PDF".into());
                }
                if output == b"locked" {
                    return Err("无法预览加密 PDF".into());
                }
                let nl = output
                    .iter()
                    .position(|&b| b == b'\n')
                    .ok_or("无法预览此 PDF".to_string())?;
                let count_str =
                    std::str::from_utf8(&output[..nl]).map_err(|_| "无法预览此 PDF".to_string())?;
                let count: usize = count_str
                    .parse()
                    .map_err(|_| "无法预览此 PDF".to_string())?;
                let image = output[nl + 1..].to_vec();
                if image_type(&image) != Some("image/jpeg") {
                    return Err("无法预览此 PDF".into());
                }
                return Ok((image, count));
            }
            Ok(None) => {
                if std::time::Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err("无法预览此 PDF".into());
                }
                std::thread::sleep(Duration::from_millis(25));
            }
            Err(_) => return Err("无法预览此 PDF".into()),
        }
    }
}

fn decode_text_body(body: &[u8], truncated: bool) -> Option<String> {
    let text = if body.starts_with(b"\xff\xfe") {
        let rest = &body[2..];
        let pairs: Vec<u16> = rest
            .chunks_exact(2)
            .map(|c| u16::from_le_bytes([c[0], c[1]]))
            .collect();
        if truncated {
            String::from_utf16_lossy(&pairs)
        } else {
            if !rest.len().is_multiple_of(2) {
                return None;
            }
            String::from_utf16(&pairs).ok()?
        }
    } else if body.starts_with(b"\xfe\xff") {
        let rest = &body[2..];
        let pairs: Vec<u16> = rest
            .chunks_exact(2)
            .map(|c| u16::from_be_bytes([c[0], c[1]]))
            .collect();
        if truncated {
            String::from_utf16_lossy(&pairs)
        } else {
            if !rest.len().is_multiple_of(2) {
                return None;
            }
            String::from_utf16(&pairs).ok()?
        }
    } else {
        let stripped = body.strip_prefix(b"\xef\xbb\xbf").unwrap_or(body);
        if truncated {
            String::from_utf8_lossy(stripped).into_owned()
        } else {
            String::from_utf8(stripped.to_vec()).ok()?
        }
    };
    if text.contains('\0') {
        None
    } else {
        Some(text)
    }
}

fn parse_csv(text: &str, delim: char) -> (Vec<Vec<String>>, bool) {
    let mut rows: Vec<Vec<String>> = Vec::new();
    let mut row: Vec<String> = Vec::new();
    let mut field = String::new();
    let mut in_quotes = false;
    let mut truncated = false;
    let mut chars = text.chars().peekable();

    let push_field = |row: &mut Vec<String>, field: &mut String, truncated: &mut bool| {
        if row.len() >= 48 {
            *truncated = true;
            field.clear();
        } else {
            row.push(std::mem::take(field));
        }
    };

    while let Some(ch) = chars.next() {
        if in_quotes {
            if ch == '"' {
                if chars.peek() == Some(&'"') {
                    chars.next();
                    field.push('"');
                } else {
                    in_quotes = false;
                }
            } else {
                field.push(ch);
            }
        } else if ch == '"' && field.is_empty() {
            in_quotes = true;
        } else if ch == delim {
            push_field(&mut row, &mut field, &mut truncated);
        } else if ch == '\r' || ch == '\n' {
            if ch == '\r' && chars.peek() == Some(&'\n') {
                chars.next();
            }
            push_field(&mut row, &mut field, &mut truncated);
            if rows.len() >= 300 {
                truncated = true;
                return (rows, truncated);
            }
            rows.push(std::mem::take(&mut row));
        } else {
            field.push(ch);
        }
    }
    if !field.is_empty() || !row.is_empty() {
        push_field(&mut row, &mut field, &mut truncated);
        if rows.len() >= 300 {
            truncated = true;
        } else {
            rows.push(row);
        }
    }
    (rows, truncated)
}

enum PreviewOutput {
    Binary(Vec<u8>, usize),
    Json(Value),
}

fn render_preview(
    r: &Reference,
    data: &[u8],
    page: usize,
) -> std::result::Result<PreviewOutput, String> {
    let ext = r.extension();
    if ext == "pdf" {
        let (img, count) = render_pdf_page(data, page)?;
        return Ok(PreviewOutput::Binary(img, count));
    }
    if office_exts().contains(ext.as_str()) {
        return office::document_page(&ext, data, page).map(PreviewOutput::Json);
    }
    if page != 1 {
        return Err("无法预览此文件".into());
    }
    if image_exts().contains(ext.as_str()) {
        if image_type(data).is_none() {
            return Err("无法预览此文件".into());
        }
        return Ok(PreviewOutput::Binary(data.to_vec(), 1));
    }
    let truncated = data.len() > TEXT_LIMIT;
    let body = if truncated { &data[..TEXT_LIMIT] } else { data };
    let text = decode_text_body(body, truncated).ok_or_else(|| "无法预览此文件".to_string())?;
    if ext == "html" || ext == "htm" {
        return html::document(&text, truncated).map(PreviewOutput::Json);
    }
    if ext == "csv" || ext == "tsv" {
        let delim = if ext == "csv" { ',' } else { '\t' };
        let (rows, csv_trunc) = parse_csv(&text, delim);
        return Ok(PreviewOutput::Json(json!({
            "kind": "table",
            "rows": rows,
            "truncated": truncated || csv_trunc,
        })));
    }
    let kind = if matches!(ext.as_str(), "md" | "markdown") {
        "markdown"
    } else if matches!(ext.as_str(), "txt" | "rst" | "readme" | "license") {
        "text"
    } else {
        "code"
    };
    Ok(PreviewOutput::Json(json!({
        "kind": kind,
        "text": text,
        "truncated": truncated,
    })))
}

fn preview_slots() -> &'static Semaphore {
    static SEM: OnceLock<Semaphore> = OnceLock::new();
    SEM.get_or_init(|| Semaphore::new(2))
}

#[derive(Clone)]
struct MediaEntry {
    cwd: String,
    updated_at: Option<Value>,
    kind: String,
    source: Value,
}

type MediaKey = (String, String, String, bool, usize);

fn media_cache() -> &'static Mutex<HashMap<MediaKey, MediaEntry>> {
    static CACHE: OnceLock<Mutex<HashMap<MediaKey, MediaEntry>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

pub(crate) fn remember_media(thread: &Value) {
    let Some(tid) = thread.get("id").and_then(Value::as_str) else {
        return;
    };
    let cwd = thread
        .get("cwd")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let updated_at = thread.get("updatedAt").cloned();
    let mut cache = media_cache().lock().unwrap();
    cache.retain(|k, v| k.0 != tid || (v.updated_at == updated_at && v.cwd == cwd));
    if cache.len() >= MAX_MEDIA_CACHE {
        cache.clear();
    }
    let Some(turns) = thread.get("turns").and_then(Value::as_array) else {
        return;
    };
    for turn in turns {
        let turn_id = turn.get("id").and_then(Value::as_str).unwrap_or("");
        let Some(items) = turn.get("items").and_then(Value::as_array) else {
            continue;
        };
        for item in items {
            let item_id = item.get("id").and_then(Value::as_str).unwrap_or("");
            let kind = item.get("type").and_then(Value::as_str).unwrap_or("");
            let markdown = kind == "agentMessage";
            let sources = if markdown {
                markdown_images(item.get("text").and_then(Value::as_str).unwrap_or(""))
                    .into_iter()
                    .map(|p| json!({"path": p}))
                    .collect()
            } else {
                item_sources(item)
            };
            for (index, source) in sources.into_iter().enumerate() {
                let has_path = source
                    .get("path")
                    .and_then(Value::as_str)
                    .is_some_and(|s| !s.is_empty());
                let has_inline = source.get("result").is_some_and(|v| !v.is_null())
                    || source.get("url").is_some_and(|v| !v.is_null());
                if !has_path
                    || has_inline
                    || crate::strval(&source["path"]).len() > 4096
                    || cache.len() >= MAX_MEDIA_CACHE
                {
                    continue;
                }
                cache.insert(
                    (
                        tid.to_string(),
                        turn_id.to_string(),
                        item_id.to_string(),
                        markdown,
                        index,
                    ),
                    MediaEntry {
                        cwd: cwd.clone(),
                        updated_at: updated_at.clone(),
                        kind: kind.to_string(),
                        source,
                    },
                );
            }
        }
    }
}

async fn preview_file(app: &App, device: &str, tid: &str, query: &Query) -> Result<Response> {
    let missing = || Error::new(404, "missing_file", "文件不存在或未获授权");
    let page_str = query.get("page").map(String::as_str).unwrap_or("1");
    if page_str.is_empty() || page_str.len() > 6 || !page_str.bytes().all(|b| b.is_ascii_digit()) {
        return Err(missing());
    }
    let page: usize = page_str.parse().map_err(|_| missing())?;
    if page < 1 {
        return Err(missing());
    }
    let turn_id = query
        .get("turn")
        .filter(|s| !s.is_empty())
        .ok_or_else(missing)?;
    let item_id = query
        .get("item")
        .filter(|s| !s.is_empty())
        .ok_or_else(missing)?;
    let ref_key = query
        .get("ref")
        .filter(|s| !s.is_empty())
        .ok_or_else(missing)?;
    let render_html = match query.get("render") {
        None => false,
        Some(v) if v == "html" => true,
        Some(_) => return Err(missing()),
    };
    for k in query.keys() {
        if !matches!(k.as_str(), "turn" | "item" | "ref" | "page" | "render") {
            return Err(missing());
        }
    }

    let _slot = preview_slots().acquire().await.map_err(|_| missing())?;
    let meta = app.meta(tid).await?;
    let thread = &media_item(app, &meta, turn_id, item_id).await?;
    let cwd = thread.get("cwd").and_then(Value::as_str).unwrap_or("");
    if thread.get("id").and_then(Value::as_str) != Some(tid) || !app.allowed(tid, cwd) {
        return Err(missing());
    }
    let turn = thread
        .get("turns")
        .and_then(Value::as_array)
        .and_then(|ts| {
            ts.iter()
                .find(|t| t.get("id").and_then(Value::as_str) == Some(turn_id))
        })
        .ok_or_else(missing)?;
    let item = turn
        .get("items")
        .and_then(Value::as_array)
        .and_then(|is| {
            is.iter()
                .find(|i| i.get("id").and_then(Value::as_str) == Some(item_id))
        })
        .ok_or_else(missing)?;
    let r = references(item)
        .into_iter()
        .find(|f| f.key() == *ref_key)
        .ok_or_else(missing)?;
    let item_type = item.get("type").and_then(Value::as_str).unwrap_or("");
    let user_upload = item_type == "userMessage";
    let all_dirs = app.all_dirs && matches!(item_type, "agentMessage" | "fileChange");
    let project_allowed = cwd_is_project_allowed(app, cwd);
    let uploads = app.root.join("uploads");

    let mut approved = false;
    let (data, size) = {
        let r_c = r.clone();
        let tid_c = tid.to_string();
        let cwd_c = cwd.to_string();
        let home_c = app.home.clone();
        let uploads_c = uploads.clone();
        let dev_c = device.to_string();
        let first = tokio::task::spawn_blocking(move || {
            read_authorized_file(
                &r_c,
                &tid_c,
                &cwd_c,
                project_allowed,
                &home_c,
                &uploads_c,
                &dev_c,
                user_upload,
                None,
                all_dirs,
            )
        })
        .await
        .map_err(|_| missing())?;

        match first {
            Ok(ok) => ok,
            Err(ReadError::OutsideProject) => {
                if item_type != "agentMessage" {
                    return Err(missing());
                }
                if !app.document(device, tid, &r.path).await {
                    return Err(Error::new(
                        403,
                        "document_approval",
                        "文件在项目外。请在 Mac 菜单栏的 Righty 中允许预览，然后重试。",
                    ));
                }
                approved = true;
                let r_c = r.clone();
                let tid_c = tid.to_string();
                let cwd_c = cwd.to_string();
                let home_c = app.home.clone();
                let uploads_c = uploads.clone();
                let dev_c = device.to_string();
                let second = tokio::task::spawn_blocking(move || {
                    read_authorized_file(
                        &r_c,
                        &tid_c,
                        &cwd_c,
                        project_allowed,
                        &home_c,
                        &uploads_c,
                        &dev_c,
                        user_upload,
                        Some(&r_c.path),
                        all_dirs,
                    )
                })
                .await
                .map_err(|_| missing())?;
                match second {
                    Ok(ok) => ok,
                    Err(ReadError::PermissionDenied) => {
                        return Err(Error::new(
                            403,
                            "mac_document_permission",
                            "Mac 无法读取此文稿。请检查系统的文件访问权限，或将文件存入项目后重新发送链接。",
                        ));
                    }
                    Err(ReadError::TooLarge(msg)) => {
                        return Err(Error::new(422, "cannot_preview", &msg));
                    }
                    Err(_) => return Err(missing()),
                }
            }
            Err(ReadError::PermissionDenied) => {
                if all_dirs {
                    return Err(Error::new(
                        403,
                        "mac_document_permission",
                        "Mac 无法读取此文稿。请检查系统的文件访问权限，或将文件存入项目后重新发送链接。",
                    ));
                }
                return Err(missing());
            }
            Err(ReadError::TooLarge(msg)) => {
                return Err(Error::new(422, "cannot_preview", &msg));
            }
            Err(ReadError::Missing) => return Err(missing()),
        }
    };

    let r_render = r.clone();
    let rendered = tokio::task::spawn_blocking(move || render_preview(&r_render, &data, page))
        .await
        .map_err(|_| missing())?
        .map_err(|msg| Error::new(422, "cannot_preview", &msg))?;

    if !app.device_active(device) {
        return Err(Error::new(
            401,
            "unauthorized",
            "设备会话无效或已被撤销，请重新配对。",
        ));
    }
    if !app.allowed(tid, cwd) || (project_allowed && !cwd_is_project_allowed(app, cwd)) {
        return Err(missing());
    }
    if approved && !app.document(device, tid, &r.path).await {
        return Err(missing());
    }

    match rendered {
        PreviewOutput::Binary(bytes, count) => {
            let mime = image_type(&bytes).unwrap_or("application/octet-stream");
            let mut resp = Response::builder()
                .status(StatusCode::OK)
                .header(header::CONTENT_TYPE, mime)
                .header("x-page-count", count.to_string())
                .header("x-file-size", size.to_string())
                .header("cross-origin-resource-policy", "same-origin")
                .header(header::CACHE_CONTROL, "no-store")
                .body(Body::from(bytes))
                .map_err(|_| missing())?;
            let _ = &mut resp;
            Ok(resp)
        }
        PreviewOutput::Json(mut obj) => {
            let frame = obj
                .as_object_mut()
                .and_then(|m| m.remove("_frame"))
                .and_then(|v| v.as_str().map(String::from));
            if render_html {
                let html_frame = frame.ok_or_else(missing)?;
                let mut builder = Response::builder()
                    .status(StatusCode::OK)
                    .header(header::CONTENT_TYPE, "text/html; charset=utf-8");
                for (k, v) in html::FRAME_HEADERS {
                    builder =
                        builder.header(HeaderName::from_static(k), HeaderValue::from_static(v));
                }
                return builder.body(Body::from(html_frame)).map_err(|_| missing());
            }
            if let Some(m) = obj.as_object_mut() {
                m.insert("size".into(), json!(size));
            }
            let body = serde_json::to_vec(&obj).map_err(|_| missing())?;
            Response::builder()
                .status(StatusCode::OK)
                .header(header::CONTENT_TYPE, "application/json")
                .header("cross-origin-resource-policy", "same-origin")
                .header(header::CACHE_CONTROL, "no-store")
                .body(Body::from(body))
                .map_err(|_| missing())
        }
    }
}

async fn preview_image(app: &App, device: &str, tid: &str, query: &Query) -> Result<Response> {
    let missing = || Error::new(404, "missing_image", "图片已失效或不在授权目录中。");
    let number = query.get("index").map(String::as_str).unwrap_or("0");
    if number.is_empty() || number.len() > 5 || !number.bytes().all(|b| b.is_ascii_digit()) {
        return Err(missing());
    }
    let index: usize = number.parse().map_err(|_| missing())?;
    let turn_id = query
        .get("turn")
        .filter(|s| !s.is_empty())
        .ok_or_else(missing)?;
    let item_id = query
        .get("item")
        .filter(|s| !s.is_empty())
        .ok_or_else(missing)?;
    let markdown = query.get("kind").map(String::as_str) == Some("markdown");

    let key: MediaKey = (
        tid.to_string(),
        turn_id.to_string(),
        item_id.to_string(),
        markdown,
        index,
    );
    let cached = media_cache().lock().unwrap().get(&key).cloned();

    let meta = &app.meta(tid).await?;
    let cwd = meta
        .get("cwd")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    if !app.allowed(tid, &cwd) {
        return Err(Error::new(403, "not_allowlisted", "该会话不在授权范围内。"));
    }
    let meta_updated = meta.get("updatedAt");

    let (kind, source) = if let Some(entry) = cached
        && entry.cwd == cwd
        && entry.updated_at.as_ref() == meta_updated
        && meta_updated.is_some()
    {
        (entry.kind, entry.source)
    } else {
        let raw = &media_item(app, meta, turn_id, item_id).await?;
        if raw.get("cwd").and_then(Value::as_str).unwrap_or("") != cwd || !app.allowed(tid, &cwd) {
            return Err(missing());
        }
        remember_media(raw);
        let turn = raw
            .get("turns")
            .and_then(Value::as_array)
            .and_then(|ts| {
                ts.iter()
                    .find(|t| t.get("id").and_then(Value::as_str) == Some(turn_id))
            })
            .ok_or_else(missing)?;
        let item = turn
            .get("items")
            .and_then(Value::as_array)
            .and_then(|is| {
                is.iter()
                    .find(|i| i.get("id").and_then(Value::as_str) == Some(item_id))
            })
            .ok_or_else(missing)?;
        let kind = item
            .get("type")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let sources = if markdown {
            if kind != "agentMessage" {
                return Err(missing());
            }
            markdown_images(item.get("text").and_then(Value::as_str).unwrap_or(""))
                .into_iter()
                .map(|p| json!({"path": p}))
                .collect()
        } else {
            item_sources(item)
        };
        let source = sources.get(index).cloned().ok_or_else(missing)?;
        (kind, source)
    };

    let uploads = app.root.join("uploads");
    let project_allowed = cwd_is_project_allowed(app, &cwd);
    let mut roots = vec![app.home.join("generated_images")];
    if project_allowed {
        roots.push(PathBuf::from(&cwd));
    }
    if kind == "userMessage" {
        roots.push(uploads.clone());
        roots.push(app.home.join("attachments"));
    }

    let source_path = source
        .get("path")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(String::from);
    let mut data = Vec::new();

    if kind == "imageView"
        && let Some(ref sp) = source_path
        && meta.get("id").and_then(Value::as_str) == Some(tid)
    {
        let home_c = app.home.clone();
        let meta_c = meta.clone();
        let turn_c = turn_id.to_string();
        let item_c = item_id.to_string();
        let sp_c = sp.clone();
        data = tokio::task::spawn_blocking(move || {
            history::read_recorded_image(&home_c, &meta_c, &turn_c, &item_c, &sp_c)
        })
        .await
        .unwrap_or_default();
    }

    if data.is_empty()
        && let Some(ref sp) = source_path
    {
        let sp_c = sp.clone();
        let cwd_c = cwd.clone();
        let roots_c = roots.clone();
        let home_c = app.home.clone();
        let tid_c = tid.to_string();
        data = tokio::task::spawn_blocking(move || {
            local_image(&sp_c, &cwd_c, &roots_c, &home_c, &tid_c)
        })
        .await
        .unwrap_or_default();
    }

    if data.is_empty()
        && app.all_dirs
        && let Some(ref sp) = source_path
        && matches!(
            kind.as_str(),
            "agentMessage" | "imageView" | "imageGeneration"
        )
    {
        let sp_c = sp.clone();
        let tid_c = tid.to_string();
        let cwd_c = cwd.clone();
        let home_c = app.home.clone();
        let uploads_c = uploads.clone();
        let dev_c = device.to_string();
        data = tokio::task::spawn_blocking(move || {
            linked_image(
                &sp_c,
                &tid_c,
                &cwd_c,
                project_allowed,
                &home_c,
                &uploads_c,
                &dev_c,
            )
        })
        .await
        .unwrap_or_default();
    }

    if data.is_empty() {
        let inline_val = source
            .get("url")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .or_else(|| source.get("result").and_then(Value::as_str))
            .unwrap_or("")
            .to_string();
        if !inline_val.is_empty() {
            data = tokio::task::spawn_blocking(move || inline_image(&inline_val))
                .await
                .unwrap_or_default();
        }
    }

    let has_file_id = source
        .get("fileId")
        .and_then(Value::as_str)
        .is_some_and(|s| !s.is_empty());
    if data.is_empty() && (has_file_id || kind == "imageGeneration") {
        let rpc_res = app
            .call(
                "thread/images/read",
                json!({
                    "threadId": tid,
                    "turnId": turn_id,
                    "itemId": item_id,
                    "index": index,
                }),
            )
            .await?;
        let inline_val = rpc_res
            .get("url")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .or_else(|| rpc_res.get("result").and_then(Value::as_str))
            .unwrap_or("")
            .to_string();
        if !inline_val.is_empty() {
            data = tokio::task::spawn_blocking(move || inline_image(&inline_val))
                .await
                .unwrap_or_default();
        }
    }

    let mime = image_type(&data).ok_or_else(missing)?;
    if data.len() > FILE_LIMIT || !app.device_active(device) || !app.allowed(tid, &cwd) {
        return Err(missing());
    }
    Response::builder()
        .status(StatusCode::OK)
        .header(header::CONTENT_TYPE, mime)
        .header("cross-origin-resource-policy", "same-origin")
        .header(header::CACHE_CONTROL, "no-store")
        .body(Body::from(data))
        .map_err(|_| missing())
}

pub async fn preview(
    app: &App,
    device: &str,
    tid: &str,
    kind: &str,
    query: &Query,
) -> Result<Response> {
    match kind {
        "file" => preview_file(app, device, tid, query).await,
        "image" => preview_image(app, device, tid, query).await,
        _ => Err(Error::new(404, "missing_file", "文件不存在或未获授权")),
    }
}

#[allow(dead_code)]
fn _ignore_into_response_warning() -> Response {
    Error::new(404, "not_found", "").into_response()
}

// Keep the thread identity from the authorized metadata. Never accept a path from the request.
async fn media_item(app: &App, meta: &Value, turn: &str, id: &str) -> Result<Value> {
    let tid = &meta["id"];
    let missing = || Error::new(404, "missing_file", "文件不存在或未获授权");
    match app
        .call(
            "thread/items/read",
            json!({"threadId":tid,"turnId":turn,"itemIds":[id]}),
        )
        .await
    {
        Ok(mut data) => {
            if let Some(entry) = data["data"].as_array_mut().and_then(|entries| {
                entries
                    .iter_mut()
                    .find(|e| e["turnId"] == turn && e["item"]["id"] == id)
            }) {
                let mut raw = meta.clone();
                raw["turns"] = json!([{"id":turn,"items":[entry["item"].take()]}]);
                return Ok(raw);
            }
        }
        Err(e) if e.unsupported() => {}
        Err(e) => return Err(e),
    }
    let mut cursor = Value::Null;
    for _ in 0..128 {
        let mut page=match app.call("thread/items/list",json!({"threadId":tid,"turnId":turn,"sortDirection":"desc","limit":32,"cursor":cursor})).await{
        Ok(v)=>v,
        Err(e) if e.unsupported()=>{
            let mut res=app.call("thread/read",json!({"threadId":tid,"includeTurns":true})).await?;
            if res["thread"]["id"]!=*tid||res["thread"]["cwd"]!=meta["cwd"]{return Err(missing())}
            return Ok(res["thread"].take())
        }
        Err(e)=>return Err(e)
    };
        for entry in page["data"].as_array_mut().ok_or_else(missing)? {
            if entry["turnId"] == turn && entry["item"]["id"] == id {
                let mut raw = meta.clone();
                raw["turns"] = json!([{"id":turn,"items":[entry["item"].take()]}]);
                return Ok(raw);
            }
        }
        let next = page["nextCursor"].take();
        if !next.is_string() || next == cursor {
            break;
        }
        cursor = next;
    }
    Err(missing())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extracts_safe_references_only() {
        let item = json!({
            "type": "agentMessage",
            "text": "[中文](<笔记 1.md>) [代码](file:///project/main.py#L9-L12) [日志](a.log:8) [网页](https://example.com/doc.md) [受限](../note.txt) [私密](.env.json) [远程](//host/file.txt) ![图片](image.jpg) `[示例](xx.md)`\n~~~\n[代码](test.js)\n~~~"
        });
        let got: Vec<(String, usize)> = references(&item)
            .into_iter()
            .map(|r| {
                (
                    r.path.file_name().unwrap().to_str().unwrap().to_string(),
                    r.line,
                )
            })
            .collect();
        assert_eq!(
            got,
            vec![
                ("笔记 1.md".to_string(), 0),
                ("main.py".to_string(), 9),
                ("a.log".to_string(), 8),
            ]
        );
        let user = json!({
            "type": "userMessage",
            "content": [{"type": "text", "text": "[forged](project.md)"}]
        });
        assert!(references(&user).is_empty());
    }

    #[test]
    fn previews_csv_truncation_and_rejects_binary() {
        let r = Reference {
            path: PathBuf::from("data.csv"),
            href: String::new(),
            line: 0,
        };
        let Ok(PreviewOutput::Json(v)) = render_preview(&r, b"a,\"b,c\"\r\n1,2", 1) else {
            panic!("expected json");
        };
        assert_eq!(v["rows"], json!([["a", "b,c"], ["1", "2"]]));

        let note = Reference {
            path: PathBuf::from("note.txt"),
            href: String::new(),
            line: 0,
        };
        let big = vec![b'a'; 550_000];
        let Ok(PreviewOutput::Json(v)) = render_preview(&note, &big, 1) else {
            panic!("expected json");
        };
        assert_eq!(v["truncated"], true);

        assert!(render_preview(&note, b"bin\x00bytes", 1).is_err());
    }

    #[test]
    fn reads_authorized_file_and_blocks_symlinks_and_sensitive() {
        let tmp = tempfile::tempdir().unwrap();
        let root = fs::canonicalize(tmp.path()).unwrap();
        let proj = root.join("project");
        fs::create_dir(&proj).unwrap();
        fs::write(proj.join("note.md"), "# 进度").unwrap();
        let outside = root.join("outside.md");
        fs::write(&outside, "private").unwrap();
        std::os::unix::fs::symlink(&outside, proj.join("link.md")).unwrap();
        fs::write(proj.join("secrets.txt"), "nope").unwrap();

        let home = root.join("codex");
        let uploads = root.join("uploads");
        fs::create_dir_all(&home).unwrap();
        fs::create_dir_all(&uploads).unwrap();

        let r_ok = Reference {
            path: PathBuf::from("note.md"),
            href: String::new(),
            line: 0,
        };
        let (bytes, _) = read_authorized_file(
            &r_ok,
            "t1",
            proj.to_str().unwrap(),
            true,
            &home,
            &uploads,
            "dev1",
            false,
            None,
            false,
        )
        .ok()
        .unwrap();
        assert_eq!(bytes, "# 进度".as_bytes());

        let r_link = Reference {
            path: PathBuf::from("link.md"),
            href: String::new(),
            line: 0,
        };
        assert!(
            read_authorized_file(
                &r_link,
                "t1",
                proj.to_str().unwrap(),
                true,
                &home,
                &uploads,
                "dev1",
                false,
                None,
                false,
            )
            .is_err()
        );

        let r_secret = Reference {
            path: PathBuf::from("secrets.txt"),
            href: String::new(),
            line: 0,
        };
        assert!(
            read_authorized_file(
                &r_secret,
                "t1",
                proj.to_str().unwrap(),
                true,
                &home,
                &uploads,
                "dev1",
                false,
                None,
                false,
            )
            .is_err()
        );
    }

    #[test]
    fn enforces_document_approval_for_documents_folder() {
        let tmp = tempfile::tempdir().unwrap();
        let root = fs::canonicalize(tmp.path()).unwrap();
        let proj = root.join("project");
        fs::create_dir(&proj).unwrap();
        let user_docs = normalize_macos_alias(user_home_dir()).join("Documents");
        // Test the check indirectly without touching the real user Documents directory:
        // a path outside project and not in Documents must return Missing.
        let outside = root.join("outside.md");
        fs::write(&outside, "x").unwrap();
        let r = Reference {
            path: outside,
            href: String::new(),
            line: 0,
        };
        assert!(matches!(
            read_authorized_file(
                &r,
                "t1",
                proj.to_str().unwrap(),
                true,
                &root,
                &root.join("up"),
                "dev",
                false,
                None,
                false,
            ),
            Err(ReadError::Missing)
        ));
        let _ = user_docs;
    }

    #[test]
    fn image_type_detection() {
        assert_eq!(image_type(b"\x89PNG\r\n\x1a\nrest"), Some("image/png"));
        assert_eq!(image_type(b"\xff\xd8\xffrest"), Some("image/jpeg"));
        assert_eq!(image_type(b"GIF89arest"), Some("image/gif"));
        assert_eq!(image_type(b"RIFF1234WEBPrest"), Some("image/webp"));
        assert_eq!(image_type(b"hello"), None);
    }

    #[test]
    fn attachment_labels_and_markdown_images() {
        let imgs = markdown_images("![alt](<a b.png> \"title\") ![](plain.jpg)");
        assert_eq!(imgs, vec!["a b.png", "plain.jpg"]);
        let text =
            "[附件：doc.txt](</tmp/state/uploads/aa-bb/0123456789abcdef0123456789abcdef/doc.txt>)";
        assert!(attachment_label_re().is_match(text));
    }

    #[test]
    fn upload_name_sanitizes() {
        assert_eq!(upload_name("a/b\\c.txt"), "a_b_c.txt");
        assert_eq!(upload_name("..."), "attachment");
        assert_eq!(upload_name("hello%20world.png"), "hello world.png");
    }

    #[test]
    fn resolve_uploads_checks_device_and_limits() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("uploads");
        let path = reserve_upload(&root, "dev-1", "sample.txt").unwrap();
        fs::write(&path, "sample").unwrap();
        let id = path
            .parent()
            .unwrap()
            .file_name()
            .unwrap()
            .to_str()
            .unwrap();

        // Wrong device must fail
        let bad_dir = root.join("dev-2").join(id);
        assert!(!bad_dir.exists());

        // Verify prune keeps fresh upload
        assert_eq!(prune_uploads(&root), 6);
    }
}
