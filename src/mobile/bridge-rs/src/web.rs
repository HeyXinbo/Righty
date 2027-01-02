//! Local project dev-server discovery, headless compatibility preview, and reverse proxy entrypoints.

mod browser;
mod proxy;

use crate::{App, Error, Result};
use axum::extract::Request;
use axum::response::Response;
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use browser::{Browser, BrowserError};
use rand::RngCore;
use regex::Regex;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::io::Read;
use std::path::{Component, Path, PathBuf};
use std::process::Stdio;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};
use tokio::sync::Mutex as AsyncMutex;
use url::Url;

const CWD_PROBE_TID: &str = "__righty_cwd_probe__";
const MAX_SESSIONS: usize = 3;
const SESSION_IDLE: Duration = Duration::from_secs(60);

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct Site {
    pub(crate) pid: u32,
    pub(crate) host: String,
    pub(crate) port: u16,
    pub(crate) name: String,
    pub(crate) cwd: PathBuf,
}

impl Site {
    pub(crate) fn origin(&self) -> String {
        format!("http://{}:{}", self.host, self.port)
    }

    pub(crate) fn ref_key(&self) -> String {
        let input = format!("{}\0{}\0{}", self.pid, self.origin(), self.cwd.display());
        hex::encode(Sha256::digest(input.as_bytes()))[..32].to_string()
    }
}

fn dev_runtime_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)^(node|next-server.*|bun|deno|python[0-9.]*|ruby|php|java|dotnet|vite|uvicorn|gunicorn|go|esbuild)$",
        )
        .unwrap()
    })
}

fn root_link_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"^http://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]):\d+/?$").unwrap()
    })
}

fn run_lsof(args: &[&str]) -> std::io::Result<Vec<(char, String)>> {
    let uid = unsafe { libc::getuid() }.to_string();
    let mut cmd = std::process::Command::new("/usr/sbin/lsof");
    cmd.args(["-nP", "-a", "-u", &uid])
        .args(args)
        .arg("-F0pcnt")
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    let mut child = cmd.spawn()?;
    let mut stdout = child
        .stdout
        .take()
        .ok_or_else(|| std::io::Error::other("missing stdout"))?;
    let reader = std::thread::spawn(move || {
        let mut buf = Vec::new();
        let _ = stdout.read_to_end(&mut buf);
        buf
    });
    let deadline = Instant::now() + Duration::from_secs(2);
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(std::io::Error::new(
                        std::io::ErrorKind::TimedOut,
                        "lsof timeout",
                    ));
                }
                std::thread::sleep(Duration::from_millis(15));
            }
            Err(e) => return Err(e),
        }
    }
    let out = reader.join().map_err(|_| std::io::Error::other("join"))?;
    let mut fields = Vec::new();
    for raw in out.split(|&b| b == 0) {
        let trimmed = raw
            .iter()
            .position(|&b| b != b'\n')
            .map(|i| &raw[i..])
            .unwrap_or(&[]);
        if trimmed.is_empty() {
            continue;
        }
        let key = trimmed[0] as char;
        let val = String::from_utf8_lossy(&trimmed[1..]).into_owned();
        fields.push((key, val));
    }
    Ok(fields)
}

