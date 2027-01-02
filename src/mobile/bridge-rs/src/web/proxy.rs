//! Authenticated reverse proxy on separate HTTPS origins, reached only via the tunnel.

use super::{Site, discover, is_allowed};
use crate::{App, Error, Result};
use axum::body::Body;
use axum::extract::ws::{Message as AxumWsMsg, WebSocket, WebSocketUpgrade};
use axum::extract::{FromRequestParts, Request};
use axum::response::Response;
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use futures_util::{SinkExt, StreamExt};
use http::{HeaderMap, HeaderName, HeaderValue, StatusCode, header};
use rand::RngCore;
use reqwest::redirect::Policy;
use serde_json::{Value, json};
use std::collections::{HashMap, VecDeque};
use std::net::IpAddr;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};
use tokio::net::TcpStream;
use tokio::sync::Mutex as AsyncMutex;
use tokio_tungstenite::tungstenite::Message as TungWsMsg;
use tokio_tungstenite::tungstenite::handshake::client::generate_key;
use tokio_tungstenite::tungstenite::protocol::WebSocketConfig;
use url::Url;

pub(super) const PREFIX: &str = "/.righty-preview/";
pub(super) const COOKIE: &str = "__Host-righty-preview";
const TTL: Duration = Duration::from_secs(1800);
const TICKET_TTL: Duration = Duration::from_secs(60);
const MAX_TICKETS: usize = 8;
const MAX_IN_FLIGHT: usize = 72;
const MAX_BODY_BYTES: usize = 20 * 1024 * 1024;
const MAX_TICKET_BODY: usize = 96;
const MAX_WS_BYTES: usize = 4 * 1024 * 1024;

const PRIVATE_HEADERS: &[(&str, &str)] = &[
    ("cache-control", "private, no-store, no-transform"),
    ("cloudflare-cdn-cache-control", "no-store"),
    ("referrer-policy", "no-referrer"),
    ("x-content-type-options", "nosniff"),
    ("x-robots-tag", "noindex, nofollow"),
    ("origin-agent-cluster", "?1"),
    ("strict-transport-security", "max-age=31536000"),
];

const BOOT_TEMPLATE: &str = r#"<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Righty</title></head><body>Righty · …<script nonce="NONCE">
(async () => {
  const ticket = location.hash.slice(1);
  history.replaceState(null, "", location.pathname);
  const reply = status => {
    if (parent !== window) parent.postMessage({rightyPreview:status}, "PARENT");
  };
  try {
    if (!ticket) throw Error();
    const response = await fetch("./redeem", {method:"POST", body:ticket, redirect:"error"});
    if (!response.ok) throw Error();
    const {path} = await response.json();
    if (!(await fetch("./check")).ok) throw Error();
    reply("ready");
    location.replace(location.origin + path);
  } catch {
    reply("expired");
    document.body.textContent = "预览链接已失效，请从 Righty 重新打开。 Preview expired. Reopen from Righty.";
  }
})();
</script></body></html>"#;

fn random_token(bytes: usize) -> String {
    let mut buf = vec![0u8; bytes];
    rand::rngs::OsRng.fill_bytes(&mut buf);
    URL_SAFE_NO_PAD.encode(&buf)
}

fn ct_eq(a: &[u8], b: &[u8]) -> bool {
    if a.is_empty() || a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for (x, y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

fn parent_host(app: &App) -> String {
    let Some(raw) = app.remote.as_deref() else {
        return String::new();
    };
    let s = raw.trim();
    let stripped = s
        .strip_prefix("https://")
        .or_else(|| s.strip_prefix("http://"))
        .unwrap_or(s);
    stripped.split('/').next().unwrap_or("").to_string()
}

fn with_private(mut builder: http::response::Builder) -> http::response::Builder {
    for (k, v) in PRIVATE_HEADERS {
        builder = builder.header(HeaderName::from_static(k), HeaderValue::from_static(v));
    }
    builder
}

fn empty_response(status: StatusCode) -> Response {
    with_private(Response::builder().status(status))
        .body(Body::empty())
        .unwrap()
}

fn expired_response() -> Response {
    with_private(
        Response::builder()
            .status(StatusCode::UNAUTHORIZED)
            .header(header::CONTENT_TYPE, "text/plain; charset=utf-8"),
    )
    .body(Body::from("Preview expired. Reopen from Righty."))
    .unwrap()
}

fn header_values<'a>(headers: &'a HeaderMap, name: &str) -> Vec<&'a str> {
    headers
        .get_all(name)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .collect()
}

