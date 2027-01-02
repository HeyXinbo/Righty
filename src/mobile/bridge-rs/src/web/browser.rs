//! A disposable Chrome window. Only pixels and a small input vocabulary leave the Mac.

use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::os::unix::io::{FromRawFd, OwnedFd};
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tempfile::TempDir;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, ChildStdin};
use tokio::sync::{Mutex as AsyncMutex, Notify, oneshot};
use tokio::task::JoinHandle;
use url::Url;

const MAX_MSG_BYTES: usize = 10 * 1024 * 1024;

pub(super) fn chrome_path() -> Option<String> {
    let mut roots = vec![PathBuf::from("/Applications")];
    if let Some(home) = std::env::var_os("HOME") {
        roots.push(PathBuf::from(home).join("Applications"));
    }
    for root in roots {
        for name in ["Google Chrome", "Chromium", "Microsoft Edge"] {
            let exe = root.join(format!("{name}.app/Contents/MacOS/{name}"));
            if exe.is_file() {
                return Some(exe.to_string_lossy().into_owned());
            }
        }
    }
    if let Some(path_var) = std::env::var_os("PATH") {
        for bin in ["chromium", "google-chrome"] {
            for dir in std::env::split_paths(&path_var) {
                let candidate = dir.join(bin);
                if candidate.is_file() {
                    return Some(candidate.to_string_lossy().into_owned());
                }
            }
        }
    }
    None
}

fn reserve_sink_socket() -> std::io::Result<(OwnedFd, u16)> {
    let fd = unsafe { libc::socket(libc::AF_INET, libc::SOCK_STREAM, 0) };
    if fd < 0 {
        return Err(std::io::Error::last_os_error());
    }
    let owned = unsafe { OwnedFd::from_raw_fd(fd) };
    let mut addr: libc::sockaddr_in = unsafe { std::mem::zeroed() };
    addr.sin_family = libc::AF_INET as libc::sa_family_t;
    addr.sin_port = 0;
    addr.sin_addr.s_addr = u32::from_be_bytes([127, 0, 0, 1]).to_be();
    let res = unsafe {
        libc::bind(
            fd,
            &addr as *const libc::sockaddr_in as *const libc::sockaddr,
            std::mem::size_of::<libc::sockaddr_in>() as libc::socklen_t,
        )
    };
    if res != 0 {
        return Err(std::io::Error::last_os_error());
    }
    let mut len = std::mem::size_of::<libc::sockaddr_in>() as libc::socklen_t;
    let res = unsafe {
        libc::getsockname(
            fd,
            &mut addr as *mut libc::sockaddr_in as *mut libc::sockaddr,
            &mut len,
        )
    };
    if res != 0 {
        return Err(std::io::Error::last_os_error());
    }
    let port = u16::from_be(addr.sin_port);
    Ok((owned, port))
}

async fn read_nul_bounded<R: AsyncBufReadExt + Unpin>(
    reader: &mut R,
    limit: usize,
) -> std::io::Result<Option<Vec<u8>>> {
    let mut out = Vec::new();
    loop {
        let buf = reader.fill_buf().await?;
        if buf.is_empty() {
            return Ok(None);
        }
        if let Some(pos) = buf.iter().position(|&b| b == 0) {
            if out.len() + pos > limit {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::InvalidData,
                    "cdp message too large",
                ));
            }
            out.extend_from_slice(&buf[..pos]);
            reader.consume(pos + 1);
            return Ok(Some(out));
        }
        let len = buf.len();
        if out.len() + len > limit {
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                "cdp message too large",
            ));
        }
        out.extend_from_slice(buf);
        reader.consume(len);
    }
}