pub(crate) fn discover(project: &Path) -> std::io::Result<Vec<Site>> {
    let home = std::env::var_os("HOME").map(PathBuf::from);
    if !project.is_absolute() || project == Path::new("/") || home.as_deref() == Some(project) {
        return Ok(Vec::new());
    }
    let runtime = dev_runtime_re();
    let mut candidates: HashMap<u32, Vec<(String, u16, String)>> = HashMap::new();
    let mut pid: u32 = 0;
    let mut name = String::new();
    let mut family = String::new();

    for (key, value) in run_lsof(&["-iTCP", "-sTCP:LISTEN"])? {
        match key {
            'p' => {
                pid = value.parse::<u32>().unwrap_or(0);
                name.clear();
                family.clear();
            }
            'c' => name = value,
            't' => family = value,
            'n' if pid != 0 && runtime.is_match(&name) => {
                let Some((host, port_str)) = value.rsplit_once(':') else {
                    continue;
                };
                if !matches!(host, "*" | "127.0.0.1" | "[::1]") {
                    continue;
                }
                let Ok(port) = port_str.parse::<u16>() else {
                    continue;
                };
                if port < 1024 || matches!(port, 9222 | 9229) {
                    continue;
                }
                let ip = if family == "IPv6" {
                    "[::1]".to_string()
                } else {
                    "127.0.0.1".to_string()
                };
                candidates
                    .entry(pid)
                    .or_default()
                    .push((ip, port, name.clone()));
            }
            _ => {}
        }
    }
    if candidates.is_empty() {
        return Ok(Vec::new());
    }

    let pid_list = candidates
        .keys()
        .map(|p| p.to_string())
        .collect::<Vec<_>>()
        .join(",");
    let mut result: HashMap<String, Site> = HashMap::new();
    pid = 0;
    for (key, value) in run_lsof(&["-p", &pid_list, "-d", "cwd"])? {
        match key {
            'p' => pid = value.parse::<u32>().unwrap_or(0),
            'n' => {
                let Some(listeners) = candidates.get(&pid) else {
                    continue;
                };
                let cwd = PathBuf::from(&value);
                if !cwd.starts_with(project)
                    || cwd.components().any(|c| matches!(c, Component::ParentDir))
                {
                    continue;
                }
                for (host, port, name) in listeners {
                    let site = Site {
                        pid,
                        host: host.clone(),
                        port: *port,
                        name: name.clone(),
                        cwd: cwd.clone(),
                    };
                    result.insert(site.origin(), site);
                }
            }
            _ => {}
        }
    }

    let mut sites: Vec<Site> = result.into_values().collect();
    sites.sort_by_key(|s| s.port);
    sites.truncate(32);
    Ok(sites)
}

pub(crate) fn is_allowed(app: &App, device: &str, tid: &str, project: &Path) -> bool {
    let Some(proj_str) = project.to_str() else {
        return false;
    };
    app.device_active(device) && app.allowed(CWD_PROBE_TID, proj_str) && app.allowed(tid, proj_str)
}

fn invalid() -> Error {
    Error::new(400, "bad_preview", "无效的预览操作")
}

fn unavailable() -> Error {
    Error::new(409, "site_unavailable", "开发服务已停止或不属于当前项目")
}

fn viewport(body: &Value) -> Result<(i64, i64)> {
    let w = body
        .get("width")
        .and_then(|v| v.as_i64().filter(|_| !v.is_f64()))
        .ok_or_else(invalid)?;
    let h = body
        .get("height")
        .and_then(|v| v.as_i64().filter(|_| !v.is_f64()))
        .ok_or_else(invalid)?;
    if !(300..=1440).contains(&w) || !(360..=1200).contains(&h) {
        return Err(invalid());
    }
    Ok((w, h))
}

fn validate(action: &str, body: &Value) -> Result<()> {
    let obj = body.as_object().ok_or_else(invalid)?;
    let extra_fields: &[&str] = match action {
        "proxy" => &["ref", "link"],
        "open" => &["ref", "link", "width", "height"],
        "resize" => &["width", "height"],
        "tap" => &["x", "y"],
        "scroll" => &["x", "y", "dx", "dy"],
        "text" => &["text", "enter"],
        "release" | "list" | "frame" | "back" | "reload" | "close" | "erase" => &[],
        _ => return Err(invalid()),
    };
    for key in obj.keys() {
        if !matches!(key.as_str(), "action" | "session" | "tag")
            && !extra_fields.contains(&key.as_str())
        {
            return Err(invalid());
        }
    }
    if matches!(action, "open" | "resize") {
        viewport(body)?;
    }
    for key in ["ref", "link", "session", "tag", "text"] {
        if let Some(val) = obj.get(key) {
            let Some(s) = val.as_str() else {
                return Err(invalid());
            };
            if s.len() > 2048 {
                return Err(invalid());
            }
        }
    }
    if action == "text" && !obj.contains_key("text") {
        return Err(invalid());
    }
    if matches!(action, "tap" | "scroll") {
        for name in extra_fields {
            let val = obj.get(*name).ok_or_else(invalid)?;
            let num = val.as_f64().ok_or_else(invalid)?;
            if !num.is_finite() {
                return Err(invalid());
            }
            let (lo, hi) = if name.starts_with('d') {
                (-2.0, 2.0)
            } else {
                (0.0, 1.0)
            };
            if !(lo..=hi).contains(&num) {
                return Err(invalid());
            }
        }
    }
    Ok(())
}

