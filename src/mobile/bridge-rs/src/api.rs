use super::*;
use axum::{
    Router,
    body::to_bytes,
    extract::{Request, State},
    response::{
        Sse,
        sse::{Event, KeepAlive},
    },
};
use http::{HeaderMap, HeaderValue, StatusCode, header::*};
use percent_encoding::percent_decode_str;
use std::convert::Infallible;

#[derive(Clone)]
pub enum Listener {
    Origin,
    Preview,
    Lan(String),
}
pub fn router(app: App, kind: Listener) -> Router {
    Router::new().fallback(handle).with_state((app, kind))
}
fn one<'a>(headers: &'a HeaderMap, key: &str) -> Option<&'a str> {
    let mut values = headers.get_all(key).iter();
    let val = values.next()?.to_str().ok()?;
    if values.next().is_some() {
        return None;
    }
    Some(val)
}
// Flush every SSE frame. Proxy traffic, images and authentication responses bypass this layer.
fn accepts_gzip(headers: &HeaderMap) -> bool {
    headers
        .get_all(ACCEPT_ENCODING)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .any(|s| {
            s.split(',').any(|entry| {
                let mut params = entry.split(';').map(str::trim);
                params
                    .next()
                    .is_some_and(|a| a.eq_ignore_ascii_case("gzip"))
                    && params.all(|p| {
                        p.strip_prefix("q=")
                            .is_none_or(|q| q.parse::<f32>().is_ok_and(|n| n > 0.0 && n <= 1.0))
                    })
            })
        })
}
fn gzip(response: Response) -> Response {
    use futures_util::StreamExt;
    use std::io::Write;
    let (mut parts, body) = response.into_parts();
    parts
        .headers
        .insert(CONTENT_ENCODING, HeaderValue::from_static("gzip"));
    parts.headers.remove(CONTENT_LENGTH);
    let stream = async_stream::try_stream! {
        let mut encoder=flate2::write::GzEncoder::new(Vec::new(),flate2::Compression::fast());
        let mut source=body.into_data_stream();
        while let Some(chunk)=source.next().await{
            let chunk=chunk.map_err(std::io::Error::other)?;
            encoder.write_all(&chunk)?;
            encoder.flush()?;
            yield std::mem::take(encoder.get_mut());
        }
        yield encoder.finish()?;
    };
    fn typed(
        source: impl futures_util::Stream<Item = std::io::Result<Vec<u8>>> + Send + 'static,
    ) -> axum::body::Body {
        axum::body::Body::from_stream(source)
    }
    Response::from_parts(parts, typed(stream))
}