#[derive(Debug)]
pub(super) enum BrowserError {
    NotFound,
    Io(#[allow(dead_code)] String),
}

type PendingMap = Arc<Mutex<HashMap<u64, oneshot::Sender<Result<Value, String>>>>>;

pub(super) struct Browser {
    origin: String,
    child: Option<Child>,
    stdin: Arc<AsyncMutex<Option<ChildStdin>>>,
    reader: Option<JoinHandle<()>>,
    sink: Option<OwnedFd>,
    profile: Option<TempDir>,
    pending: PendingMap,
    serial: Arc<AtomicU64>,
    session: Option<String>,
    loaded: Arc<Notify>,
    width: i64,
    height: i64,
}

impl Browser {
    pub(super) fn new(origin: String) -> Self {
        Self {
            origin,
            child: None,
            stdin: Arc::new(AsyncMutex::new(None)),
            reader: None,
            sink: None,
            profile: None,
            pending: Arc::new(Mutex::new(HashMap::new())),
            serial: Arc::new(AtomicU64::new(0)),
            session: None,
            loaded: Arc::new(Notify::new()),
            width: 390,
            height: 780,
        }
    }

    pub(super) async fn start(
        &mut self,
        path: &str,
        width: i64,
        height: i64,
    ) -> Result<(), BrowserError> {
        let exe = chrome_path().ok_or(BrowserError::NotFound)?;
        let profile = tempfile::Builder::new()
            .prefix("righty-web-")
            .tempdir()
            .map_err(|e| BrowserError::Io(e.to_string()))?;
        let (sink, port) = reserve_sink_socket().map_err(|e| BrowserError::Io(e.to_string()))?;
        let ws = if let Some(rest) = self.origin.strip_prefix("http:") {
            format!("ws:{rest}")
        } else {
            self.origin.clone()
        };

        let mut cmd = tokio::process::Command::new("/bin/sh");
        cmd.arg("-c")
            .arg("exec 3<&0 4>&1; exec \"$@\" </dev/null >/dev/null")
            .arg("righty")
            .arg(&exe)
            .arg("--headless=new")
            .arg("--remote-debugging-pipe")
            .arg("--no-startup-window")
            .arg("--no-first-run")
            .arg("--no-default-browser-check")
            .arg("--disable-extensions")
            .arg("--disable-background-networking")
            .arg("--disable-sync")
            .arg("--mute-audio")
            .arg("--disable-notifications")
            .arg("--disable-component-update")
            .arg("--disable-quic")
            .arg("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
            .arg("--disable-features=Translate,MediaRouter,OptimizationHints")
            .arg(format!("--user-data-dir={}", profile.path().display()))
            .arg(format!("--proxy-server=http://127.0.0.1:{port}"))
            .arg(format!(
                "--proxy-bypass-list=<-loopback>;{};{ws}",
                self.origin
            ))
            .env_clear();
        for key in ["HOME", "TMPDIR", "PATH", "LANG"] {
            if let Some(val) = std::env::var_os(key) {
                cmd.env(key, val);
            }
        }
        cmd.stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());

        let mut child = cmd.spawn().map_err(|e| BrowserError::Io(e.to_string()))?;
        let child_stdin = child
            .stdin
            .take()
            .ok_or_else(|| BrowserError::Io("missing stdin".into()))?;
        let child_stdout = child
            .stdout
            .take()
            .ok_or_else(|| BrowserError::Io("missing stdout".into()))?;

        *self.stdin.lock().await = Some(child_stdin);
        self.child = Some(child);
        self.sink = Some(sink);
        self.profile = Some(profile);

        let pending = Arc::clone(&self.pending);
        let stdin_ref = Arc::clone(&self.stdin);
        let serial_ref = Arc::clone(&self.serial);
        let loaded_ref = Arc::clone(&self.loaded);
        let origin_ref = self.origin.clone();

        let reader = tokio::spawn(async move {
            let mut br = BufReader::new(child_stdout);
            while let Ok(Some(raw)) = read_nul_bounded(&mut br, MAX_MSG_BYTES).await {
                let Ok(msg) = serde_json::from_slice::<Value>(&raw) else {
                    break;
                };
                if let Some(id) = msg.get("id").and_then(Value::as_u64) {
                    let tx = pending.lock().unwrap().remove(&id);
                    if let Some(tx) = tx {
                        if msg.get("error").is_some() {
                            let _ = tx.send(Err("browser command failed".into()));
                        } else {
                            let _ = tx.send(Ok(msg.get("result").cloned().unwrap_or(json!({}))));
                        }
                    }
                    continue;
                }
                let event = msg.get("method").and_then(Value::as_str).unwrap_or("");
                let sid = msg.get("sessionId").and_then(Value::as_str);
                if event == "Fetch.requestPaused" {
                    let params = msg.get("params");
                    let req_id = params
                        .and_then(|p| p.get("requestId"))
                        .and_then(Value::as_str)
                        .unwrap_or("");
                    let url = params
                        .and_then(|p| p.get("request"))
                        .and_then(|r| r.get("url"))
                        .and_then(Value::as_str)
                        .unwrap_or("");
                    let allowed_prefix = format!("{origin_ref}/");
                    let reply = if url.starts_with(&allowed_prefix) {
                        json!({"method": "Fetch.continueRequest", "params": {"requestId": req_id}})
                    } else {
                        json!({"method": "Fetch.failRequest", "params": {"requestId": req_id, "errorReason": "BlockedByClient"}})
                    };
                    let _ = send_raw(&stdin_ref, &serial_ref, sid, reply).await;
                } else if event == "Page.javascriptDialogOpening" {
                    let reply = json!({
                        "method": "Page.handleJavaScriptDialog",
                        "params": {"accept": false}
                    });
                    let _ = send_raw(&stdin_ref, &serial_ref, sid, reply).await;
                } else if event == "Page.loadEventFired" {
                    loaded_ref.notify_waiters();
                }
            }
            let mut map = pending.lock().unwrap();
            for (_, tx) in map.drain() {
                let _ = tx.send(Err("browser closed".into()));
            }
        });
        self.reader = Some(reader);

        self.call("Browser.setDownloadBehavior", json!({"behavior": "deny"}))
            .await?;
        let target = self
            .call("Target.createTarget", json!({"url": "about:blank"}))
            .await?;
        let target_id = target
            .get("targetId")
            .and_then(Value::as_str)
            .ok_or_else(|| BrowserError::Io("missing targetId".into()))?;
        let attached = self
            .call(
                "Target.attachToTarget",
                json!({"targetId": target_id, "flatten": true}),
            )
            .await?;
        let sid = attached
            .get("sessionId")
            .and_then(Value::as_str)
            .ok_or_else(|| BrowserError::Io("missing sessionId".into()))?;
        self.session = Some(sid.to_string());

        self.call("Page.enable", json!({})).await?;
        self.call(
            "Page.setInterceptFileChooserDialog",
            json!({"enabled": true}),
        )
        .await?;
        self.call("Network.setBypassServiceWorker", json!({"bypass": true}))
            .await?;
        self.call("Fetch.enable", json!({"patterns": [{"urlPattern": "*"}]}))
            .await?;
        self.resize(width, height).await?;
        let nav = self
            .call(
                "Page.navigate",
                json!({"url": format!("{}{path}", self.origin)}),
            )
            .await?;
        if nav
            .get("errorText")
            .and_then(Value::as_str)
            .is_some_and(|s| !s.is_empty())
        {
            return Err(BrowserError::Io("navigation failed".into()));
        }
        let _ = tokio::time::timeout(Duration::from_secs(2), self.loaded.notified()).await;
        tokio::time::sleep(Duration::from_millis(120)).await;
        Ok(())
    }