fn link_path(site: &Site, link: &str, thread: &Value) -> Result<String> {
    if link.is_empty() {
        return Ok("/".into());
    }
    if link.bytes().any(|b| b <= 0x20 || b == b'\\') {
        return Err(invalid());
    }
    let parsed = Url::parse(link).map_err(|_| invalid())?;
    let host = parsed.host_str().unwrap_or("").trim_matches(['[', ']']);
    if parsed.scheme() != "http"
        || !matches!(host, "localhost" | "127.0.0.1" | "::1" | "0.0.0.0")
        || parsed.port() != Some(site.port)
        || !parsed.username().is_empty()
        || parsed.password().is_some()
        || link.contains('@')
            && link
                .split('/')
                .nth(2)
                .is_some_and(|auth| auth.contains('@'))
    {
        return Err(invalid());
    }
    let path = if parsed.path().is_empty() {
        "/"
    } else {
        parsed.path()
    };
    if path.starts_with("//") {
        return Err(invalid());
    }
    if path == "/" && parsed.query().is_none() && parsed.fragment().is_none() {
        return Ok("/".into());
    }
    let pattern = format!(
        r#"{}(?:$|[\s<>"'`\)\]\x{{ff0c}}\x{{3002}}])"#,
        regex::escape(link)
    );
    let re = Regex::new(&pattern).map_err(|_| invalid())?;
    if let Some(turns) = thread.get("turns").and_then(Value::as_array) {
        for turn in turns {
            if let Some(items) = turn.get("items").and_then(Value::as_array) {
                for item in items {
                    let field = match item.get("type").and_then(Value::as_str).unwrap_or("") {
                        "agentMessage" => "text",
                        "commandExecution" => "aggregatedOutput",
                        _ => continue,
                    };
                    if let Some(hay) = item.get(field).and_then(Value::as_str)
                        && re.is_match(hay)
                    {
                        let mut out = path.to_string();
                        if let Some(q) = parsed.query() {
                            out.push('?');
                            out.push_str(q);
                        }
                        if let Some(f) = parsed.fragment() {
                            out.push('#');
                            out.push_str(f);
                        }
                        return Ok(out);
                    }
                }
            }
        }
    }
    Err(invalid())
}

struct Session {
    key: String,
    tid: String,
    project: PathBuf,
    site: Site,
    browser: Browser,
    touched: Instant,
}

struct PreviewManager {
    sessions: Mutex<HashMap<String, Session>>,
    locks: Mutex<HashMap<String, Arc<AsyncMutex<()>>>>,
    reaper_running: AtomicBool,
}

fn manager() -> &'static PreviewManager {
    static MGR: OnceLock<PreviewManager> = OnceLock::new();
    MGR.get_or_init(|| PreviewManager {
        sessions: Mutex::new(HashMap::new()),
        locks: Mutex::new(HashMap::new()),
        reaper_running: AtomicBool::new(false),
    })
}

fn device_lock(device: &str) -> Arc<AsyncMutex<()>> {
    let mut locks = manager().locks.lock().unwrap();
    locks.retain(|_, v| Arc::strong_count(v) > 1);
    locks
        .entry(device.to_string())
        .or_insert_with(|| Arc::new(AsyncMutex::new(())))
        .clone()
}