fn cookie_value(headers: &HeaderMap, name: &str) -> Option<String> {
    for val in headers.get_all(header::COOKIE).iter() {
        let Ok(s) = val.to_str() else {
            continue;
        };
        for pair in s.split(';') {
            if let Some((k, v)) = pair.trim().split_once('=')
                && k.trim() == name
            {
                return Some(v.trim().to_string());
            }
        }
    }
    None
}

struct Lease {
    host: String,
    device: String,
    tid: String,
    project: PathBuf,
    site: Site,
    key: String,
    cookie: String,
    tickets: Mutex<VecDeque<(String, Instant, String)>>,
    deadline: Mutex<Instant>,
    // Keep dev cookies server-side, scoped to one lease. Never relay a browser
    // cookie, Set-Cookie domain, tunnel identity, or shared connection pool.
    client: reqwest::Client,
    upstream_cookies: Mutex<HashMap<String, String>>,
}

impl Lease {
    fn new(host: String, device: String, tid: String, project: PathBuf, site: Site) -> Self {
        let client = reqwest::Client::builder()
            .no_proxy()
            .redirect(Policy::none())
            .connect_timeout(Duration::from_secs(4))
            .timeout(Duration::from_secs(45))
            .pool_max_idle_per_host(32)
            .build()
            .expect("reqwest client");
        Self {
            host,
            device,
            tid,
            project,
            site,
            key: random_token(32),
            cookie: random_token(32),
            tickets: Mutex::new(VecDeque::new()),
            deadline: Mutex::new(Instant::now() + TICKET_TTL),
            client,
            upstream_cookies: Mutex::new(HashMap::new()),
        }
    }

    fn issue_ticket(&self, path: &str) -> String {
        let now = Instant::now();
        let mut tickets = self.tickets.lock().unwrap();
        tickets.retain(|(_, exp, _)| *exp > now);
        while tickets.len() >= MAX_TICKETS {
            tickets.pop_front();
        }
        let token = random_token(32);
        tickets.push_back((token.clone(), now + TICKET_TTL, path.to_string()));
        format!("https://{}{PREFIX}open#{token}", self.host)
    }

    fn redeem_ticket(&self, token: &str) -> Option<String> {
        let now = Instant::now();
        let mut tickets = self.tickets.lock().unwrap();
        let pos = tickets.iter().position(|(k, _, _)| k == token)?;
        let (_, exp, path) = tickets.remove(pos)?;
        if exp <= now {
            return None;
        }
        Some(path)
    }

    fn not_expired(&self) -> bool {
        *self.deadline.lock().unwrap() > Instant::now()
    }

    fn extend(&self) {
        *self.deadline.lock().unwrap() = Instant::now() + TTL;
    }

    fn store_upstream_cookies(&self, headers: &HeaderMap) {
        let mut jar = self.upstream_cookies.lock().unwrap();
        for raw in headers.get_all(header::SET_COOKIE).iter() {
            let Ok(s) = raw.to_str() else {
                continue;
            };
            let first = s.split(';').next().unwrap_or("").trim();
            if let Some((k, v)) = first.split_once('=') {
                let k = k.trim();
                let v = v.trim();
                if !k.is_empty() {
                    if v.is_empty() {
                        jar.remove(k);
                    } else {
                        jar.insert(k.to_string(), v.to_string());
                    }
                }
            }
        }
    }

    fn upstream_cookie_header(&self) -> Option<String> {
        let jar = self.upstream_cookies.lock().unwrap();
        if jar.is_empty() {
            return None;
        }
        let joined = jar
            .iter()
            .map(|(k, v)| format!("{k}={v}"))
            .collect::<Vec<_>>()
            .join("; ");
        Some(joined)
    }
}

struct ProxyState {
    leases: Mutex<HashMap<String, Arc<Lease>>>,
    checks: AsyncMutex<HashMap<PathBuf, (Instant, Vec<Site>)>>,
    in_flight: AtomicUsize,
    reaper_running: AtomicBool,
}