    async fn call(&self, method: &str, params: Value) -> Result<Value, BrowserError> {
        if self.reader.as_ref().is_some_and(|h| h.is_finished()) {
            return Err(BrowserError::Io("browser closed".into()));
        }
        let (tx, rx) = oneshot::channel();
        let id = self.serial.fetch_add(1, Ordering::AcqRel) + 1;
        self.pending.lock().unwrap().insert(id, tx);
        let mut msg = json!({"method": method, "id": id, "params": params});
        if let Some(ref sid) = self.session {
            msg["sessionId"] = Value::String(sid.clone());
        }
        let mut bytes = serde_json::to_vec(&msg).map_err(|e| BrowserError::Io(e.to_string()))?;
        bytes.push(0);
        {
            let mut guard = self.stdin.lock().await;
            let Some(ref mut stdin) = *guard else {
                self.pending.lock().unwrap().remove(&id);
                return Err(BrowserError::Io("browser closed".into()));
            };
            if let Err(e) = stdin.write_all(&bytes).await {
                self.pending.lock().unwrap().remove(&id);
                return Err(BrowserError::Io(e.to_string()));
            }
            let _ = stdin.flush().await;
        }
        rx.await
            .map_err(|_| BrowserError::Io("browser closed".into()))?
            .map_err(BrowserError::Io)
    }

