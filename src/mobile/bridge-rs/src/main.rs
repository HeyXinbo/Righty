use axum::{
    Json,
    response::{IntoResponse, Response},
};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    path::{Path, PathBuf},
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::sync::Mutex as AsyncMutex;

mod actions;
mod api;
mod auth;
mod managed;
mod media;
mod models;
mod rpc;
mod sessions;
mod web;

type Result<T> = std::result::Result<T, Error>;
#[derive(Debug, Clone)]
pub struct Error {
    status: u16,
    code: String,
    message: String,
    extra: Value,
}
impl Error {
    fn unsupported(&self) -> bool {
        self.code == "codex_rpc_error"
            && [
                "method not found",
                "unsupported method",
                "unknown method",
                "unknown variant",
            ]
            .iter()
            .any(|key| self.message.to_lowercase().contains(key))
    }
    pub fn new(status: u16, code: &str, message: &str) -> Self {
        Self {
            status,
            code: code.into(),
            message: message.into(),
            extra: json!({}),
        }
    }
    fn invalid(msg: &str) -> Self {
        Self::new(400, "invalid_input", msg)
    }
    fn forbidden() -> Self {
        Self::new(403, "not_allowlisted", "当前项目已不在授权范围。")
    }
    fn offline() -> Self {
        Self::new(503, "codex_disconnected", "本地 Codex 共享服务暂未连接。")
    }
    fn store() -> Self {
        Self::new(500, "store", "无法读取设备配置")
    }
}
impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.code, self.message)
    }
}
impl std::error::Error for Error {}
impl IntoResponse for Error {
    fn into_response(mut self) -> Response {
        self.extra["error"] = json!(self.code);
        self.extra["message"] = json!(self.message);
        (
            http::StatusCode::from_u16(self.status)
                .unwrap_or(http::StatusCode::INTERNAL_SERVER_ERROR),
            Json(self.extra),
        )
            .into_response()
    }
}
fn strval(v: &Value) -> &str {
    v.as_str().unwrap_or_default()
}
fn items(v: &Value) -> &[Value] {
    v.as_array().map(Vec::as_slice).unwrap_or(&[])
}
fn hash(s: &str) -> String {
    hex::encode(Sha256::digest(s.as_bytes()))
}
fn now() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs_f64()
}
fn iso() -> String {
    chrono::Utc::now().to_rfc3339()
}
#[derive(Clone)]
pub struct App {
    pub home: PathBuf,
    pub root: PathBuf,
    pub all_dirs: bool,
    pub preview_hosts: Vec<String>,
    pub remote: Option<String>,
    pub preview_port: Option<u16>,
    auth: Arc<auth::Store>,
    rpc: rpc::Rpc,
    state: Arc<Mutex<sessions::State>>,
    writes: Arc<Mutex<HashMap<String, std::sync::Weak<AsyncMutex<()>>>>>,
    generation: tokio::sync::watch::Sender<u64>,
}
impl App {
    async fn call(&self, method: &str, params: Value) -> Result<Value> {
        self.rpc.call(method, params).await
    }
    async fn lock(&self, key: &str) -> tokio::sync::OwnedMutexGuard<()> {
        let lock = {
            let mut locks = self.writes.lock().unwrap();
            locks.retain(|_, v| v.strong_count() > 0);
            let lock = locks.get(key).and_then(|x| x.upgrade()).unwrap_or_default();
            locks.insert(key.into(), Arc::downgrade(&lock));
            lock
        };
        lock.lock_owned().await
    }
}
#[tokio::main(worker_threads = 4)]
async fn main() -> anyhow::Result<()> {
    unsafe {
        libc::umask(0o077);
    }
    managed::run().await
}
