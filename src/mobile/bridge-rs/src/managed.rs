// Swift controls this helper through pipes. The preview port must never serve the main API.
use super::*;
use crate::api::Listener;
use anyhow::{Context, ensure};
use hyper_util::{rt::TokioIo, service::TowerToHyperService};
use std::{
    fs,
    net::Ipv4Addr,
    os::unix::fs::{FileTypeExt, MetadataExt, OpenOptionsExt},
    process::Stdio,
};
use tokio::{
    io::{AsyncBufReadExt, BufReader},
    net::{TcpListener, UnixListener},
    task::JoinSet,
};
use tokio_rustls::{TlsAcceptor, rustls::ServerConfig};

#[derive(Clone, Copy, PartialEq, Eq)]
struct Lan {
    ip: Ipv4Addr,
    mask: u32,
}
impl Lan {
    fn contains(self, peer: std::net::IpAddr) -> bool {
        matches!(peer,std::net::IpAddr::V4(ip) if (u32::from(ip)^u32::from(self.ip))&self.mask==0)
    }
}
fn network(value: &str) -> Option<Lan> {
    if value == "localhost" {
        return Some(Lan {
            ip: Ipv4Addr::LOCALHOST,
            mask: u32::MAX,
        });
    }
    let (host, mask) = value.split_once('/')?;
    let ip = host.parse::<Ipv4Addr>().ok()?;
    let bits = mask.parse::<u32>().ok().or_else(|| {
        let mask = u32::from(mask.parse::<Ipv4Addr>().ok()?);
        (mask.leading_ones() + mask.trailing_zeros() == 32).then_some(mask.leading_ones())
    })?;
    (ip.is_private()
        && bits <= 32
        && bits
            >= match ip.octets()[0] {
                10 => 8,
                172 => 12,
                _ => 16,
            })
    .then(|| Lan {
        ip,
        mask: u32::MAX << (32 - bits),
    })
}