    pub(super) async fn resize(&mut self, width: i64, height: i64) -> Result<(), BrowserError> {
        self.width = width;
        self.height = height;
        let mobile = width < 768;
        let scale = if mobile { 2 } else { 1 };
        self.call(
            "Emulation.setDeviceMetricsOverride",
            json!({
                "width": width,
                "height": height,
                "mobile": mobile,
                "deviceScaleFactor": scale,
            }),
        )
        .await?;
        Ok(())
    }

    pub(super) async fn interact(
        &mut self,
        action: &str,
        body: &Value,
    ) -> Result<(), BrowserError> {
        match action {
            "resize" => {
                let w = body
                    .get("width")
                    .and_then(Value::as_i64)
                    .unwrap_or(self.width);
                let h = body
                    .get("height")
                    .and_then(Value::as_i64)
                    .unwrap_or(self.height);
                self.resize(w, h).await?;
            }
            "reload" => {
                self.call("Page.reload", json!({"ignoreCache": true}))
                    .await?;
            }
            "back" => {
                let history = self.call("Page.getNavigationHistory", json!({})).await?;
                let current = history
                    .get("currentIndex")
                    .and_then(Value::as_i64)
                    .unwrap_or(0);
                if current > 1
                    && let Some(entries) = history.get("entries").and_then(Value::as_array)
                    && let Some(entry_id) = entries
                        .get((current - 1) as usize)
                        .and_then(|e| e.get("id"))
                {
                    self.call("Page.navigateToHistoryEntry", json!({"entryId": entry_id}))
                        .await?;
                }
            }
            "tap" => {
                let x = body.get("x").and_then(Value::as_f64).unwrap_or(0.0) * self.width as f64;
                let y = body.get("y").and_then(Value::as_f64).unwrap_or(0.0) * self.height as f64;
                for kind in ["mousePressed", "mouseReleased"] {
                    self.call(
                        "Input.dispatchMouseEvent",
                        json!({"type": kind, "x": x, "y": y, "button": "left", "clickCount": 1}),
                    )
                    .await?;
                }
            }
            "scroll" => {
                let x = body.get("x").and_then(Value::as_f64).unwrap_or(0.0) * self.width as f64;
                let y = body.get("y").and_then(Value::as_f64).unwrap_or(0.0) * self.height as f64;
                let dx = body.get("dx").and_then(Value::as_f64).unwrap_or(0.0) * self.width as f64;
                let dy = body.get("dy").and_then(Value::as_f64).unwrap_or(0.0) * self.height as f64;
                self.call(
                    "Input.dispatchMouseEvent",
                    json!({"type": "mouseWheel", "x": x, "y": y, "deltaX": dx, "deltaY": dy}),
                )
                .await?;
            }
            "text" => {
                let text = body.get("text").and_then(Value::as_str).unwrap_or("");
                if !text.is_empty() {
                    self.call("Input.insertText", json!({"text": text})).await?;
                }
                if body.get("enter").and_then(Value::as_bool) == Some(true) {
                    for kind in ["keyDown", "keyUp"] {
                        let key_text = if kind == "keyDown" { "\r" } else { "" };
                        self.call(
                            "Input.dispatchKeyEvent",
                            json!({
                                "type": kind,
                                "key": "Enter",
                                "code": "Enter",
                                "windowsVirtualKeyCode": 13,
                                "text": key_text,
                            }),
                        )
                        .await?;
                    }
                }
            }
            "erase" => {
                for kind in ["keyDown", "keyUp"] {
                    self.call(
                        "Input.dispatchKeyEvent",
                        json!({"type": kind, "key": "Backspace", "windowsVirtualKeyCode": 8}),
                    )
                    .await?;
                }
            }
            _ => {}
        }
        if action != "frame" {
            let delay_ms = if matches!(action, "reload" | "back") {
                200
            } else {
                70
            };
            tokio::time::sleep(Duration::from_millis(delay_ms)).await;
        }
        Ok(())
    }

