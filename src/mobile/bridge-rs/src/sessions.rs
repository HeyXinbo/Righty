use super::*;
use crate::actions::Approval;
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD as B64};
use std::collections::{BTreeMap, HashSet};

#[derive(Default)]
pub struct State {
    readers: HashMap<String, Reader>,
    pub joined: HashSet<String>,
    pub active: HashMap<String, String>,
    pub settings: HashMap<String, Value>,
    pub approvals: HashMap<(String, String), Approval>,
    pub outputs: HashMap<(String, String, String), Value>,
    pub receipts: BTreeMap<(String, String), (u64, Value)>,
    pub answered: HashMap<(String, String), f64>,
    pub meta: HashMap<String, Value>,
}
impl State {
    pub fn disconnect(&mut self) {
        self.joined.clear();
        self.active.clear();
        self.settings.clear();
        self.approvals.clear();
        self.outputs.clear();
    }
}
fn compact(v: &Value, live: bool) -> Value {
    let preview = strval(&v["preview"]).trim();
    let mut name = strval(&v["name"]).trim().to_owned();
    if name.is_empty() {
        name = preview
            .lines()
            .next()
            .unwrap_or(strval(&v["id"]))
            .chars()
            .take(64)
            .collect();
    }
    json!({"id":v["id"],"title":name,"preview":preview.chars().take(160).collect::<String>(),"cwd":v["cwd"],"createdAt":v["createdAt"],"updatedAt":v["updatedAt"],
    "mode":if live{"live"}else{"history"},"statusType":v["status"]["type"],"activeFlags":items(&v["status"]["activeFlags"]),
    "model":v["model"],"reasoningEffort":v["reasoningEffort"],"modelProvider":v["modelProvider"]})
}
fn key(a: &str, b: &str) -> String {
    hash(&format!("{a}\0{b}"))[..32].into()
}
fn norm(path: &str) -> String {
    Path::new(path)
        .canonicalize()
        .ok()
        .and_then(|p| p.to_str().map(String::from))
        .unwrap_or_else(|| path.into())
}
fn basename(p: &str) -> &str {
    Path::new(p)
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or(p)
}
pub struct Projects {
    pub targets: Vec<Value>,
    desktop: Value,
}
impl Projects {
    fn describe(&self, v: &Value) -> Value {
        let id = strval(&v["id"]);
        let cwd = norm(strval(&v["cwd"]));
        let mut t = self
            .targets
            .iter()
            .find(|t| v["projectId"].is_string() && v["projectId"] == t["pid"]);
        if t.is_none()
            && items(&self.desktop["projectless-thread-ids"])
                .iter()
                .any(|k| k == id)
        {
            return json!({"id":"unassigned","name":"未归类"});
        }
        let link = &self.desktop["thread-project-assignments"][id];
        if t.is_none() && link["projectKind"] == "local" && link["projectId"].is_string() {
            t = self
                .targets
                .iter()
                .find(|t| t["legacy"] == link["projectId"] || t["pid"] == link["projectId"]);
        }
        if let Some(t) = t.or_else(|| self.targets.iter().find(|t| t["cwd"] == cwd)) {
            json!({"id":t["group"],"name":t["name"]})
        } else {
            json!({"id":key("thread-folder",&cwd),"name":basename(&cwd)})
        }
    }
}
fn order(v: &Value) -> i64 {
    v["updatedAt"]
        .as_i64()
        .or_else(|| v["createdAt"].as_i64())
        .unwrap_or_default()
}
fn active(v: &Value) -> Option<&'static str> {
    let flags = items(&v["status"]["activeFlags"]);
    if flags.iter().any(|s| s == "waitingOnApproval") {
        Some("approval")
    } else if flags.iter().any(|s| s == "waitingOnUserInput") {
        Some("input")
    } else if v["status"]["type"] == "active" {
        Some("running")
    } else {
        None
    }
}
fn changed() -> Error {
    Error::new(409, "history_changed", "历史记录已变化，请刷新会话。")
}
fn cursor(c: &Value, turn: &Value, off: usize) -> Value {
    json!(B64.encode(json!([c, turn, off]).to_string()))
}
// Codex returns newest turns first. The phone uses an opaque cursor; a page can end
// within a turn. Only normalize items within this bounded slice of history.
fn window(rows: &[Value], pos: &Value, next: &Value) -> Result<(Vec<Value>, Value)> {
    let mut data = Vec::new();
    let mut count = 0;
    let mut budget = 65536usize;
    let skip = if pos[1].is_string() {
        rows.iter()
            .position(|t| t["id"] == pos[1])
            .ok_or_else(changed)?
    } else {
        0
    };
    let mut older = if next.is_string() {
        cursor(next, &Value::Null, 0)
    } else {
        Value::Null
    };
    for (index, r) in rows.iter().enumerate().skip(skip) {
        let all = items(&r["items"]);
        let end = if index == skip && pos[1].is_string() {
            pos[2].as_u64().ok_or_else(changed)? as usize
        } else {
            all.len()
        };
        if end > all.len() {
            return Err(changed());
        }
        let mut picked = vec![];
        for raw in all[..end].iter().rev() {
            if count == 80 {
                break;
            }
            let item = models::item(raw);
            let size = item.to_string().len();
            if count > 0 && size > budget {
                break;
            }
            budget = budget.saturating_sub(size);
            picked.push(item);
            count += 1;
        }
        let start = end - picked.len();
        if !picked.is_empty() || end == 0 {
            picked.reverse();
            data.push(json!({"id":r["id"],"status":r["status"],"durationMs":r["durationMs"],"error":r["error"],"items":picked}));
        }
        if start > 0 {
            older = cursor(&pos[0], &r["id"], start);
            break;
        }
        if data.len() == 12 || count == 80 || budget == 0 {
            if let Some(r) = rows.get(index + 1) {
                older = cursor(&pos[0], &r["id"], items(&r["items"]).len())
            }
            break;
        }
    }
    data.reverse();
    models::mark_answered(&mut data);
    Ok((data, older))
}
impl App {
    pub async fn projects(&self, dirs: &[String]) -> Projects {
        let desktop: Value = std::fs::read(self.home.join(".codex-global-state.json"))
            .ok()
            .and_then(|b| serde_json::from_slice(&b).ok())
            .unwrap_or_default();
        let rows = tokio::time::timeout(
            Duration::from_secs(2),
            self.call("project/list", json!({"limit":100})),
        )
        .await
        .ok()
        .and_then(Result::ok)
        .unwrap_or_default();
        let mut aliases = HashMap::new();
        for host in desktop["app-server-project-id-by-legacy-project-id-by-host"]
            .as_object()
            .into_iter()
            .flat_map(|m| m.values())
        {
            for (k, v) in host.as_object().into_iter().flatten() {
                if desktop["local-projects"].get(k).is_some() {
                    aliases.insert(strval(v), k.as_str());
                }
            }
        }
        let mut targets: Vec<Value> = Vec::new();
        let mut add = |id: &str, legacy: &str, name: &str, cwd: String, server: bool| {
            if id.is_empty()
                || !dirs.contains(&cwd)
                || (!server && targets.iter().any(|t| t["cwd"] == cwd))
            {
                return;
            }
            let group = key("project", id);
            let order = items(&desktop["project-order"])
                .iter()
                .position(|p| p == legacy)
                .unwrap_or(1000000);
            targets.push(json!({"group":group,"id":key(&group,&cwd),"name":if name.is_empty(){basename(&cwd)}else{name},"order":order,"cwd":cwd,"pid":server.then_some(id),"legacy":legacy}));
        };
        for r in items(&rows["data"]) {
            let id = strval(&r["id"]);
            for root in items(&r["roots"]) {
                add(
                    id,
                    aliases.get(id).copied().unwrap_or(id),
                    strval(&r["name"]),
                    norm(strval(&root["path"])),
                    true,
                )
            }
        }
        for (k, v) in desktop["local-projects"].as_object().into_iter().flatten() {
            for p in items(&v["rootPaths"]) {
                add(k, k, strval(&v["name"]), norm(strval(p)), false)
            }
        }
        for cwd in dirs {
            add(&format!("dir:{cwd}"), "", "", cwd.clone(), false);
        }
        targets.sort_by_key(|t| (t["order"].as_u64(), strval(&t["name"]).to_lowercase()));
        Projects { targets, desktop }
    }
    pub async fn loaded(&self) -> Result<HashSet<String>> {
        let mut ids = HashSet::new();
        let mut cursor = Value::Null;
        loop {
            let r = self
                .call("thread/loaded/list", json!({"cursor":cursor}))
                .await?;
            ids.extend(
                items(&r["data"])
                    .iter()
                    .filter_map(|v| v.as_str().map(String::from)),
            );
            if !r["nextCursor"].is_string() || cursor == r["nextCursor"] {
                break;
            }
            cursor = r["nextCursor"].clone();
        }
        Ok(ids)
    }
    pub async fn meta(&self, tid: &str) -> Result<Value> {
        let mut r = self
            .call("thread/read", json!({"threadId":tid,"includeTurns":false}))
            .await?;
        let t = r["thread"].take();
        if t["id"] != tid || !self.allowed(tid, strval(&t["cwd"])) {
            return Err(Error::forbidden());
        }
        self.remember(&t);
        Ok(t)
    }
    pub fn remember(&self, t: &Value) {
        let mut st = self.state.lock().unwrap();
        if st.meta.len() >= 3000 {
            st.meta.clear();
        }
        st.meta.insert(
            strval(&t["id"]).to_string(),
            json!({"id":t["id"],"cwd":t["cwd"],"path":t["path"],"updatedAt":t["updatedAt"]}),
        );
    }
    pub async fn list(&self, activity_only: bool, after: Option<&str>) -> Result<Value> {
        let rules = self.rules();
        let live = self.loaded().await?;
        let mut cursor = json!(after);
        let mut rows = HashMap::new();
        if !rules.dirs.is_empty() {
            for _ in 0..if activity_only { 1 } else { 10 } {
                let r=self.call("thread/list",json!({"cwd":rules.dirs,"limit":100,"useStateDbOnly":true,"sortKey":"updated_at","sortDirection":"desc","cursor":cursor})).await?;
                for v in items(&r["data"]) {
                    let tid = strval(&v["id"]);
                    if rules.allows(tid, strval(&v["cwd"])) {
                        rows.insert(tid.to_owned(), v.clone());
                    }
                }
                if cursor == r["nextCursor"] {
                    cursor = Value::Null;
                    break;
                }
                cursor = r["nextCursor"].clone();
                if cursor.is_null() {
                    break;
                }
            }
        }
        for tid in rules.tids.iter().chain(live.iter()) {
            if (live.contains(tid) || !rows.contains_key(tid))
                && let Ok(t) = self.meta(tid).await
            {
                rows.insert(tid.clone(), t);
            }
        }
        let mut activity = json!({});
        let mut live_ids = vec![];
        for (tid, v) in &rows {
            self.remember(v);
            if live.contains(tid) {
                live_ids.push(tid.clone());
                if let Some(a) = active(v) {
                    activity[tid] = json!(a)
                }
            } else if order(v) > (now() as i64 - 300)
                && let Some(a) = self.desktop(v)
            {
                activity[tid] = json!(if a["stage"] == "waiting" {
                    "waiting"
                } else {
                    "running"
                })
            }
        }
        for ((tid, _), a) in &self.state.lock().unwrap().approvals {
            if rows.contains_key(tid) {
                activity[tid] = json!(if a.public["kind"] == "question" {
                    "input"
                } else {
                    "approval"
                })
            }
        }
        if activity_only {
            return Ok(json!({"activity":activity,"liveThreadIds":live_ids}));
        }
        let index = self.projects(&rules.dirs).await;
        let mut threads: Vec<_> = rows.into_values().collect();
        threads.sort_by_key(|t| std::cmp::Reverse(order(t)));
        let mut rank = HashMap::new();
        for t in &mut threads {
            let id = strval(&t["id"]);
            let mut s = compact(t, live.contains(id));
            let mut p = index.describe(t);
            let n = rank.len();
            p["order"] = json!(*rank.entry(strval(&p["id"]).to_string()).or_insert(n));
            s["project"] = p;
            s["activity"] = activity[id].clone();
            *t = s;
        }
        let mut choices = vec![];
        for target in &index.targets {
            let hint = if index
                .targets
                .iter()
                .filter(|t| t["name"] == target["name"])
                .count()
                > 1
            {
                let cwd = strval(&target["cwd"]);
                cwd.rsplitn(3, '/')
                    .take(2)
                    .collect::<Vec<_>>()
                    .into_iter()
                    .rev()
                    .collect::<Vec<_>>()
                    .join("/")
            } else {
                String::new()
            };
            choices.push(json!({"id":target["id"],"name":target["name"],"group":target["group"],"order":rank.get(strval(&target["group"])).copied().unwrap_or(rank.len()),"hint":hint}));
        }
        choices.sort_by_key(|v| v["order"].as_u64());
        Ok(
            json!({"threads":threads,"projects":choices,"activitySupported":true,"hasAllowlist":!rules.dirs.is_empty()||!rules.tids.is_empty(),
            "codexConnected":self.rpc.connected(),"nextCursor":cursor,"syncedAt":iso()}),
        )
    }
    // Large recordings may contain a single turn with more bytes than an RPC frame.
    // Page backward from a stable item id, so an appended event can't shift an offset.
    async fn by_item(&self, tid: &str, pos: &Value) -> Result<(Vec<Value>, Value)> {
        let response=self.call("thread/turns/list",json!({"threadId":tid,"limit":12,"itemsView":"notLoaded","sortDirection":"desc","cursor":pos[0]})).await?;
        let rows = items(&response["data"]);
        let mut older = if response["nextCursor"].is_string() {
            cursor(&response["nextCursor"], &Value::Null, 0)
        } else {
            Value::Null
        };
        let skip = if pos[1].is_string() {
            rows.iter()
                .position(|r| r["id"] == pos[1])
                .ok_or_else(changed)?
        } else {
            0
        };
        let mut turns = vec![];
        let mut remaining = 65536usize;
        let mut count = 0;
        for (n, row) in rows.iter().enumerate().skip(skip) {
            let turn = &row["id"];
            let anchor = if n == skip && pos[2].is_string() {
                json!({"type":"item","itemId":pos[2]})
            } else {
                Value::Null
            };
            let data=self.call("thread/items/list",json!({"threadId":tid,"turnId":turn,"limit":80-count,"cursor":anchor,"sortDirection":"desc","deferImages":true})).await?;
            let mut picked = vec![];
            let entries = data["data"].as_array().ok_or_else(changed)?;
            for e in entries {
                if e["turnId"] != *turn || !e["item"]["id"].is_string() {
                    return Err(changed());
                }
                let item = models::item(&e["item"]);
                let size = item.to_string().len();
                if count > 0 && size > remaining {
                    break;
                }
                picked.push(item);
                remaining = remaining.saturating_sub(size);
                count += 1;
                if count == 80 {
                    break;
                }
            }
            let more = picked.len() < entries.len() || data["nextCursor"].is_string();
            if more {
                let last = picked.last().map(|v| v["id"].clone()).unwrap_or_default();
                if last.is_null() && turns.is_empty() {
                    return Err(changed());
                }
                older = json!(B64.encode(json!([pos[0], turn, last, "item"]).to_string()));
            }
            if !picked.is_empty() || !more {
                picked.reverse();
                turns.push(json!({"id":turn,"status":row["status"],"error":row["error"],"durationMs":row["durationMs"],"items":picked}));
            }
            if more {
                break;
            }
            if count >= 80 || remaining == 0 {
                if let Some(next) = rows.get(n + 1) {
                    older =
                        json!(B64.encode(json!([pos[0], next["id"], null, "item"]).to_string()));
                }
                break;
            }
        }
        turns.reverse();
        models::mark_answered(&mut turns);
        Ok((turns, older))
    }
    pub async fn page(&self, tid: &str, before: Option<&str>) -> Result<(Vec<Value>, Value)> {
        let pos: Value = if let Some(raw) = before {
            let v: Value = serde_json::from_slice(&B64.decode(raw).map_err(|_| changed())?)
                .map_err(|_| changed())?;
            if !matches!(items(&v).len(), 3 | 4)
                || !(v[0].is_null() || v[0].is_string())
                || !(v[1].is_null() || v[1].is_string())
                || (items(&v).len() == 4
                    && (v[3] != "item" || !(v[2].is_null() || v[2].is_string())))
            {
                return Err(changed());
            }
            v
        } else {
            json!([null, null, 0])
        };
        let meta = self
            .state
            .lock()
            .unwrap()
            .meta
            .get(tid)
            .cloned()
            .unwrap_or_default();
        if pos[3] == "item"
            || (pos[1].is_null()
                && media::history::open_recording(&self.home, &meta)
                    .and_then(|f| f.metadata().ok())
                    .is_some_and(|m| m.len() > 8 * 1024 * 1024))
        {
            match self.by_item(tid, &pos).await {
                Err(e) if e.unsupported() && pos[3].is_null() => {}
                result => return result,
            }
        }
        let r=self.call("thread/turns/list",json!({"threadId":tid,"limit":12,"itemsView":"full","sortDirection":"desc","cursor":pos[0]})).await;
        match r {
            Ok(mut data) => {
                let mut raw = meta;
                raw["turns"] = data["data"].take();
                media::remember_media(&raw);
                window(items(&raw["turns"]), &pos, &data["nextCursor"])
            }
            Err(e) if e.unsupported() => {
                let mut t = self
                    .call("thread/read", json!({"threadId":tid,"includeTurns":true}))
                    .await?;
                let t = &mut t["thread"];
                if t["id"] != tid || !self.allowed(tid, strval(&t["cwd"])) {
                    return Err(Error::forbidden());
                }
                let rows = t["turns"].as_array_mut().ok_or_else(changed)?;
                rows.reverse();
                window(rows, &pos, &Value::Null)
            }
            Err(e) => Err(e),
        }
    }
    pub async fn join(&self, tid: &str) -> Result<()> {
        let _guard = self.lock(&format!("join:{tid}")).await;
        if self.state.lock().unwrap().joined.contains(tid) {
            return Ok(());
        }
        let epoch = self.rpc.epoch();
        let r = self
            .call("thread/resume", json!({"threadId":tid,"excludeTurns":true}))
            .await?;
        let t = &r["thread"];
        if t["id"] != tid || !self.allowed(tid, strval(&t["cwd"])) {
            return Err(Error::forbidden());
        }
        let mut st = self.state.lock().unwrap();
        if self.rpc.epoch() != epoch || !self.rpc.connected() {
            return Err(Error::offline());
        }
        st.joined.insert(tid.into());
        st.settings.insert(tid.into(), crate::actions::settings(&r));
        Ok(())
    }
    pub async fn snapshot(&self, tid: &str, before: Option<&str>) -> Result<Value> {
        let epoch = self.rpc.epoch();
        let (t, loaded) = tokio::try_join!(self.meta(tid), self.loaded())?;
        let live = loaded.contains(tid);
        if live && before.is_none() {
            self.join(tid).await?;
        }
        if !live {
            let mut s = self.state.lock().unwrap();
            s.joined.remove(tid);
            s.active.remove(tid);
            s.settings.remove(tid);
        }
        let (page, queue, bots) = tokio::join!(
            self.page(tid, before),
            self.queue(tid),
            self.bots(live.then_some(tid))
        );
        let (mut turns, older) = page?;
        if epoch != self.rpc.epoch() || !self.rpc.connected() {
            return Err(Error::offline());
        }
        let mut state = self.state.lock().unwrap();
        let mut active = None;
        if live && before.is_none() {
            for turn in &mut turns {
                let key = strval(&turn["id"]).to_owned();
                if turn["status"] == "inProgress" {
                    active = Some(key.clone());
                    for ((th, tr, id), i) in &state.outputs {
                        if th == tid
                            && tr == &key
                            && let Some(list) = turn["items"].as_array_mut()
                        {
                            if let Some(cmd) = list.iter_mut().find(|x| x["id"] == *id) {
                                cmd["outputPreview"] = i["outputPreview"].clone()
                            } else {
                                list.push(i.clone())
                            }
                        }
                    }
                }
            }
            if let Some(id) = &active {
                state.active.insert(tid.into(), id.clone());
            }
        }
        let approvals: Vec<_> = state
            .approvals
            .iter()
            .filter(|((k, _), _)| k == tid && live)
            .map(|(_, v)| &v.public)
            .collect();
        let busy = active.is_some();
        Ok(
            json!({"thread":compact(&t,live),"mode":if live{"live"}else{"history"},"settings":state.settings.get(tid),
            "codexConnected":true,"connectionEpoch":epoch,"activeTurnId":active,"syncedAt":iso(),"turns":turns,"older":older,
            "queue":queue?,"approvals":approvals,"bots":bots,"capabilities":{"canContinue":!live,"canSteer":busy,"canInterrupt":busy,"canStartTurn":live&&!busy,"canQueue":true,"canWithdraw":true,"canApprove":live}}),
        )
    }
}