fn tls(root: &Path, addr: Ipv4Addr) -> anyhow::Result<(TlsAcceptor, String)> {
    let dir = root.join("tls");
    fs::create_dir_all(&dir)?;
    let cert = dir.join("cert.pem");
    let key = dir.join("key.pem");
    let address = root.join("address");
    let renew = fs::read_to_string(&address).unwrap_or_default() != addr.to_string()
        || !key.is_file()
        || !cert
            .metadata()
            .ok()
            .and_then(|m| m.modified().ok()?.elapsed().ok())
            .is_some_and(|d| d.as_secs() < 350 * 86400);
    if renew {
        let tmp = tempfile::tempdir_in(&dir)?;
        fs::write(
            tmp.path().join("tls.cnf"),
            format!(
                "[req]\ndistinguished_name=dn\nx509_extensions=san\nprompt=no\n[dn]\nCN=Righty Mobile\n[san]\nsubjectAltName=IP:{addr},DNS:localhost\nbasicConstraints=critical,CA:FALSE\nextendedKeyUsage=serverAuth\n"
            ),
        )?;
        let status = std::process::Command::new("/usr/bin/openssl")
            .current_dir(tmp.path())
            .args([
                "req", "-newkey", "rsa:2048", "-x509", "-days", "365", "-nodes", "-sha256",
                "-config", "tls.cnf", "-keyout", "key.pem", "-out", "cert.pem",
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()?;
        ensure!(status.success(), "TLS certificate generation failed");
        fs::rename(tmp.path().join("key.pem"), &key)?;
        fs::rename(tmp.path().join("cert.pem"), &cert)?;
        fs::write(address, addr.to_string())?;
    }
    let chain = rustls_pemfile::certs(&mut std::io::BufReader::new(fs::File::open(cert)?))
        .collect::<std::io::Result<Vec<_>>>()?;
    let fp = Sha256::digest(chain.first().context("empty certificate")?)
        .iter()
        .map(|n| format!("{n:02X}"))
        .collect::<Vec<_>>()
        .join(":");
    let privkey = rustls_pemfile::private_key(&mut std::io::BufReader::new(fs::File::open(key)?))?
        .context("missing key")?;
    // Use the same ring provider as the HTTP client on macOS.
    #[allow(deprecated)]
    let cfg = ServerConfig::builder_with_provider(
        tokio_rustls::rustls::crypto::ring::default_provider().into(),
    )
    .with_safe_default_protocol_versions()?
    .with_no_client_auth()
    .with_single_cert(chain, privkey)?;
    Ok((TlsAcceptor::from(Arc::new(cfg)), fp))
}

struct Origin {
    path: PathBuf,
    ino: u64,
    _guard: fs::File,
}
impl Origin {
    fn bind(root: &Path) -> anyhow::Result<(Self, UnixListener)> {
        let info = root.symlink_metadata()?;
        ensure!(
            info.is_dir() && info.uid() == unsafe { libc::getuid() } && info.mode() & 0o077 == 0,
            "private directory required"
        );
        let guard = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .custom_flags(libc::O_NOFOLLOW)
            .open(root.join("remote.lock"))?;
        guard.try_lock()?;
        let path = root.join("remote.sock");
        if let Ok(meta) = path.symlink_metadata() {
            ensure!(
                meta.file_type().is_socket()
                    && std::os::unix::net::UnixStream::connect(&path)
                        .is_err_and(|e| e.kind() == std::io::ErrorKind::ConnectionRefused),
                "socket busy"
            );
            fs::remove_file(&path)?;
        }
        let sock = UnixListener::bind(&path)?;
        Ok((
            Self {
                ino: path.symlink_metadata()?.ino(),
                path,
                _guard: guard,
            },
            sock,
        ))
    }
}
impl Drop for Origin {
    fn drop(&mut self) {
        if self
            .path
            .symlink_metadata()
            .is_ok_and(|m| m.ino() == self.ino)
        {
            let _ = fs::remove_file(&self.path);
        }
    }
}
struct Serving {
    tasks: JoinSet<()>,
    _origin: Option<Origin>,
    url: String,
    fp: String,
    addr: Option<Lan>,
    start: f64,
}
impl Serving {
    async fn start(app: &App, addr: Option<Lan>) -> anyhow::Result<Self> {
        let mut tasks = JoinSet::new();
        let mut origin = None;
        let mut fp = String::new();
        let url;
        if let Some(host) = &app.remote {
            url = format!("https://{host}/");
            let (guard, sock) = Origin::bind(&app.root)?;
            origin = Some(guard);
            let router = api::router(app.clone(), Listener::Origin);
            let mut stop = app.generation.subscribe();
            tasks.spawn(async move {
                let _ = axum::serve(sock, router)
                    .with_graceful_shutdown(async move {
                        let _ = stop.changed().await;
                    })
                    .await;
            });
            if let Some(port) = app.preview_port
                && !app.preview_hosts.is_empty()
            {
                let tcp = TcpListener::bind((Ipv4Addr::LOCALHOST, port)).await?;
                let preview = api::router(app.clone(), Listener::Preview);
                let mut stop = app.generation.subscribe();
                tasks.spawn(async move {
                    let _ = axum::serve(tcp, preview)
                        .with_graceful_shutdown(async move {
                            let _ = stop.changed().await;
                        })
                        .await;
                });
            }
        } else {
            let lan = addr.context("no LAN")?;
            let ip = lan.ip;
            let (acceptor, cert) = tls(&app.root, ip)?;
            fp = cert;
            let tcp = TcpListener::bind(
                (8765..8775)
                    .map(|p| std::net::SocketAddr::from((ip, p)))
                    .collect::<Vec<_>>()
                    .as_slice(),
            )
            .await?;
            url = format!("https://{}/", tcp.local_addr()?);
            let app = app.clone();
            tasks.spawn(async move{
                let mut conns=JoinSet::new();
                loop {
                    tokio::select!{
                        Some(_)=conns.join_next(),if !conns.is_empty()=>{},
                        result=tcp.accept(),if conns.len()<128=>{
                            let Ok((io,peer))=result else{break};
                            if !lan.contains(peer.ip()){continue}
                            let tls=acceptor.clone();
                            let router=api::router(app.clone(),Listener::Lan(peer.ip().to_string()));
                            conns.spawn(async move{
                                if let Ok(Ok(stream))=tokio::time::timeout(Duration::from_secs(8),tls.accept(io)).await{
                                    let _=hyper::server::conn::http1::Builder::new().serve_connection(TokioIo::new(stream),TowerToHyperService::new(router)).await;
                                }
                            });
                        }
                    }
                }
            });
        }
        tasks.spawn(app.clone().drive());
        Ok(Self {
            tasks,
            _origin: origin,
            url,
            fp,
            addr,
            start: now(),
        })
    }
}

fn make_app() -> anyhow::Result<App> {
    let user = PathBuf::from(std::env::var_os("HOME").context("HOME required")?);
    let home = std::env::var_os("CODEX_HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| user.join(".codex"));
    let root = user.join(".local/state/righty-mobile/managed");
    fs::create_dir_all(&root)?;
    let config = user.join(".config/righty/mobile.json");
    let opts: Value = match fs::read(&config) {
        Ok(bytes) => serde_json::from_slice(&bytes)?,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => json!({}),
        Err(e) => return Err(e.into()),
    };
    let dns = regex::Regex::new(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")?;
    let remote = opts["hostname"].as_str().map(str::to_ascii_lowercase);
    let mut preview_hosts = vec![];
    if let Some(h) = &remote {
        ensure!(dns.is_match(h) && h.len() <= 253);
        ensure!(
            opts.get("previewHosts").is_none_or(Value::is_array)
                && items(&opts["previewHosts"]).len() <= 8
        );
        for p in items(&opts["previewHosts"]) {
            let s = strval(p);
            ensure!(
                s.len() <= 253
                    && dns.is_match(s)
                    && s != h
                    && s.split_once('.').unwrap().1 == h.split_once('.').unwrap().1
            );
            if !preview_hosts.iter().any(|v| v == s) {
                preview_hosts.push(s.to_owned());
            }
        }
    } else {
        ensure!(
            opts.as_object()
                .is_some_and(|v| v.keys().all(|k| k == "filePreviewScope"))
        );
    }
    let preview_port = opts["previewPort"]
        .as_u64()
        .filter(|n| (1024..=65535).contains(n))
        .map(|n| n as u16);
    let path = root.join(
        remote
            .as_ref()
            .map(|h| format!("remote-{}.json", hash(h)))
            .unwrap_or_else(|| "auth.json".into()),
    );
    let public = remote.is_some();
    Ok(App {
        root,
        home,
        remote,
        preview_hosts,
        preview_port,
        all_dirs: opts["filePreviewScope"] == "allDirectories",
        auth: Arc::new(auth::Store::new(path, public)),
        state: Default::default(),
        rpc: rpc::Rpc::new(),
        writes: Default::default(),
        generation: tokio::sync::watch::channel(0).0,
    })
}
pub async fn run() -> anyhow::Result<()> {
    let mut app = make_app()?;
    let _guard = fs::OpenOptions::new()
        .create(true)
        .append(true)
        .custom_flags(libc::O_NOFOLLOW)
        .open(app.root.join("bridge-rust.lock"))?;
    _guard.try_lock()?;
    let paused_file = app.root.join("paused");
    let mut lines = BufReader::new(tokio::io::stdin()).lines();
    let mut addr = None;
    let mut pairing = false;
    let mut code: Option<(String, String, f64)> = None;
    let mut result = "";
    let mut previous = Value::Null;
    let mut service: Option<Serving> = None;
    let mut retry = 0.;
    app.auth.clear()?;
    loop {
        tokio::select! {
            _=tokio::time::sleep(Duration::from_secs(1))=>{},
            line=lines.next_line()=>{
                let Some(line)=line? else{break};
                let (cmd,arg)=line.split_once(' ').unwrap_or((&line,""));
                match cmd{
                    "network"=>addr=network(arg),
                    "revoke"=>app.auth.revoke(arg)?,
                    "allow-document"|"deny-document"=>app.auth.decide(arg,cmd=="allow-document"),
                    "pair"|"close"|"pause"|"resume"=>{
                        app.auth.clear()?;code=None;pairing=cmd=="pair";result="";
                        if cmd=="pause"{fs::write(&paused_file,"")?;}
                        if cmd=="resume"&&paused_file.exists(){fs::remove_file(&paused_file)?;}
                    }
                    _=>{}
                }
            }
        }
        if let Some((id, _, expires)) = &code {
            let used = items(&app.auth.read()?["codes"])
                .iter()
                .any(|c| c["id"] == *id && !c["used_at"].is_null());
            if used || now() >= *expires {
                result = if used { "paired" } else { "expired" };
                pairing = false;
                code = None;
            }
        }
        let paused = paused_file.exists();
        let devices = app.auth.devices()?;
        let remote = app.remote.is_some();
        let wanted = !paused && (remote || addr.is_some() && (pairing || !devices.is_empty()));
        if service.as_mut().is_some_and(|s| {
            !wanted
                || (!remote && (s.addr != addr || now() - s.start > 86400.))
                || s.tasks.try_join_next().is_some()
        }) {
            app.generation.send_modify(|v| *v += 1);
            if let Some(mut s) = service.take() {
                s.tasks.shutdown().await;
            }
            web::shutdown().await;
            app.auth.reset_docs();
            app.rpc = rpc::Rpc::new();
            app.state = Default::default();
        }
        if wanted && service.is_none() {
            match Serving::start(&app, addr).await {
                Ok(s) => service = Some(s),
                Err(e) => eprintln!("Bridge listener unavailable: {e}"),
            }
        }
        let ready = service.is_some();
        let connected = ready && app.rpc.connected();
        if ready && pairing && code.is_none() {
            code = Some(app.auth.pair()?);
        }
        if ready && (pairing || !devices.is_empty()) && !connected && now() >= retry {
            retry = now() + 60.;
            if !app
                .home
                .join("app-server-control/app-server-control.sock")
                .exists()
                && std::env::var_os("RIGHTY_NO_AUTOSTART").is_none()
            {
                tokio::spawn(async {
                    let _ = tokio::time::timeout(
                        Duration::from_secs(12),
                        tokio::process::Command::new("codex")
                            .args(["app-server", "daemon", "start"])
                            .stdin(Stdio::null())
                            .stdout(Stdio::null())
                            .stderr(Stdio::null())
                            .kill_on_drop(true)
                            .status(),
                    )
                    .await;
                });
            }
        }
        let state = json!({"paused":paused,"network":remote||addr.is_some(),"remote":remote,"ready":ready,"connected":connected,
            "url":service.as_ref().map(|s|s.url.as_str()).unwrap_or(""),"fingerprint":service.as_ref().map(|s|s.fp.as_str()).unwrap_or(""),
            "result":result,"code":code.as_ref().map(|c|c.1.as_str()).unwrap_or(""),"allDirectories":app.all_dirs,"devices":devices,
            "documents":app.auth.documents(&devices),"custom":app.root.parent().unwrap().join("allowlist.json").exists(),"failed":wanted&&!ready});
        if state != previous {
            println!("{state}");
            previous = state;
        }
    }
    app.generation.send_modify(|v| *v += 1);
    if let Some(mut s) = service.take() {
        s.tasks.shutdown().await;
    }
    app.auth.clear()?;
    // Tokio's stdin uses a blocking read, which is at EOF on clean shutdown.
    web::shutdown().await;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn lan_clients_must_be_on_the_same_network() {
        let lan = network("192.168.42.1/255.255.255.0").unwrap();
        assert!(lan.contains("192.168.42.5".parse().unwrap()));
        assert!(!lan.contains("192.168.43.5".parse().unwrap()));
        assert!(network("192.168.0.1/15").is_none());
        assert!(network("10.0.0.1/33").is_none());
        assert!(network("203.0.113.7/32").is_none());
    }
}