    pub(super) async fn frame(&self, known: Option<&str>) -> Result<Value, BrowserError> {
        let tree = self.call("Page.getFrameTree", json!({})).await?;
        let url = tree
            .get("frameTree")
            .and_then(|ft| ft.get("frame"))
            .and_then(|f| f.get("url"))
            .and_then(Value::as_str)
            .unwrap_or("");
        let allowed_prefix = format!("{}/", self.origin);
        if !url.starts_with(&allowed_prefix) {
            return Err(BrowserError::Io("outside project".into()));
        }
        let shot = self
            .call(
                "Page.captureScreenshot",
                json!({"format": "jpeg", "quality": 83, "optimizeForSpeed": true}),
            )
            .await?;
        let image = shot
            .get("data")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let tag = hex::encode(Sha256::digest(image.as_bytes()))[..20].to_string();
        let path_str = Url::parse(url)
            .ok()
            .map(|u| u.path().chars().take(160).collect::<String>())
            .unwrap_or_else(|| "/".into());
        let img_val = if known == Some(tag.as_str()) {
            Value::Null
        } else {
            Value::String(image)
        };
        Ok(json!({
            "tag": tag,
            "image": img_val,
            "path": path_str,
            "width": self.width,
            "height": self.height,
        }))
    }

    pub(super) async fn close(&mut self) {
        self.stdin.lock().await.take();
        if let Some(mut child) = self.child.take()
            && tokio::time::timeout(Duration::from_millis(1500), child.wait())
                .await
                .is_err()
        {
            let _ = child.kill().await;
            let _ = child.wait().await;
        }
        if let Some(reader) = self.reader.take() {
            reader.abort();
            let _ = reader.await;
        }
        self.sink.take();
        if let Some(profile) = self.profile.take() {
            let path: PathBuf = profile.keep();
            let _ = tokio::task::spawn_blocking(move || {
                let _ = std::fs::remove_dir_all(Path::new(&path));
            })
            .await;
        }
    }
}

async fn send_raw(
    stdin_ref: &Arc<AsyncMutex<Option<ChildStdin>>>,
    serial_ref: &Arc<AtomicU64>,
    session_id: Option<&str>,
    mut msg: Value,
) -> std::io::Result<()> {
    let id = serial_ref.fetch_add(1, Ordering::AcqRel) + 1;
    msg["id"] = json!(id);
    if let Some(sid) = session_id {
        msg["sessionId"] = Value::String(sid.to_string());
    }
    let mut bytes = serde_json::to_vec(&msg).unwrap_or_default();
    bytes.push(0);
    let mut guard = stdin_ref.lock().await;
    if let Some(ref mut stdin) = *guard {
        stdin.write_all(&bytes).await?;
        let _ = stdin.flush().await;
    }
    Ok(())
}