async fn discard_session(device: &str) {
    let entry = manager().sessions.lock().unwrap().remove(device);
    if let Some(mut session) = entry {
        session.browser.close().await;
    }
}

fn spawn_session_reaper(app: App) {
    let mgr = manager();
    if mgr
        .reaper_running
        .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
        .is_err()
    {
        return;
    }
    tokio::spawn(async move {
        loop {
            tokio::time::sleep(Duration::from_secs(5)).await;
            let devices: Vec<String> = manager().sessions.lock().unwrap().keys().cloned().collect();
            if devices.is_empty() {
                manager().reaper_running.store(false, Ordering::Release);
                let nonempty = !manager().sessions.lock().unwrap().is_empty();
                if !nonempty
                    || manager()
                        .reaper_running
                        .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
                        .is_err()
                {
                    break;
                }
                continue;
            }
            for dev in devices {
                let lock = device_lock(&dev);
                let Ok(_guard) = lock.try_lock() else {
                    continue;
                };
                let stale = {
                    let sessions = manager().sessions.lock().unwrap();
                    sessions.get(&dev).is_some_and(|e| {
                        e.touched.elapsed() > SESSION_IDLE
                            || !is_allowed(&app, &dev, &e.tid, &e.project)
                    })
                };
                if stale {
                    discard_session(&dev).await;
                }
            }
        }
    });
}

fn random_session_key() -> String {
    let mut b = [0u8; 24];
    rand::rngs::OsRng.fill_bytes(&mut b);
    URL_SAFE_NO_PAD.encode(b)
}

pub async fn shutdown() {
    proxy::clear();
    let sessions = std::mem::take(&mut *manager().sessions.lock().unwrap());
    for mut entry in sessions.into_values() {
        entry.browser.close().await;
    }
}