fn state() -> &'static ProxyState {
    static STATE: OnceLock<ProxyState> = OnceLock::new();
    STATE.get_or_init(|| ProxyState {
        leases: Mutex::new(HashMap::new()),
        checks: AsyncMutex::new(HashMap::new()),
        in_flight: AtomicUsize::new(0),
        reaper_running: AtomicBool::new(false),
    })
}

struct InFlightGuard;
impl Drop for InFlightGuard {
    fn drop(&mut self) {
        state().in_flight.fetch_sub(1, Ordering::AcqRel);
    }
}

pub(super) fn clear() {
    state().leases.lock().unwrap().clear();
}
fn lease_active(app: &App, lease: &Arc<Lease>) -> bool {
    let same = state()
        .leases
        .lock()
        .unwrap()
        .get(&lease.host)
        .is_some_and(|cur| Arc::ptr_eq(cur, lease));
    same && lease.not_expired() && is_allowed(app, &lease.device, &lease.tid, &lease.project)
}

async fn drop_lease(lease: &Arc<Lease>) {
    let removed = {
        let mut leases = state().leases.lock().unwrap();
        if leases
            .get(&lease.host)
            .is_some_and(|cur| Arc::ptr_eq(cur, lease))
        {
            leases.remove(&lease.host)
        } else {
            None
        }
    };
    if removed.is_some() {
        state().checks.lock().await.remove(&lease.project);
    }
}

async fn lease_valid(app: &App, lease: &Arc<Lease>) -> bool {
    if !lease_active(app, lease) {
        return false;
    }
    let sites = {
        let mut checks = state().checks.lock().await;
        let cached = checks
            .get(&lease.project)
            .filter(|(until, _)| Instant::now() < *until)
            .map(|(_, s)| s.clone());
        if let Some(s) = cached {
            s
        } else {
            let proj = lease.project.clone();
            let discovered = tokio::task::spawn_blocking(move || discover(&proj)).await;
            let Ok(Ok(s)) = discovered else {
                return false;
            };
            checks.insert(
                lease.project.clone(),
                (Instant::now() + Duration::from_millis(250), s.clone()),
            );
            s
        }
    };
    sites.iter().any(|s| s == &lease.site) && lease_active(app, lease)
}

fn spawn_reaper(app: App) {
    let st = state();
    if st
        .reaper_running
        .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
        .is_err()
    {
        return;
    }
    tokio::spawn(async move {
        loop {
            tokio::time::sleep(Duration::from_secs(5)).await;
            let snapshot: Vec<Arc<Lease>> =
                state().leases.lock().unwrap().values().cloned().collect();
            if snapshot.is_empty() {
                state().reaper_running.store(false, Ordering::Release);
                // Guard against race where a lease was added right before clearing the flag.
                let nonempty = !state().leases.lock().unwrap().is_empty();
                if !nonempty
                    || state()
                        .reaper_running
                        .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
                        .is_err()
                {
                    break;
                }
                continue;
            }
            for lease in snapshot {
                if !lease_valid(&app, &lease).await {
                    drop_lease(&lease).await;
                }
            }
        }
    });
}

pub(super) async fn issue(
    app: &App,
    device: &str,
    tid: &str,
    project: PathBuf,
    site: Site,
    path: &str,
) -> Result<Value> {
    let existing_all: Vec<Arc<Lease>> = state().leases.lock().unwrap().values().cloned().collect();
    for entry in existing_all {
        if !lease_active(app, &entry) {
            drop_lease(&entry).await;
        }
    }

    let lease = {
        let mut leases = state().leases.lock().unwrap();
        let reused = leases
            .values()
            .find(|e| e.device == device && e.tid == tid && e.project == project && e.site == site)
            .cloned();
        if let Some(l) = reused {
            l
        } else {
            let Some(host) = app.preview_hosts.iter().find(|h| !leases.contains_key(*h)) else {
                return Err(Error::new(
                    429,
                    "no_slot",
                    "预览地址都在使用中，请切换到兼容模式",
                ));
            };
            let l = Arc::new(Lease::new(
                host.clone(),
                device.to_string(),
                tid.to_string(),
                project,
                site,
            ));
            leases.insert(host.clone(), Arc::clone(&l));
            l
        }
    };

    spawn_reaper(app.clone());
    Ok(json!({
        "session": lease.key,
        "url": lease.issue_ticket(path),
        "external": lease.issue_ticket(path),
        "expiresIn": TICKET_TTL.as_secs(),
    }))
}

