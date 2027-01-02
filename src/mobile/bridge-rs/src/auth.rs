// Keep the existing device record format, sibling flock and atomic rename compatible.
use super::*;
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use rand::{Rng, RngCore};
use std::{fs, io::Write, os::unix::fs::OpenOptionsExt};
use subtle::ConstantTimeEq;
fn secret(n: usize) -> String {
    let mut b = vec![0; n];
    rand::rngs::OsRng.fill_bytes(&mut b);
    URL_SAFE_NO_PAD.encode(b)
}
pub fn same(a: &str, b: &str) -> bool {
    !a.is_empty() && a.as_bytes().ct_eq(b.as_bytes()).into()
}

pub fn public(d: &Value) -> Value {
    json!({"id":d["id"],"name":d["name"],"createdAt":d["created_at"],"lastSeenAt":d["last_seen_at"],"revokedAt":d["revoked_at"],"active":d["revoked_at"].is_null()})
}

#[derive(Default)]
struct Docs {
    pending: HashMap<String, (DocKey, f64)>,
    grants: HashMap<DocKey, f64>,
}
type DocKey = (String, String, PathBuf);
impl Docs {
    fn expire(&mut self) {
        let t = now();
        self.pending.retain(|_, (_, until)| *until > t);
        self.grants.retain(|_, until| *until > t);
    }
}
pub struct Store {
    remote: bool,
    path: PathBuf,
    failures: Mutex<Vec<(String, f64)>>,
    docs: Mutex<Docs>,
}
impl Store {
    fn active(&self, d: &Value) -> bool {
        d["revoked_at"].is_null()
            && (!self.remote || now() < d["created_at"].as_f64().unwrap_or_default() + 2592000.)
    }
    pub fn new(path: PathBuf, remote: bool) -> Self {
        Self {
            remote,
            path,
            failures: Mutex::default(),
            docs: Mutex::default(),
        }
    }
    pub fn read(&self) -> Result<Value> {
        match fs::read(&self.path) {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                Ok(json!({"devices":[],"codes":[]}))
            }
            Ok(data) => {
                let v: Value = serde_json::from_slice(&data).map_err(|_| Error::store())?;
                if !v["devices"].is_array() || !v["codes"].is_array() {
                    return Err(Error::store());
                }
                Ok(v)
            }
            _ => Err(Error::store()),
        }
    }
    fn change<T>(&self, f: impl FnOnce(&mut Value) -> Result<T>) -> Result<T> {
        let lock = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW)
            .open(self.path.with_extension("json.lock"))
            .map_err(|_| Error::store())?;
        lock.lock().map_err(|_| Error::store())?;
        let mut v = self.read()?;
        let out = f(&mut v)?;
        let dir = self.path.parent().unwrap();
        let mut tmp = tempfile::NamedTempFile::new_in(dir).map_err(|_| Error::store())?;
        tmp.write_all(v.to_string().as_bytes())
            .and_then(|_| tmp.as_file().sync_all())
            .map_err(|_| Error::store())?;
        tmp.persist(&self.path).map_err(|_| Error::store())?;
        Ok(out)
    }
    pub fn clear(&self) -> Result<()> {
        if !items(&self.read()?["codes"]).is_empty() {
            self.change(|v| {
                v["codes"] = json!([]);
                Ok(())
            })?
        }
        Ok(())
    }
    pub fn pair(&self) -> Result<(String, String, f64)> {
        let alphabet = b"23456789ABCDEFGHJKLMNPQRSTUVWXYZ";
        let raw: String = (0..12)
            .map(|_| alphabet[rand::rngs::OsRng.gen_range(0..alphabet.len())] as char)
            .collect();
        let id = uuid::Uuid::new_v4().to_string();
        let expiry = now() + 300.;
        self.change(|v|{v["codes"]=json!([{"id":id,"label":"","code_hash":hash(&raw),"created_at":now(),"expires_at":expiry,"used_at":null}]);Ok(())})?;
        Ok((
            id,
            format!("{}-{}-{}", &raw[..4], &raw[4..8], &raw[8..]),
            expiry,
        ))
    }
    pub fn exchange(&self, peer: &str, body: &Value) -> Result<(Value, String)> {
        let mut failures = self.failures.lock().unwrap();
        let t = now();
        failures.retain(|(_, at)| t - *at < 300.);
        if failures.len() >= 100 || failures.iter().filter(|(ip, _)| ip == peer).count() >= 5 {
            return Err(Error::new(
                429,
                "rate_limited",
                "配对尝试过多，请稍后再试。",
            ));
        }
        let raw = strval(&body["code"])
            .to_ascii_uppercase()
            .chars()
            .filter(char::is_ascii_alphanumeric)
            .collect::<String>();
        let h = hash(&raw);
        let mut name = strval(&body["deviceName"])
            .trim()
            .chars()
            .take(80)
            .collect::<String>();
        if name.is_empty() {
            name = "手机浏览器".into()
        }
        let token = secret(32);
        let device = json!({"id":uuid::Uuid::new_v4().to_string(),"name":name,"token_hash":hash(&token),"csrf_token":secret(24),"created_at":t,"last_seen_at":t,"revoked_at":null});
        self.change(|v| {
            let Some(code) = v["codes"].as_array_mut().unwrap().iter_mut().find(|c| {
                same(&h, strval(&c["code_hash"]))
                    && c["used_at"].is_null()
                    && c["expires_at"].as_f64().unwrap_or_default() > t
            }) else {
                failures.push((peer.into(), t));
                return Err(Error::new(
                    401,
                    "pairing_failed",
                    "配对码无效、已使用或已过期。",
                ));
            };
            code["used_at"] = json!(t);
            v["devices"].as_array_mut().unwrap().push(device.clone());
            Ok(())
        })?;
        failures.retain(|(ip, _)| ip != peer);
        Ok((device, token))
    }
    pub fn authenticate(&self, token: &str) -> Result<Value> {
        let h = hash(token);
        let denied = || Error::new(401, "unauthorized", "设备会话无效或已被撤销，请重新配对。");
        let v = self.read()?;
        let d = items(&v["devices"])
            .iter()
            .find(|d| same(strval(&d["token_hash"]), &h) && self.active(d))
            .ok_or_else(denied)?;
        if now() - d["last_seen_at"].as_f64().unwrap_or_default() > 60. {
            self.change(|v| {
                let d = v["devices"]
                    .as_array_mut()
                    .unwrap()
                    .iter_mut()
                    .find(|d| same(strval(&d["token_hash"]), &h) && self.active(d))
                    .ok_or_else(denied)?;
                d["last_seen_at"] = json!(now());
                Ok(d.clone())
            })
        } else {
            Ok(d.clone())
        }
    }
    pub fn revoke(&self, id: &str) -> Result<()> {
        self.change(|v| {
            for d in v["devices"].as_array_mut().unwrap() {
                if d["id"] == id {
                    d["revoked_at"] = json!(now());
                }
            }
            Ok(())
        })
    }
    pub fn devices(&self) -> Result<Vec<Value>> {
        Ok(items(&self.read()?["devices"])
            .iter()
            .filter(|d| self.active(d))
            .map(|d| json!({"id":d["id"],"name":d["name"]}))
            .collect())
    }
    pub fn documents(&self, devices: &[Value]) -> Vec<Value> {
        let mut docs = self.docs.lock().unwrap();
        docs.expire();
        docs.pending
            .iter()
            .filter_map(|(id, ((dev, tid, path), _))| {
                devices
                    .iter()
                    .find(|d| d["id"] == *dev)
                    .map(|d| json!({"id":id,"thread":tid,"device":d["name"],"path":path}))
            })
            .collect()
    }
    pub fn decide(&self, id: &str, yes: bool) {
        let mut docs = self.docs.lock().unwrap();
        docs.expire();
        if let Some((key, _)) = docs.pending.remove(id)
            && yes
        {
            docs.grants.insert(key, now() + 1800.);
        }
    }
    pub fn reset_docs(&self) {
        *self.docs.lock().unwrap() = Docs::default();
    }
}
#[derive(Default)]
pub struct Rules {
    pub tids: Vec<String>,
    pub dirs: Vec<String>,
}
fn strings(v: &Value) -> Vec<String> {
    items(v)
        .iter()
        .filter_map(|s| s.as_str().map(String::from))
        .filter(|s| !s.is_empty())
        .collect()
}
impl Rules {
    pub fn allows(&self, tid: &str, cwd: &str) -> bool {
        !tid.is_empty()
            && (self.tids.iter().any(|t| t == tid)
                || (Path::new(cwd).is_absolute()
                    && fs::canonicalize(cwd)
                        .is_ok_and(|p| self.dirs.iter().any(|d| Path::new(d) == p))))
    }
}
impl App {
    pub fn device_active(&self, id: &str) -> bool {
        self.auth.read().is_ok_and(|v| {
            items(&v["devices"])
                .iter()
                .any(|d| d["id"] == id && self.auth.active(d))
        })
    }
    pub async fn document(&self, device: &str, tid: &str, path: &Path) -> bool {
        let key = (device.to_string(), tid.to_string(), path.to_path_buf());
        let mut docs = self.auth.docs.lock().unwrap();
        docs.expire();
        if docs.grants.contains_key(&key) {
            return true;
        }
        if docs.pending.len() < 16 && !docs.pending.values().any(|(k, _)| k == &key) {
            docs.pending.insert(secret(16), (key, now() + 600.));
        }
        false
    }
    pub fn rules(&self) -> Rules {
        let path = self.root.parent().unwrap().join("allowlist.json");
        let mut rules = Rules::default();
        let dirs = match fs::read(&path) {
            Ok(data) => {
                let v: Value = serde_json::from_slice(&data).unwrap_or_default();
                rules.tids = strings(&v["thread_ids"]);
                strings(&v["cwds"])
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound && !path.is_symlink() => {
                let s = fs::read_to_string(self.home.join("config.toml")).unwrap_or_default();
                toml::from_str::<toml::Table>(&s)
                    .ok()
                    .and_then(|v| v.get("projects")?.as_table().cloned())
                    .unwrap_or_default()
                    .into_iter()
                    .filter_map(|(k, v)| {
                        (v.get("trust_level")?.as_str()? == "trusted").then_some(k)
                    })
                    .collect()
            }
            _ => vec![],
        };
        rules.dirs = dirs
            .into_iter()
            .filter(|d| Path::new(d).is_absolute())
            .filter_map(|s| fs::canonicalize(s).ok()?.to_str().map(String::from))
            .collect();
        rules.dirs.sort();
        rules.dirs.dedup();
        rules
    }
    pub fn allowed(&self, tid: &str, cwd: &str) -> bool {
        self.rules().allows(tid, cwd)
    }
}