async fn handle(State((app, listener)): State<(App, Listener)>, req: Request) -> Response {
    let host = one(req.headers(), "host").unwrap_or_default().to_owned();
    if !matches!(listener, Listener::Lan(_)) && app.preview_hosts.contains(&host) {
        return web::proxy(&app, &host, req)
            .await
            .unwrap_or_else(Error::into_response);
    }
    let peer = match listener {
        Listener::Preview => return StatusCode::MISDIRECTED_REQUEST.into_response(),
        Listener::Origin => {
            let h = req.headers();
            if app.remote.as_deref() != Some(&host) {
                return StatusCode::MISDIRECTED_REQUEST.into_response();
            }
            if one(h, "x-forwarded-proto") != Some("https") {
                if req.method() == "GET" && req.uri().path() == "/" {
                    return axum::response::Redirect::permanent(&format!("https://{host}/"))
                        .into_response();
                }
                return StatusCode::FORBIDDEN.into_response();
            }
            let Some(ip) =
                one(h, "cf-connecting-ip").and_then(|x| x.parse::<std::net::IpAddr>().ok())
            else {
                return StatusCode::FORBIDDEN.into_response();
            };
            if h.contains_key(AUTHORIZATION)
                || (!matches!(req.method().as_str(), "GET" | "HEAD")
                    && one(h, "origin") != Some(format!("https://{host}").as_str()))
                || (req.uri().path().starts_with("/api/")
                    && h.contains_key("sec-fetch-site")
                    && one(h, "sec-fetch-site") != Some("same-origin"))
            {
                return StatusCode::FORBIDDEN.into_response();
            }
            ip.to_string()
        }
        Listener::Lan(ip) => ip,
    };
    let compressible = req.method() == "GET"
        && (req.uri().path().starts_with("/api/threads")
            || req.uri().path().ends_with(".js")
            || req.uri().path().ends_with(".css"));
    let compress = compressible && accepts_gzip(req.headers());
    let mut r = dispatch(&app, &peer, req)
        .await
        .unwrap_or_else(Error::into_response);
    if compressible {
        r.headers_mut()
            .append(VARY, HeaderValue::from_static("Accept-Encoding"));
    }
    if compress
        && r.status().is_success()
        && !r.headers().contains_key(CONTENT_ENCODING)
        && one(r.headers(), "content-type").is_some_and(|v| {
            v.starts_with("text/")
                || v.starts_with("application/json")
                || v.starts_with("application/javascript")
        })
    {
        r = gzip(r)
    }
    let headers = r.headers_mut();
    headers.insert(X_CONTENT_TYPE_OPTIONS, HeaderValue::from_static("nosniff"));
    headers.insert(X_FRAME_OPTIONS, HeaderValue::from_static("DENY"));
    headers.insert(REFERRER_POLICY, HeaderValue::from_static("no-referrer"));
    headers.insert(
        CACHE_CONTROL,
        HeaderValue::from_static("private, no-store, no-transform"),
    );
    if app.remote.is_some() {
        headers.insert(
            STRICT_TRANSPORT_SECURITY,
            HeaderValue::from_static("max-age=31536000"),
        );
        headers.insert(
            "x-robots-tag",
            HeaderValue::from_static("noindex, nofollow"),
        );
    }
    let frames = app
        .preview_hosts
        .iter()
        .map(|h| format!("https://{h}"))
        .collect::<Vec<_>>()
        .join(" ");
    let policy = format!(
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob: https:; connect-src 'self'; frame-ancestors 'none'; frame-src 'self' {frames}; base-uri 'none'; form-action 'self'"
    );
    headers
        .entry(CONTENT_SECURITY_POLICY)
        .or_insert(HeaderValue::from_str(&policy).unwrap());
    r
}
async fn json_body(req: Request) -> Result<Value> {
    let raw = tokio::time::timeout(
        Duration::from_secs(30),
        to_bytes(req.into_body(), 256 * 1024),
    )
    .await
    .map_err(|_| Error::invalid("读取超时"))?
    .map_err(|_| Error::new(413, "body_too_large", "请求内容过长，请分段发送。"))?;
    serde_json::from_slice::<Value>(&raw)
        .ok()
        .filter(Value::is_object)
        .ok_or_else(|| Error::invalid("请求体必须是 JSON 对象。"))
}
fn login(v: &Value) -> Response {
    Json(json!({"ok":true,"device":auth::public(v),"csrfToken":v["csrf_token"]})).into_response()
}
fn cookie(r: &mut Response, name: &str, token: &str, age: u64) {
    let value = format!("{name}={token}; Path=/; Max-Age={age}; HttpOnly; Secure; SameSite=Strict");
    r.headers_mut().insert(SET_COOKIE, value.parse().unwrap());
}
async fn dispatch(app: &App, peer: &str, req: Request) -> Result<Response> {
    let path = req.uri().path().to_owned();
    let get = req.method() == "GET";
    let post = req.method() == "POST";
    let delete = req.method() == "DELETE";
    let missing = || Error::new(404, "not_found", "Not found");
    if get && !path.starts_with("/api/") {
        static WEB: include_dir::Dir =
            include_dir::include_dir!("$CARGO_MANIFEST_DIR/../righty_mobile/web");
        let name = if path == "/" {
            "index.html"
        } else {
            &path[1..]
        };
        let f = WEB.get_file(name).ok_or_else(missing)?;
        let mime = mime_guess::from_path(name)
            .first_or_octet_stream()
            .to_string();
        return Ok(([(CONTENT_TYPE, mime)], f.contents()).into_response());
    }
    if get && path == "/api/health" {
        let r = if app.remote.is_some() {
            json!({"ok":true})
        } else {
            let rules = app.rules();
            json!({"ok":true,"codexConnected":app.rpc.connected(),"connectionEpoch":app.rpc.epoch(),"hasAllowlist":!rules.tids.is_empty()||!rules.dirs.is_empty()})
        };
        return Ok(Json(r).into_response());
    }
    let name = if app.remote.is_some() {
        "__Host-righty"
    } else {
        "righty_mobile_session"
    };
    if post && path == "/api/pair/exchange" {
        let b = json_body(req).await?;
        let (d, token) = app.auth.exchange(peer, &b)?;
        let mut r = login(&d);
        cookie(&mut r, name, &token, 2592000);
        return Ok(r);
    }
    let h = req.headers();
    let bearer = one(h, "authorization").and_then(|v| v.strip_prefix("Bearer "));
    let token = bearer
        .or_else(|| {
            one(h, "cookie")?
                .split(';')
                .filter_map(|s| s.trim().split_once('='))
                .find(|(k, _)| *k == name)
                .map(|(_, v)| v)
        })
        .unwrap_or_default();
    let device = app.auth.authenticate(token)?;
    let dev = strval(&device["id"]);
    if !get
        && bearer.is_none()
        && !auth::same(
            one(h, "x-csrf-token").unwrap_or_default(),
            strval(&device["csrf_token"]),
        )
    {
        return Err(Error::new(
            403,
            "csrf_invalid",
            "安全校验失败，请刷新页面后重试。",
        ));
    }
    let query: HashMap<String, String> =
        url::form_urlencoded::parse(req.uri().query().unwrap_or_default().as_bytes())
            .into_owned()
            .collect();
    let q = |key: &str| query.get(key).map(String::as_str);
    let json = |v: Value| Ok(Json(v).into_response());
    match path.as_str() {
        "/api/auth/me" if get => return Ok(login(&device)),
        "/api/auth/logout" if post => {
            app.auth.revoke(dev)?;
            let mut r = Json(json!({"ok":true})).into_response();
            cookie(&mut r, name, "", 0);
            return Ok(r);
        }
        "/api/threads" if get => return json(app.list(false, q("cursor")).await?),
        "/api/activity" if get => return json(app.list(true, None).await?),
        "/api/threads" if post => return json(app.create(dev, &json_body(req).await?).await?),
        "/api/creations" if get => {
            return json(app.receipt(dev, q("messageId").unwrap_or_default()).await?);
        }
        "/api/attachments" if post => return json(media::upload(app, dev, req).await?),
        "/api/models" if get => return json(json!({"models":app.models(&Value::Null).await?})),
        "/api/bots" if get => {
            let tid = q("threadId");
            if let Some(t) = tid {
                app.meta(t).await?;
            }
            return json(json!({"bots":app.bots(tid).await}));
        }
        _ => {}
    }
    let segments = path
        .strip_prefix("/api/threads/")
        .ok_or_else(missing)?
        .split('/')
        .map(|s| percent_decode_str(s).decode_utf8_lossy().into_owned())
        .collect::<Vec<_>>();
    if segments
        .iter()
        .any(|s| s.is_empty() || s.contains('/') || s.len() > 512)
    {
        return Err(missing());
    }
    let tid = &segments[0];
    let rest = segments[1..].iter().map(String::as_str).collect::<Vec<_>>();
    if get && rest.is_empty() {
        return json(app.snapshot(tid, q("before")).await?);
    }
    if get && rest == ["events"] {
        return events(app.clone(), tid.clone(), dev.into()).await;
    }
    if get && matches!(rest.as_slice(), ["image" | "file"]) {
        return media::preview(app, dev, tid, rest[0], &query).await;
    }
    if get && rest == ["models"] {
        return json(json!({"models":app.models(&app.meta(tid).await?).await?}));
    }
    if delete && let ["queue", sid] = rest.as_slice() {
        return json(app.write(dev, tid, "withdraw", sid, json!({})).await?);
    }
    if !post {
        return Err(missing());
    }
    let b = json_body(req).await?;
    let value = match rest.as_slice() {
        ["web-preview"] => {
            app.meta(tid).await?;
            web::preview(app, dev, tid, b).await?
        }
        ["approvals", key, "respond"] => {
            app.meta(tid).await?;
            app.respond(tid, key, &b).await?
        }
        ["queue", sid, op @ ("edit" | "steer")] => app.write(dev, tid, op, sid, b).await?,
        [op @ ("answers" | "model" | "steer" | "queue" | "turns" | "continue" | "interrupt")] => {
            app.write(dev, tid, op, "", b).await?
        }
        _ => return Err(missing()),
    };
    json(value)
}