pub(super) async fn release(device: &str, tid: &str, session: Option<&str>) -> Value {
    let Some(session_key) = session else {
        return json!({"ok": true});
    };
    let all: Vec<Arc<Lease>> = state().leases.lock().unwrap().values().cloned().collect();
    for lease in all {
        if lease.device == device && lease.tid == tid && lease.key == session_key {
            drop_lease(&lease).await;
        }
    }
    json!({"ok": true})
}

async fn authorize_headers(app: &App, headers: &HeaderMap, host: &str) -> Option<Arc<Lease>> {
    let lease = state().leases.lock().unwrap().get(host).cloned()?;
    let token = cookie_value(headers, COOKIE)?;
    if !token.is_ascii() || !ct_eq(lease.cookie.as_bytes(), token.as_bytes()) {
        return None;
    }
    if !lease_valid(app, &lease).await {
        drop_lease(&lease).await;
        return None;
    }
    Some(lease)
}

fn validate_target_path(uri: &http::Uri, site: &Site) -> std::result::Result<(String, Url), ()> {
    let raw = uri.path_and_query().map(|pq| pq.as_str()).unwrap_or("/");
    if !raw.starts_with('/') || raw.starts_with("//") || raw.contains('\\') || raw.contains('#') {
        return Err(());
    }
    let full = format!("{}{raw}", site.origin());
    let parsed = Url::parse(&full).map_err(|_| ())?;
    let expected_host = site.host.trim_matches(['[', ']']);
    let parsed_host = parsed.host_str().unwrap_or("").trim_matches(['[', ']']);
    if parsed_host != expected_host || parsed.port() != Some(site.port) {
        return Err(());
    }
    Ok((raw.to_string(), parsed))
}

fn is_ws_upgrade(headers: &HeaderMap) -> bool {
    let has_upgrade = headers
        .get(header::UPGRADE)
        .and_then(|v| v.to_str().ok())
        .is_some_and(|v| v.eq_ignore_ascii_case("websocket"));
    has_upgrade && headers.contains_key("sec-websocket-key")
}

fn parse_client_subprotocols(headers: &HeaderMap) -> Vec<String> {
    let mut out = Vec::new();
    for val in headers.get_all("sec-websocket-protocol").iter() {
        if let Ok(s) = val.to_str() {
            for p in s.split(',') {
                let p = p.trim();
                if !p.is_empty() {
                    out.push(p.to_string());
                }
            }
        }
    }
    out
}