pub async fn preview(app: &App, device: &str, tid: &str, body: Value) -> Result<Value> {
    let action = body
        .get("action")
        .and_then(Value::as_str)
        .ok_or_else(invalid)?;
    validate(action, &body)?;

    if action == "release" {
        if !app.preview_hosts.is_empty() {
            return Ok(
                proxy::release(device, tid, body.get("session").and_then(Value::as_str)).await,
            );
        }
        return Ok(json!({"ok": true}));
    }

    let mut target_project = PathBuf::new();
    let mut target_site: Option<Site> = None;
    let mut target_path = String::from("/");

    if matches!(action, "list" | "open" | "proxy") {
        let meta_res = app
            .call(
                "thread/read",
                json!({"threadId": tid, "includeTurns": false}),
            )
            .await?;
        let thread = meta_res.get("thread").ok_or_else(unavailable)?;
        let cwd = thread.get("cwd").and_then(Value::as_str).unwrap_or("");
        if !Path::new(cwd).is_absolute() || thread.get("id").and_then(Value::as_str) != Some(tid) {
            return Err(unavailable());
        }
        let project = std::fs::canonicalize(cwd).map_err(|_| unavailable())?;
        if !is_allowed(app, device, tid, &project) {
            return Err(Error::new(
                403,
                "project_required",
                "请先在 Mac 上授权此项目目录",
            ));
        }
        let proj_c = project.clone();
        let sites = tokio::task::spawn_blocking(move || discover(&proj_c))
            .await
            .map_err(|_| Error::new(503, "no_discovery", "无法读取项目服务"))?
            .map_err(|_| Error::new(503, "no_discovery", "无法读取项目服务"))?;

        if action == "list" {
            let list: Vec<Value> = sites
                .iter()
                .map(|s| json!({"ref": s.ref_key(), "port": s.port, "name": s.name}))
                .collect();
            return Ok(json!({
                "native": !app.preview_hosts.is_empty(),
                "sites": list,
            }));
        }

        let wanted_ref = body.get("ref").and_then(Value::as_str).unwrap_or("");
        let site = sites
            .into_iter()
            .find(|s| s.ref_key() == wanted_ref)
            .ok_or_else(unavailable)?;
        let link = body.get("link").and_then(Value::as_str).unwrap_or("");
        let path = if link.is_empty() || root_link_re().is_match(link) {
            link_path(&site, link, thread)?
        } else {
            if link.len() > 4096 {
                return Err(invalid());
            }
            let mut target = None;
            let mut cursor = Value::Null;
            for _ in 0..128 {
                let mut result=app.call("thread/items/list",json!({"threadId":tid,"sortDirection":"desc","limit":64,"deferImages":true,"cursor":cursor})).await?;
                let entries = result["data"].as_array_mut().ok_or_else(unavailable)?;
                let items: Vec<_> = entries.iter_mut().map(|v| v["item"].take()).collect();
                if let Ok(path) = link_path(&site, link, &json!({"turns":[{"items":items}]})) {
                    target = Some(path);
                    break;
                }
                if !result["nextCursor"].is_string() || cursor == result["nextCursor"] {
                    break;
                }
                cursor = result["nextCursor"].take();
            }
            target.ok_or_else(invalid)?
        };
        if action == "proxy" {
            if app.preview_hosts.is_empty() {
                return Err(unavailable());
            }
            return proxy::issue(app, device, tid, project, site, &path).await;
        }
        target_project = project;
        target_site = Some(site);
        target_path = path;
    }

    let lock = device_lock(device);
    let _guard = lock.lock().await;

    let session_key = if action == "open" {
        discard_session(device).await;
        if manager().sessions.lock().unwrap().len() >= MAX_SESSIONS {
            return Err(Error::new(429, "busy", "预览繁忙，请稍后重试"));
        }
        let site = target_site.ok_or_else(unavailable)?;
        let key = random_session_key();
        let session = Session {
            key: key.clone(),
            tid: tid.to_string(),
            project: target_project,
            browser: Browser::new(site.origin()),
            site,
            touched: Instant::now(),
        };
        manager()
            .sessions
            .lock()
            .unwrap()
            .insert(device.to_string(), session);
        spawn_session_reaper(app.clone());
        key
    } else {
        let wanted = body.get("session").and_then(Value::as_str);
        let sessions = manager().sessions.lock().unwrap();
        match sessions.get(device) {
            Some(entry) if entry.tid == tid && Some(entry.key.as_str()) == wanted => {
                entry.key.clone()
            }
            _ => {
                return Err(Error::new(409, "expired", "预览已结束，请重新打开"));
            }
        }
    };

    if action == "close" {
        discard_session(device).await;
        return Ok(json!({"ok": true}));
    }

    let run = tokio::time::timeout(Duration::from_secs(12), async {
        let mut session = manager()
            .sessions
            .lock()
            .unwrap()
            .remove(device)
            .ok_or_else(unavailable)?;

        let result: Result<Value> = async {
            if !is_allowed(app, device, tid, &session.project) {
                return Err(unavailable());
            }
            let proj_c = session.project.clone();
            let sites = tokio::task::spawn_blocking(move || discover(&proj_c))
                .await
                .map_err(|_| unavailable())?
                .map_err(|_| unavailable())?;
            if !sites.contains(&session.site) {
                return Err(unavailable());
            }
            if action == "open" {
                let (w, h) = viewport(&body)?;
                session
                    .browser
                    .start(&target_path, w, h)
                    .await
                    .map_err(|e| match e {
                        BrowserError::NotFound => {
                            Error::new(503, "no_browser", "请在 Mac 上安装 Chrome 或 Edge")
                        }
                        BrowserError::Io(_) => {
                            Error::new(503, "cannot_preview", "网页预览中断，请检查开发服务")
                        }
                    })?;
            } else {
                session.browser.interact(action, &body).await.map_err(|_| {
                    Error::new(503, "cannot_preview", "网页预览中断，请检查开发服务")
                })?;
            }
            let known = body.get("tag").and_then(Value::as_str);
            let mut frame =
                session.browser.frame(known).await.map_err(|_| {
                    Error::new(503, "cannot_preview", "网页预览中断，请检查开发服务")
                })?;
            if !is_allowed(app, device, tid, &session.project) {
                return Err(unavailable());
            }
            session.touched = Instant::now();
            if let Some(obj) = frame.as_object_mut() {
                obj.insert("session".into(), json!(session_key));
            }
            Ok(frame)
        }
        .await;

        if result.is_ok() {
            manager()
                .sessions
                .lock()
                .unwrap()
                .insert(device.to_string(), session);
        } else {
            session.browser.close().await;
        }
        result
    })
    .await;

    match run {
        Ok(Ok(val)) => Ok(val),
        Ok(Err(err)) => {
            discard_session(device).await;
            Err(err)
        }
        Err(_) => {
            discard_session(device).await;
            Err(Error::new(
                503,
                "cannot_preview",
                "网页预览中断，请检查开发服务",
            ))
        }
    }
}