fn event(name: &str, data: &Value) -> std::result::Result<Event, Infallible> {
    Ok(Event::default().event(name).data(data.to_string()))
}
async fn events(app: App, tid: String, dev: String) -> Result<Response> {
    let mut rx = app.rpc.events.subscribe();
    let mut stop = app.generation.subscribe();
    let initial = app.snapshot(&tid, None).await?;
    let cwd = strval(&initial["thread"]["cwd"]).to_owned();
    let stream = async_stream::stream! {
        let mut snap=initial;
        let mut auth_tick=tokio::time::interval(Duration::from_secs(1));
        let mut activity=None;
        let mut recheck=false;
        'refresh: loop{
            if recheck{
                rx=app.rpc.events.subscribe();
                match app.snapshot(&tid,None).await{Ok(s)=>snap=s,Err(_)=>break}
            }
            recheck=true;
            if !app.allowed(&tid,&cwd)||!app.device_active(&dev){yield event("auth_revoked",&json!({}));break}
            let history=snap["mode"]=="history";
            let mut pending=std::collections::VecDeque::new();
            while !rx.is_empty(){
                match rx.try_recv(){
                    Ok(e) if e.tid==tid||e.tid.is_empty()=>pending.push_back(e),
                    Ok(_)=>{},
                    Err(tokio::sync::broadcast::error::TryRecvError::Lagged(_))=>continue 'refresh,
                    Err(_)=>break
                }
            }
            reconcile(&mut pending,&snap);
            yield event("snapshot",&snap);
            snap=Value::Null;
            loop{
                let e=if let Some(e)=pending.pop_front(){e}else{
                    tokio::select!{
                        _=stop.changed()=>break 'refresh,
                        _=auth_tick.tick()=>{
                            if !app.device_active(&dev)||!app.allowed(&tid,&cwd){yield event("auth_revoked",&json!({}));break 'refresh}
                            if history {
                                let meta=app.state.lock().unwrap().meta.get(&tid).cloned().unwrap_or_default();
                                let a=app.desktop(&meta);
                                if a!=activity{activity=a;yield event("desktop_activity",&json!({"activity":activity,"serverTime":now()}));}
                            }
                            continue
                        }
                        msg=rx.recv()=>match msg{
                            Ok(ev)=>ev,
                            Err(tokio::sync::broadcast::error::RecvError::Lagged(_))=>continue 'refresh,
                            Err(_)=>break 'refresh,
                        }
                    }
                };
                if e.tid!=tid && !e.tid.is_empty(){continue}
                if !app.device_active(&dev)||!app.allowed(&tid,&cwd){yield event("auth_revoked",&json!({}));break 'refresh}
                if e.name=="bridge_status"&&e.data["codexConnected"]==true{continue 'refresh}
                if e.name=="queue_dirty"{
                    if let Ok(q)=app.queue(&tid).await{yield event("queue_updated",&json!({"threadId":tid,"queue":q}))}
                }else{
                    yield event(e.name,&e.data);
                }
            }
        }
    };
    Ok(Sse::new(stream)
        .keep_alive(KeepAlive::default())
        .into_response())
}
fn reconcile(events: &mut std::collections::VecDeque<rpc::Event>, snap: &Value) {
    let mut prefix = HashMap::new();
    let mut covered = HashMap::new();
    for (n, e) in events.iter().enumerate() {
        if e.name != "agent_delta" {
            continue;
        }
        let key = (
            strval(&e.data["turnId"]).to_owned(),
            strval(&e.data["itemId"]).to_owned(),
        );
        let s = prefix.entry(key.clone()).or_insert_with(String::new);
        s.push_str(strval(&e.data["delta"]));
        if items(&snap["turns"]).iter().any(|t| {
            t["id"] == key.0
                && items(&t["items"])
                    .iter()
                    .any(|i| i["id"] == key.1 && strval(&i["text"]).ends_with(&*s))
        }) {
            covered.insert(key, n);
        }
    }
    let mut index = 0;
    events.retain(|e| {
        let n = index;
        index += 1;
        e.name != "agent_delta"
            || covered
                .get(&(
                    strval(&e.data["turnId"]).to_owned(),
                    strval(&e.data["itemId"]).to_owned(),
                ))
                .is_none_or(|last| n > *last)
    });
}