async fn handle_websocket(app: &App, host: &str, req: Request) -> Response {
    let origin = format!("https://{host}");
    if header_values(req.headers(), "origin") != [origin.as_str()] {
        return empty_response(StatusCode::FORBIDDEN);
    }
    let Some(lease) = authorize_headers(app, req.headers(), host).await else {
        return expired_response();
    };
    let Ok((raw_path, _)) = validate_target_path(req.uri(), &lease.site) else {
        return empty_response(StatusCode::BAD_GATEWAY);
    };
    let protocols = parse_client_subprotocols(req.headers());
    let site_ip = lease.site.host.trim_matches(['[', ']']);
    let addr = format!("{}:{}", lease.site.host, lease.site.port);
    let tcp = match tokio::time::timeout(Duration::from_secs(5), TcpStream::connect(&addr)).await {
        Ok(Ok(stream)) => stream,
        _ => return empty_response(StatusCode::BAD_GATEWAY),
    };

    let ws_uri = format!("ws://{}:{}{raw_path}", lease.site.host, lease.site.port);
    let mut req_builder = http::Request::builder()
        .uri(&ws_uri)
        .header("Host", format!("{site_ip}:{}", lease.site.port))
        .header("Connection", "Upgrade")
        .header("Upgrade", "websocket")
        .header("Sec-WebSocket-Version", "13")
        .header("Sec-WebSocket-Key", generate_key())
        .header("Origin", lease.site.origin());
    if !protocols.is_empty() {
        req_builder = req_builder.header("Sec-WebSocket-Protocol", protocols.join(", "));
    }
    let Ok(ws_req) = req_builder.body(()) else {
        return empty_response(StatusCode::BAD_GATEWAY);
    };

    let cfg = WebSocketConfig {
        max_message_size: Some(MAX_WS_BYTES),
        max_frame_size: Some(MAX_WS_BYTES),
        ..Default::default()
    };

    let (upstream, ws_resp) = match tokio::time::timeout(
        Duration::from_secs(5),
        tokio_tungstenite::client_async_with_config(ws_req, tcp, Some(cfg)),
    )
    .await
    {
        Ok(Ok(pair)) => pair,
        _ => return empty_response(StatusCode::BAD_GATEWAY),
    };

    let negotiated = ws_resp
        .headers()
        .get("sec-websocket-protocol")
        .and_then(|v| v.to_str().ok())
        .map(String::from);

    let (mut parts, _body) = req.into_parts();
    let Ok(ws_upgrade) = WebSocketUpgrade::from_request_parts(&mut parts, &()).await else {
        return empty_response(StatusCode::BAD_REQUEST);
    };
    let ws_upgrade = if let Some(proto) = negotiated {
        ws_upgrade.protocols([proto])
    } else {
        ws_upgrade
    };

    let app_clone = app.clone();
    ws_upgrade.on_upgrade(move |client_ws: WebSocket| async move {
        let (mut up_tx, mut up_rx) = upstream.split();
        let (mut cli_tx, mut cli_rx) = client_ws.split();

        let lease_c1 = Arc::clone(&lease);
        let app_c1 = app_clone.clone();
        let mut to_mac = tokio::spawn(async move {
            while lease_active(&app_c1, &lease_c1) {
                match cli_rx.next().await {
                    Some(Ok(AxumWsMsg::Text(s))) => {
                        if !lease_active(&app_c1, &lease_c1) {
                            break;
                        }
                        if up_tx.send(TungWsMsg::Text(s.to_string())).await.is_err() {
                            break;
                        }
                    }
                    Some(Ok(AxumWsMsg::Binary(b))) => {
                        if !lease_active(&app_c1, &lease_c1) {
                            break;
                        }
                        if up_tx.send(TungWsMsg::Binary(b.to_vec())).await.is_err() {
                            break;
                        }
                    }
                    Some(Ok(AxumWsMsg::Ping(b))) => {
                        let _ = up_tx.send(TungWsMsg::Ping(b.to_vec())).await;
                    }
                    Some(Ok(AxumWsMsg::Pong(b))) => {
                        let _ = up_tx.send(TungWsMsg::Pong(b.to_vec())).await;
                    }
                    Some(Ok(AxumWsMsg::Close(_))) | None | Some(Err(_)) => break,
                }
            }
            let _ = up_tx.close().await;
        });

        let lease_c2 = Arc::clone(&lease);
        let app_c2 = app_clone.clone();
        let mut to_phone = tokio::spawn(async move {
            while let Some(Ok(msg)) = up_rx.next().await {
                if !lease_active(&app_c2, &lease_c2) {
                    break;
                }
                let res = match msg {
                    TungWsMsg::Text(s) => cli_tx.send(AxumWsMsg::Text(s.into())).await,
                    TungWsMsg::Binary(b) => cli_tx.send(AxumWsMsg::Binary(b.into())).await,
                    TungWsMsg::Ping(b) => cli_tx.send(AxumWsMsg::Ping(b.into())).await,
                    TungWsMsg::Pong(b) => cli_tx.send(AxumWsMsg::Pong(b.into())).await,
                    TungWsMsg::Close(_) => break,
                    TungWsMsg::Frame(_) => continue,
                };
                if res.is_err() {
                    break;
                }
            }
            let _ = cli_tx.close().await;
        });

        let lease_c3 = Arc::clone(&lease);
        let app_c3 = app_clone;
        let mut watch = tokio::spawn(async move {
            while lease_active(&app_c3, &lease_c3) {
                tokio::time::sleep(Duration::from_secs(2)).await;
            }
        });

        tokio::select! {
            _ = &mut to_mac => {},
            _ = &mut to_phone => {},
            _ = &mut watch => {},
        }
        to_mac.abort();
        to_phone.abort();
        watch.abort();
    })
}