pub async fn proxy(app: &App, host: &str, req: Request) -> Result<Response> {
    proxy::handle_request(app, host, req).await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_actions_and_links() {
        for (action, payload) in [
            ("url", json!({})),
            ("frame", json!({"url": "file:///file"})),
            ("tap", json!({"x": 0.5, "y": 2})),
            ("resize", json!({"width": 8192, "height": 700})),
            ("text", json!({"text": "a".repeat(2049)})),
        ] {
            assert!(
                validate(action, &payload).is_err(),
                "expected error for {action}"
            );
        }
        assert!(validate("open", &json!({"ref": "abc", "width": 390, "height": 780})).is_ok());

        let site = Site {
            pid: 42,
            host: "127.0.0.1".into(),
            port: 5173,
            name: "node".into(),
            cwd: PathBuf::from("/tmp/project"),
        };
        let url = "http://localhost:5173/posts?a=b#test";
        let thread = json!({"turns": [{"items": [{"type": "agentMessage", "text": format!("[post]({url})")}]}]});
        assert_eq!(link_path(&site, url, &thread).unwrap(), "/posts?a=b#test");

        let bad_thread = json!({"turns": [{"items": [{"type": "userMessage", "text": url}]}]});
        for invalid_url in [
            url,
            "http://localhost:8080/",
            "http://example.com:5173/",
            "http://other@localhost:5173/",
            "http://localhost:5173//example.com",
            "https://localhost:5173/",
            "file:///etc/hosts",
        ] {
            assert!(
                link_path(&site, invalid_url, &bad_thread).is_err(),
                "should reject {invalid_url}"
            );
        }
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn discovers_owned_listener_under_project() {
        let tmp = tempfile::tempdir().unwrap();
        let project = std::fs::canonicalize(tmp.path()).unwrap();
        let child_dir = project.join("frontend");
        std::fs::create_dir(&child_dir).unwrap();
        let other = project.join("other");
        std::fs::create_dir(&other).unwrap();

        let code = "import socket,time;s=socket.socket();s.bind(('127.0.0.1',0));s.listen();print(s.getsockname()[1],flush=True);time.sleep(8)";
        let mut proc = std::process::Command::new("python3")
            .args(["-c", code])
            .current_dir(&child_dir)
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let mut port_line = String::new();
        {
            use std::io::BufRead;
            let mut br = std::io::BufReader::new(proc.stdout.take().unwrap());
            br.read_line(&mut port_line).unwrap();
        }
        let port: u16 = port_line.trim().parse().unwrap();
        let found = discover(&project).unwrap();
        let other_found = discover(&other).unwrap();
        let _ = proc.kill();
        let _ = proc.wait();

        assert!(found.iter().any(|s| s.pid == proc.id() && s.port == port));
        assert!(other_found.is_empty());
    }
}
