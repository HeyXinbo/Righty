// One upstream connection. Never replay writes across a disconnect.
use super::*;
use futures_util::{SinkExt, StreamExt};
use std::sync::atomic::{AtomicU64, Ordering::SeqCst};
use tokio::{
    net::UnixStream,
    sync::{broadcast, mpsc, oneshot},
    time::timeout,
};
use tokio_tungstenite::{
    client_async_with_config,
    tungstenite::{Message, protocol::WebSocketConfig},
};

struct Write {
    value: Value,
    reply: oneshot::Sender<Result<Value>>,
    epoch: u64,
    response: bool,
}
#[derive(Clone, Debug)]
pub struct Event {
    pub tid: String,
    pub name: &'static str,
    pub data: Arc<Value>,
}
#[derive(Clone)]
pub struct Rpc {
    writer: Arc<Mutex<Option<mpsc::Sender<Write>>>>,
    epoch: Arc<AtomicU64>,
    seq: Arc<AtomicU64>,
    pub events: broadcast::Sender<Event>,
}
impl Rpc {
    pub fn new() -> Self {
        Self {
            writer: Default::default(),
            epoch: Arc::new(AtomicU64::new(rand::random::<u64>() >> 16)),
            seq: Arc::new(AtomicU64::new(2)),
            events: broadcast::channel(512).0,
        }
    }
    pub fn epoch(&self) -> u64 {
        self.epoch.load(SeqCst)
    }
    pub fn connected(&self) -> bool {
        self.writer.lock().unwrap().is_some()
    }
    pub fn emit(&self, tid: &str, name: &'static str, data: Value) {
        let _ = self.events.send(Event {
            tid: tid.into(),
            name,
            data: Arc::new(data),
        });
    }
    async fn send(&self, value: Value, epoch: u64, response: bool) -> Result<Value> {
        let tx = self
            .writer
            .lock()
            .unwrap()
            .clone()
            .ok_or_else(Error::offline)?;
        let (reply, rx) = oneshot::channel();
        tx.try_send(Write {
            value,
            epoch,
            reply,
            response,
        })
        .map_err(|_| Error::offline())?;
        timeout(Duration::from_secs(16), rx)
            .await
            .map_err(|_| Error::new(504, "rpc_timeout", "RPC timeout"))?
            .map_err(|_| Error::offline())?
    }
    pub async fn call(&self, method: &str, params: Value) -> Result<Value> {
        self.send(
            json!({"id":self.seq.fetch_add(1,SeqCst),"method":method,"params":params}),
            self.epoch(),
            false,
        )
        .await
    }
    pub async fn reply(&self, id: Value, result: Value, epoch: u64) -> Result<Value> {
        self.send(json!({"id":id,"result":result}), epoch, true)
            .await
    }
}
impl App {
    pub async fn drive(self) {
        let mut delay = 1;
        loop {
            let _ = self.connection().await;
            if self.rpc.writer.lock().unwrap().take().is_some() {
                self.state.lock().unwrap().disconnect();
                self.rpc.emit("","bridge_status",json!({"codexConnected":false,"connectionEpoch":self.rpc.epoch(),"clearedApprovals":true}));
                delay = 1;
            }
            tokio::time::sleep(Duration::from_secs(delay)).await;
            delay = (delay * 2).min(10);
        }
    }
    async fn connection(&self) -> anyhow::Result<()> {
        let stream =
            UnixStream::connect(self.home.join("app-server-control/app-server-control.sock"))
                .await?;
        let cfg = WebSocketConfig {
            max_message_size: Some(32 * 1024 * 1024),
            max_frame_size: Some(32 * 1024 * 1024),
            ..Default::default()
        };
        let (mut ws, _) = timeout(
            Duration::from_secs(6),
            client_async_with_config("ws://localhost/", stream, Some(cfg)),
        )
        .await??;
        let init = json!({"id":1,"method":"initialize","params":{"clientInfo":{"name":"righty_mobile_bridge","version":env!("CARGO_PKG_VERSION")},"capabilities":{"experimentalApi":true,"requestAttestation":false}}});
        ws.send(Message::Text(init.to_string())).await?;
        timeout(Duration::from_secs(10), async {
            while let Some(frame) = ws.next().await {
                let m = frame?;
                if !m.is_text() {
                    continue;
                }
                let reply: Value = serde_json::from_str(m.to_text()?)?;
                if reply["id"] == 1 {
                    anyhow::ensure!(reply.get("result").is_some());
                    return Ok::<(), anyhow::Error>(());
                }
            }
            anyhow::bail!("closed")
        })
        .await??;
        ws.send(Message::Text(json!({"method":"initialized"}).to_string()))
            .await?;
        let epoch = self.rpc.epoch.fetch_add(1, SeqCst) + 1;
        let (tx, mut rx) = mpsc::channel::<Write>(128);
        *self.rpc.writer.lock().unwrap() = Some(tx);
        self.rpc.emit(
            "",
            "bridge_status",
            json!({"codexConnected":true,"connectionEpoch":epoch,"clearedApprovals":false}),
        );
        let mut pending: HashMap<u64, oneshot::Sender<Result<Value>>> = HashMap::new();
        let mut ping = tokio::time::interval(Duration::from_secs(20));
        ping.tick().await;
        let mut alive = true;
        loop {
            tokio::select! {
                _=ping.tick()=>{
                    anyhow::ensure!(alive);alive=false;
                    timeout(Duration::from_secs(4),ws.send(Message::Ping(vec![]))).await??;
                    pending.retain(|_,v|!v.is_closed());
                }
                Some(w)=rx.recv()=>{
                    if w.epoch!=epoch||w.reply.is_closed(){continue}
                    timeout(Duration::from_secs(6),ws.send(Message::Text(w.value.to_string()))).await??;
                    if w.response {let _=w.reply.send(Ok(Value::Null));}
                    else {pending.insert(w.value["id"].as_u64().unwrap(),w.reply);}
                }
                frame=ws.next()=>{
                    let Some(m)=frame else{break};let m=m?;alive=true;
                    if m.is_close(){break}
                    if !(m.is_text()||m.is_binary()){continue}
                    let mut v:Value=serde_json::from_slice(&m.into_data())?;
                    if v.get("method").is_some(){self.notify(strval(&v["method"]),&v["id"],&v["params"]);continue}
                    if let Some(id)=v["id"].as_u64() && let Some(tx)=pending.remove(&id){
                        let result=if v["error"].is_object(){Err(Error::new(502,"codex_rpc_error",strval(&v["error"]["message"])))}else{Ok(v["result"].take())};
                        let _=tx.send(result);
                    }
                }
            }
        }
        Ok(())
    }
    fn notify(&self, method: &str, id: &Value, p: &Value) {
        let tid = strval(&p["threadId"]);
        if tid.is_empty() {
            return;
        }
        let turn = strval(&p["turnId"]);
        let mut state = self.state.lock().unwrap();
        let (event, data) = match method {
            "turn/started" | "turn/completed" => {
                let t = models::turn(&p["turn"]);
                let key = strval(&t["id"]);
                let start = method.ends_with("started");
                if start {
                    state.active.insert(tid.into(), key.into());
                } else {
                    if state.active.get(tid).is_some_and(|s| s == key) {
                        state.active.remove(tid);
                    }
                    state
                        .outputs
                        .retain(|(th, tr, _), _| th != tid || tr != key);
                }
                (
                    if start {
                        "turn_started"
                    } else {
                        "turn_completed"
                    },
                    json!({"turn":t}),
                )
            }
            "item/agentMessage/delta" => (
                "agent_delta",
                json!({"turnId":turn,"itemId":p["itemId"],"delta":p["delta"]}),
            ),
            "item/mcpToolCall/progress" => (
                "mcp_progress",
                json!({"turnId":turn,"itemId":p["itemId"],"message":p["message"]}),
            ),
            "item/commandExecution/outputDelta" => {
                let key = (tid.into(), turn.into(), strval(&p["itemId"]).to_owned());
                let Some(i) = state.outputs.get_mut(&key) else {
                    return;
                };
                let out = format!("{}{}", strval(&i["outputPreview"]), strval(&p["delta"]));
                let clean =
                    models::item(&json!({"type":"commandExecution","aggregatedOutput":out}));
                i["outputPreview"] = clean["outputPreview"].clone();
                (
                    "command_output",
                    json!({"turnId":turn,"itemId":p["itemId"],"outputPreview":i["outputPreview"]}),
                )
            }
            "item/started" | "item/completed" => {
                let start = method.ends_with("started");
                let mut i = models::item(&p["item"]);
                if i["type"] == "commandExecution" {
                    let key = (tid.into(), turn.into(), strval(&i["id"]).to_owned());
                    if start {
                        i["status"] = json!("inProgress");
                        if state.outputs.len() < 128 {
                            state.outputs.insert(key, i.clone());
                        }
                    } else if let Some(old) = state.outputs.remove(&key)
                        && strval(&i["outputPreview"]).is_empty()
                    {
                        i["outputPreview"] = old["outputPreview"].clone()
                    }
                }
                (
                    if start {
                        "item_started"
                    } else {
                        "item_completed"
                    },
                    json!({"turnId":turn,"item":i}),
                )
            }
            "thread/status/changed" => {
                let status = strval(&p["status"]["type"]);
                if status != "active" {
                    state.active.remove(tid);
                    state.outputs.retain(|(th, _, _), _| th != tid);
                }
                if status == "notLoaded" {
                    state.joined.remove(tid);
                    state.settings.remove(tid);
                }
                (
                    "thread_status",
                    json!({"statusType":status,"activeTurnId":state.active.get(tid)}),
                )
            }
            "thread/queue/changed" => ("queue_dirty", Value::Null),
            "thread/settings/updated" => {
                let s = crate::actions::settings(&p["threadSettings"]);
                state.settings.insert(tid.into(), s.clone());
                ("settings_updated", s)
            }
            "serverRequest/resolved" => {
                let key = crate::actions::approval_key(&p["requestId"]);
                state.approvals.remove(&(tid.into(), key.clone()));
                ("approval_resolved", json!({"requestId":key}))
            }
            "error" => ("error", json!({"message":p["error"]["message"]})),
            _ if !id.is_null() => {
                let Some(approval) = crate::actions::Approval::new(method, id, p, self.rpc.epoch())
                else {
                    return;
                };
                let public = approval.public.clone();
                state
                    .approvals
                    .insert((tid.into(), strval(&public["requestId"]).into()), approval);
                ("approval_requested", public)
            }
            _ => return,
        };
        drop(state);
        self.rpc.emit(tid, event, data);
    }
}