fn rewrite_location(raw: &str, site: &Site) -> Option<String> {
    let parsed = match Url::parse(raw) {
        Ok(u) => u,
        Err(url::ParseError::RelativeUrlWithoutBase) => {
            if raw.starts_with("//") || raw.contains('\\') {
                return None;
            }
            return Some(raw.to_string());
        }
        Err(_) => return None,
    };
    let expected_host = site.host.trim_matches(['[', ']']);
    if parsed.has_host() {
        let host = parsed.host_str().unwrap_or("").trim_matches(['[', ']']);
        if parsed.scheme() != "http"
            || (host != "localhost" && host != expected_host)
            || parsed.port() != Some(site.port)
        {
            return None;
        }
        let mut out = parsed.path().to_string();
        if out.is_empty() {
            out.push('/');
        }
        if let Some(q) = parsed.query() {
            out.push('?');
            out.push_str(q);
        }
        if let Some(f) = parsed.fragment() {
            out.push('#');
            out.push_str(f);
        }
        if out.starts_with("//") || out.contains('\\') {
            return None;
        }
        Some(out)
    } else {
        None
    }
}

async fn forward_http(app: &App, lease: Arc<Lease>, req: Request) -> Response {
    let Ok((_, url)) = validate_target_path(req.uri(), &lease.site) else {
        return empty_response(StatusCode::BAD_GATEWAY);
    };
    let method = req.method().clone();
    let req_headers = req.headers().clone();

    let mut body = Vec::new();
    let mut stream = req.into_body().into_data_stream();
    while let Some(chunk_res) = stream.next().await {
        let Ok(chunk) = chunk_res else {
            return empty_response(StatusCode::BAD_GATEWAY);
        };
        if body.len() + chunk.len() > MAX_BODY_BYTES {
            return empty_response(StatusCode::PAYLOAD_TOO_LARGE);
        }
        body.extend_from_slice(&chunk);
    }

    let allowed = [
        "accept",
        "accept-language",
        "content-type",
        "range",
        "if-range",
        "if-modified-since",
        "if-none-match",
        "user-agent",
        "x-requested-with",
    ];
    let mut out_headers = HeaderMap::new();
    for (name, value) in req_headers.iter() {
        if allowed.contains(&name.as_str()) {
            out_headers.append(name.clone(), value.clone());
        }
    }
    out_headers.insert(
        header::ACCEPT_ENCODING,
        HeaderValue::from_static("identity"),
    );
    if req_headers.contains_key(header::ORIGIN)
        && let Ok(v) = HeaderValue::from_str(&lease.site.origin())
    {
        out_headers.insert(header::ORIGIN, v);
    }
    if req_headers.contains_key(header::REFERER)
        && let Ok(v) = HeaderValue::from_str(&format!("{}/", lease.site.origin()))
    {
        out_headers.insert(header::REFERER, v);
    }
    if let Some(cookie_hdr) = lease.upstream_cookie_header()
        && let Ok(v) = HeaderValue::from_str(&cookie_hdr)
    {
        out_headers.insert(header::COOKIE, v);
    }

    if !lease_valid(app, &lease).await {
        return expired_response();
    }

    let res = match lease
        .client
        .request(method, url)
        .headers(out_headers)
        .body(body)
        .send()
        .await
    {
        Ok(r) => r,
        Err(_) => return empty_response(StatusCode::BAD_GATEWAY),
    };

    if !lease_active(app, &lease) {
        return expired_response();
    }

    lease.store_upstream_cookies(res.headers());

    let parent = parent_host(app);
    let csp = if parent.is_empty() {
        "frame-ancestors 'none'".to_string()
    } else {
        format!("frame-ancestors https://{parent}")
    };

    let mut builder = with_private(Response::builder().status(res.status()));
    if let Ok(v) = HeaderValue::from_str(&csp) {
        builder = builder.header(header::CONTENT_SECURITY_POLICY, v);
    }
    let forward_resp_headers = [
        "content-type",
        "content-encoding",
        "content-language",
        "content-range",
        "accept-ranges",
        "content-disposition",
        "etag",
        "last-modified",
        "vary",
    ];
    for name in forward_resp_headers {
        if let Some(val) = res.headers().get(name) {
            builder = builder.header(name, val.clone());
        }
    }
    if let Some(loc_val) = res.headers().get(header::LOCATION) {
        let Ok(loc_str) = loc_val.to_str() else {
            return empty_response(StatusCode::FORBIDDEN);
        };
        let Some(rewritten) = rewrite_location(loc_str, &lease.site) else {
            return empty_response(StatusCode::FORBIDDEN);
        };
        if let Ok(v) = HeaderValue::from_str(&rewritten) {
            builder = builder.header(header::LOCATION, v);
        } else {
            return empty_response(StatusCode::FORBIDDEN);
        }
    }
    for policy in res
        .headers()
        .get_all(header::CONTENT_SECURITY_POLICY)
        .iter()
    {
        builder = builder.header(header::CONTENT_SECURITY_POLICY, policy.clone());
    }

    let app_clone = app.clone();
    let lease_clone = Arc::clone(&lease);
    let mut byte_stream = res.bytes_stream();
    let body_stream = async_stream::stream! {
        while let Some(chunk) = byte_stream.next().await {
            if !lease_active(&app_clone, &lease_clone) {
                break;
            }
            match chunk {
                Ok(b) => yield Ok::<_, std::io::Error>(b),
                Err(e) => {
                    yield Err(std::io::Error::other(e.to_string()));
                    break;
                }
            }
        }
    };

    builder
        .body(Body::from_stream(body_stream))
        .unwrap_or_else(|_| empty_response(StatusCode::BAD_GATEWAY))
}