#[derive(Default)]
struct Reader {
    identity: (u64, u64),
    offset: u64,
    started: Option<f64>,
    updated: f64,
    calls: HashMap<String, f64>,
    last: Option<f64>,
}
impl Reader {
    fn consume(&mut self, id: &str, v: &Value) {
        let Ok(date) = chrono::DateTime::parse_from_rfc3339(strval(&v["timestamp"])) else {
            return;
        };
        let ts = date.timestamp_millis() as f64 / 1000.;
        let p = &v["payload"];
        self.updated = ts;
        let key = strval(&p["call_id"]);
        match (strval(&v["type"]), strval(&p["type"])) {
            ("event_msg", "task_complete" | "turn_aborted") => {
                self.started = None;
                self.calls.clear();
                self.last = None;
            }
            ("event_msg", kind)
                if kind == "task_started"
                    || (kind == "item_completed"
                        && self.started.is_none()
                        && p["thread_id"] == id) =>
            {
                self.started = Some(ts);
                self.calls.clear();
                self.last = None;
            }
            ("response_item", "function_call" | "custom_tool_call")
                if self.started.is_some()
                    && !key.is_empty()
                    && matches!(
                        strval(&p["name"]),
                        "exec_command"
                            | "shell"
                            | "shell_command"
                            | "exec"
                            | "wait"
                            | "write_stdin"
                    ) =>
            {
                if self.calls.len() >= 32 {
                    self.calls.clear();
                }
                self.calls.insert(key.to_owned(), ts);
            }
            ("response_item", "function_call_output" | "custom_tool_call_output")
                if self.calls.remove(key).is_some() =>
            {
                self.last = Some(ts)
            }
            _ => {}
        }
    }
}
impl App {
    pub fn desktop(&self, t: &Value) -> Option<Value> {
        use std::{
            io::{Read, Seek, SeekFrom},
            os::unix::fs::MetadataExt,
        };
        const WINDOW: u64 = 2 * 1024 * 1024;
        let mut f = media::history::open_recording(&self.home, t)?;
        let m = f.metadata().ok()?;
        if !m.is_file() {
            return None;
        }
        let key = (m.dev(), m.ino());
        let size = m.len();
        let id = strval(&t["id"]);
        let mut r = self
            .state
            .lock()
            .ok()?
            .readers
            .remove(id)
            .unwrap_or_default();
        if key != r.identity || size < r.offset || size - r.offset > WINDOW {
            r = Reader {
                identity: key,
                offset: size.saturating_sub(WINDOW),
                ..Default::default()
            };
        }
        if size > r.offset {
            f.seek(SeekFrom::Start(r.offset)).ok()?;
            let mut bytes = vec![];
            f.take(size - r.offset).read_to_end(&mut bytes).ok()?;
            for line in bytes
                .split_inclusive(|b| *b == 10)
                .filter(|l| l.last() == Some(&10))
            {
                r.offset += line.len() as u64;
                if line.len() <= 131072
                    && let Ok(v) = serde_json::from_slice(line)
                {
                    r.consume(id, &v);
                }
            }
        }
        let age = now() - r.updated;
        let status = r.started.filter(|_| age <= 300.).map(|start| {
            json!({
      "startedAt":r.calls.values().copied().fold(start,f64::max),"lastCommandAt":r.last,
      "stage":if age>60.{"waiting"}else if r.calls.is_empty(){"working"}else{"command"}})
        });
        let mut s = self.state.lock().ok()?;
        if s.readers.len() >= 256 {
            s.readers.clear();
        }
        s.readers.insert(id.into(), r);
        status
    }
}