async fn handle_http(app: &App, host: &str, req: Request) -> Response {
    let method = req.method().clone();
    let path = req.uri().path().to_string();
    let headers = req.headers();
    let origin = format!("https://{host}");

    if headers.contains_key("service-worker")
        || headers.get("sec-fetch-dest").and_then(|v| v.to_str().ok()) == Some("serviceworker")
    {
        return empty_response(StatusCode::FORBIDDEN);
    }

    if path == format!("{PREFIX}open") && method == http::Method::GET {
        let mut nonce_bytes = [0u8; 18];
        rand::rngs::OsRng.fill_bytes(&mut nonce_bytes);
        let nonce = hex::encode(nonce_bytes);
        let parent = parent_host(app);
        let parent_origin = if parent.is_empty() {
            String::new()
        } else {
            format!("https://{parent}")
        };
        let frame_ancestors = if parent_origin.is_empty() {
            "'none'".to_string()
        } else {
            parent_origin.clone()
        };
        let body = BOOT_TEMPLATE
            .replace("NONCE", &nonce)
            .replace("PARENT", &parent_origin);
        let csp = format!(
            "default-src 'none'; connect-src 'self'; script-src 'nonce-{nonce}'; frame-ancestors {frame_ancestors}; base-uri 'none'; form-action 'none'"
        );
        return with_private(
            Response::builder()
                .status(StatusCode::OK)
                .header(header::CONTENT_TYPE, "text/html; charset=utf-8")
                .header(header::CONTENT_SECURITY_POLICY, csp),
        )
        .body(Body::from(body))
        .unwrap();
    }

    let allowed_method = matches!(
        method.as_str(),
        "GET" | "HEAD" | "POST" | "PUT" | "PATCH" | "DELETE" | "OPTIONS"
    );
    let sec_fetch_site = headers
        .get("sec-fetch-site")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("same-origin");
    let bad_site = !matches!(sec_fetch_site, "same-origin" | "none");
    let needs_origin =
        !matches!(method.as_str(), "GET" | "HEAD") || headers.contains_key(header::ORIGIN);
    let bad_origin = needs_origin && header_values(headers, "origin") != [origin.as_str()];
    if !allowed_method || bad_site || bad_origin {
        return empty_response(StatusCode::FORBIDDEN);
    }

    if path == format!("{PREFIX}redeem") && method == http::Method::POST {
        let Some(lease) = state().leases.lock().unwrap().get(host).cloned() else {
            return expired_response();
        };
        let replacing = cookie_value(headers, COOKIE).as_deref() != Some(lease.cookie.as_str());
        let mut ticket = Vec::new();
        let mut stream = req.into_body().into_data_stream();
        while let Some(chunk_res) = stream.next().await {
            let Ok(chunk) = chunk_res else {
                return empty_response(StatusCode::FORBIDDEN);
            };
            if ticket.len() + chunk.len() > MAX_TICKET_BODY {
                return empty_response(StatusCode::FORBIDDEN);
            }
            ticket.extend_from_slice(&chunk);
        }
        let ticket_str = String::from_utf8_lossy(&ticket);
        let Some(target_path) = lease.redeem_ticket(&ticket_str) else {
            return expired_response();
        };
        if !lease_valid(app, &lease).await {
            return expired_response();
        }
        lease.extend();
        let cookie_hdr = format!(
            "{COOKIE}={}; Max-Age={}; Path=/; Secure; HttpOnly; SameSite=Strict",
            lease.cookie,
            TTL.as_secs()
        );
        let payload = serde_json::to_vec(&json!({"path": target_path})).unwrap();
        let mut builder = with_private(
            Response::builder()
                .status(StatusCode::OK)
                .header(header::CONTENT_TYPE, "application/json")
                .header(header::SET_COOKIE, cookie_hdr),
        );
        if replacing {
            builder = builder.header("clear-site-data", r#""cache", "storage""#);
        }
        return builder.body(Body::from(payload)).unwrap();
    }

    let Some(lease) = authorize_headers(app, headers, host).await else {
        return expired_response();
    };
    if path == format!("{PREFIX}check") {
        return empty_response(StatusCode::NO_CONTENT);
    }
    if path.starts_with(PREFIX) {
        return empty_response(StatusCode::FORBIDDEN);
    }
    forward_http(app, lease, req).await
}

pub(super) async fn handle_request(app: &App, host: &str, req: Request) -> Result<Response> {
    if !app.preview_hosts.iter().any(|h| h == host) {
        return Ok(empty_response(StatusCode::MISDIRECTED_REQUEST));
    }
    let headers = req.headers();
    let cf_ip_ok = headers
        .get("cf-connecting-ip")
        .and_then(|v| v.to_str().ok())
        .is_some_and(|s| s.parse::<IpAddr>().is_ok())
        && headers.get_all("cf-connecting-ip").iter().count() == 1;
    let host_ok = header_values(headers, "host") == [host];
    let proto_ok = header_values(headers, "x-forwarded-proto") == ["https"];
    if !cf_ip_ok || !host_ok || !proto_ok {
        return Ok(empty_response(StatusCode::FORBIDDEN));
    }

    let cur = state().in_flight.fetch_add(1, Ordering::AcqRel);
    if cur >= MAX_IN_FLIGHT {
        state().in_flight.fetch_sub(1, Ordering::AcqRel);
        return Ok(empty_response(StatusCode::SERVICE_UNAVAILABLE));
    }
    let _guard = InFlightGuard;

    if is_ws_upgrade(headers) {
        Ok(handle_websocket(app, host, req).await)
    } else {
        Ok(handle_http(app, host, req).await)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rewrites_locations_and_blocks_foreign_origins() {
        let site = Site {
            pid: 1,
            host: "127.0.0.1".into(),
            port: 5173,
            name: "node".into(),
            cwd: PathBuf::from("/tmp/project"),
        };
        assert_eq!(
            rewrite_location("http://localhost:5173/item?a=1#b", &site).as_deref(),
            Some("/item?a=1#b")
        );
        assert_eq!(
            rewrite_location("/relative", &site).as_deref(),
            Some("/relative")
        );
        assert!(rewrite_location("http://127.0.0.1:7000/admin", &site).is_none());
        assert!(rewrite_location("//evil.example/x", &site).is_none());
        assert!(rewrite_location("javascript:alert(1)", &site).is_none());
        assert!(rewrite_location(r"/a\b", &site).is_none());
    }

    #[test]
    fn ticket_is_single_use_and_bounded() {
        let site = Site {
            pid: 1,
            host: "127.0.0.1".into(),
            port: 5173,
            name: "node".into(),
            cwd: PathBuf::from("/tmp/project"),
        };
        let lease = Lease::new(
            "preview-1.test".into(),
            "dev".into(),
            "t1".into(),
            PathBuf::from("/tmp/project"),
            site,
        );
        let url = lease.issue_ticket("/demo?q=1#hero");
        let token = url.split('#').nth(1).unwrap();
        assert_eq!(
            lease.redeem_ticket(token).as_deref(),
            Some("/demo?q=1#hero")
        );
        assert!(lease.redeem_ticket(token).is_none());
    }

    #[test]
    fn ct_eq_checks_exact_non_empty_bytes() {
        assert!(ct_eq(b"abc", b"abc"));
        assert!(!ct_eq(b"abc", b"abd"));
        assert!(!ct_eq(b"abc", b"ab"));
        assert!(!ct_eq(b"", b""));
    }
}
