//! Recover recorded image-view results without opening arbitrary original paths.

use percent_encoding::percent_decode_str;
use regex::Regex;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::{HashMap, VecDeque};
use std::ffi::CString;
use std::fs::{self, File};
use std::io::{Read, Seek, SeekFrom};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::MetadataExt;
use std::os::unix::io::FromRawFd;
use std::path::Path;
use std::sync::{Mutex, OnceLock};
use url::Url;

use super::{FILE_LIMIT, image_type, inline_image};

const MAX_LINE: usize = 2 * FILE_LIMIT;
const MAX_CACHED_SESSIONS: usize = 6;

type Sig = (String, u64, u64, u64, i64, i64);
type IndexKey = (String, String, String);
type IndexEntry = (u64, [u8; 32], usize);
type IndexMap = HashMap<IndexKey, IndexEntry>;

fn tid_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^[A-Za-z0-9_-]+$").unwrap())
}

fn cache() -> &'static Mutex<VecDeque<(Sig, IndexMap)>> {
    static CACHE: OnceLock<Mutex<VecDeque<(Sig, IndexMap)>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(VecDeque::new()))
}

fn image_urls(payload: &Value) -> Vec<&str> {
    let Some(output) = payload.get("output").and_then(Value::as_array) else {
        return Vec::new();
    };
    output
        .iter()
        .filter(|part| part.get("type").and_then(Value::as_str) == Some("input_image"))
        .map(|part| part.get("image_url").and_then(Value::as_str).unwrap_or(""))
        .collect()
}

fn recorded_path(value: &str) -> String {
    if value.starts_with("file://") {
        if let Ok(url) = Url::parse(value)
            && (url.host_str().is_none() || url.host_str() == Some(""))
        {
            return percent_decode_str(url.path())
                .decode_utf8_lossy()
                .into_owned();
        }
        return String::new();
    }
    value.to_string()
}

fn read_bounded_line(file: &mut File, limit: usize) -> Option<Vec<u8>> {
    if limit == 0 {
        return Some(Vec::new());
    }
    let mut out = Vec::new();
    let mut buf = [0u8; 8192];
    while out.len() < limit {
        let to_read = (limit - out.len()).min(buf.len());
        let n = file.read(&mut buf[..to_read]).ok()?;
        if n == 0 {
            break;
        }
        if let Some(nl) = buf[..n].iter().position(|&b| b == b'\n') {
            out.extend_from_slice(&buf[..=nl]);
            let unread = n - nl - 1;
            if unread > 0 {
                file.seek(SeekFrom::Current(-(unread as i64))).ok()?;
            }
            return Some(out);
        }
        out.extend_from_slice(&buf[..n]);
    }
    Some(out)
}

fn contains_bytes(haystack: &[u8], needle: &[u8]) -> bool {
    haystack.windows(needle.len()).any(|w| w == needle)
}

fn build_index(file: &mut File, size: u64, tid: &str) -> IndexMap {
    let mut offsets = IndexMap::new();
    if file.seek(SeekFrom::Start(0)).is_err() {
        return offsets;
    }
    let Some(first_line) = read_bounded_line(file, MAX_LINE) else {
        return offsets;
    };
    let Ok(first) = serde_json::from_slice::<Value>(&first_line) else {
        return offsets;
    };
    if first.get("type").and_then(Value::as_str) != Some("session_meta")
        || first
            .get("payload")
            .and_then(|p| p.get("id"))
            .and_then(Value::as_str)
            != Some(tid)
    {
        return offsets;
    }

    let mut pending: Vec<IndexKey> = Vec::new();
    let mut call_id: Option<String> = None;

    while let Ok(position) = file.stream_position() {
        if position >= size {
            break;
        }
        let limit = (MAX_LINE as u64).min(size - position) as usize;
        let Some(line) = read_bounded_line(file, limit) else {
            break;
        };
        // Partial append or oversized record stops indexing.
        if !line.ends_with(b"\n") {
            break;
        }
        if !contains_bytes(&line, b"\"ImageView\"")
            && !contains_bytes(&line, b"\"function_call")
            && !contains_bytes(&line, b"\"custom_tool_call")
        {
            continue;
        }
        let Ok(record) = serde_json::from_slice::<Value>(&line) else {
            break;
        };
        let Some(payload) = record.get("payload").and_then(Value::as_object) else {
            continue;
        };
        let kind = payload.get("type").and_then(Value::as_str).unwrap_or("");
        let rec_type = record.get("type").and_then(Value::as_str).unwrap_or("");

        if rec_type == "event_msg" && kind == "item_completed" {
            let item = payload.get("item").and_then(Value::as_object);
            if let Some(item) = item
                && item.get("type").and_then(Value::as_str) == Some("ImageView")
            {
                if payload.get("thread_id").and_then(Value::as_str) != Some(tid) {
                    pending.clear();
                    continue;
                }
                if let (Some(turn_id), Some(item_id), Some(path)) = (
                    payload.get("turn_id").and_then(Value::as_str),
                    item.get("id").and_then(Value::as_str),
                    item.get("path").and_then(Value::as_str),
                ) {
                    pending.push((
                        turn_id.to_string(),
                        item_id.to_string(),
                        recorded_path(path),
                    ));
                }
            }
            continue;
        }
        if rec_type != "response_item" {
            continue;
        }
        if kind == "custom_tool_call" || kind == "function_call" {
            // A yielded exec can deliver its images with the following wait.
            if payload.get("name").and_then(Value::as_str) != Some("wait") {
                pending.clear();
            }
            call_id = payload
                .get("call_id")
                .and_then(Value::as_str)
                .map(String::from);
        } else if kind == "custom_tool_call_output" || kind == "function_call_output" {
            let batch = std::mem::take(&mut pending);
            let out_call = payload.get("call_id").and_then(Value::as_str);
            if batch.is_empty() || call_id.as_deref() != out_call || call_id.is_none() {
                continue;
            }
            let turn = payload
                .get("internal_chat_message_metadata_passthrough")
                .and_then(|m| m.get("turn_id"))
                .and_then(Value::as_str);
            let payload_val = Value::Object(payload.clone());
            let urls = image_urls(&payload_val);
            if urls.len() != batch.len() || !batch.iter().all(|key| Some(key.0.as_str()) == turn) {
                continue;
            }
            let digest: [u8; 32] = Sha256::digest(&line).into();
            for (idx, key) in batch.into_iter().enumerate() {
                offsets.insert(key, (position, digest, idx));
            }
        }
    }
    offsets
}

pub(crate) fn open_recording(home: &Path, thread: &Value) -> Option<File> {
    let tid = thread.get("id").and_then(Value::as_str)?;
    let filename = thread.get("path").and_then(Value::as_str)?;
    if filename.is_empty() || !tid_re().is_match(tid) {
        return None;
    }
    let home_canon = fs::canonicalize(home).ok()?;
    let path = fs::canonicalize(filename).ok()?;
    let name = path.file_name()?.to_str()?;
    if !name.starts_with("rollout-") || !name.ends_with(&format!("-{tid}.jsonl")) {
        return None;
    }
    if !path.starts_with(home_canon.join("sessions"))
        && !path.starts_with(home_canon.join("archived_sessions"))
    {
        return None;
    }
    let cpath = CString::new(path.as_os_str().as_bytes()).ok()?;
    let fd = unsafe {
        libc::open(
            cpath.as_ptr(),
            libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_CLOEXEC,
        )
    };
    if fd < 0 {
        return None;
    }
    Some(unsafe { File::from_raw_fd(fd) })
}

pub(super) fn read_recorded_image(
    codex_home: &Path,
    thread: &Value,
    turn_id: &str,
    item_id: &str,
    original: &str,
) -> Vec<u8> {
    let Some(tid) = thread.get("id").and_then(Value::as_str) else {
        return Vec::new();
    };
    let Some(mut file) = open_recording(codex_home, thread) else {
        return Vec::new();
    };
    let Ok(info) = file.metadata() else {
        return Vec::new();
    };
    if !info.file_type().is_file() {
        return Vec::new();
    }
    let sig: Sig = (
        tid.to_string(),
        info.dev(),
        info.ino(),
        info.size(),
        info.mtime(),
        info.mtime_nsec(),
    );
    let key = (
        turn_id.to_string(),
        item_id.to_string(),
        original.to_string(),
    );

    let entry = {
        let mut guard = cache().lock().unwrap();
        if let Some(pos) = guard.iter().position(|(s, _)| s == &sig) {
            let item = guard.remove(pos).unwrap();
            let found = item.1.get(&key).copied();
            guard.push_back(item);
            found
        } else {
            let index = build_index(&mut file, info.size(), tid);
            let found = index.get(&key).copied();
            guard.push_back((sig, index));
            while guard.len() > MAX_CACHED_SESSIONS {
                guard.pop_front();
            }
            found
        }
    };

    let Some((offset, digest, idx)) = entry else {
        return Vec::new();
    };
    if file.seek(SeekFrom::Start(offset)).is_err() {
        return Vec::new();
    }
    let Some(line) = read_bounded_line(&mut file, MAX_LINE) else {
        return Vec::new();
    };
    let actual: [u8; 32] = Sha256::digest(&line).into();
    if actual != digest {
        return Vec::new();
    }
    let Ok(record) = serde_json::from_slice::<Value>(&line) else {
        return Vec::new();
    };
    let Some(payload) = record.get("payload") else {
        return Vec::new();
    };
    let urls = image_urls(payload);
    let Some(url) = urls.get(idx).copied() else {
        return Vec::new();
    };
    if !url.starts_with("data:image/") {
        return Vec::new();
    }
    let data = inline_image(url);
    if data.len() <= FILE_LIMIT && image_type(&data).is_some() {
        data
    } else {
        Vec::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use base64::{Engine, engine::general_purpose::STANDARD};
    use serde_json::json;
    use std::io::Write;

    fn batch(turn: &str, call: &str, ids: &[&str], images: &[&[u8]]) -> String {
        let mut s = String::new();
        let row = |kind: &str, payload: Value| -> String {
            format!("{}\n", json!({"type": kind, "payload": payload}))
        };
        s.push_str(&row(
            "response_item",
            json!({"type": "custom_tool_call", "name": "exec", "call_id": "one"}),
        ));
        for id in ids {
            s.push_str(&row(
                "event_msg",
                json!({
                    "type": "item_completed",
                    "thread_id": "demo",
                    "turn_id": "turn",
                    "item": {"type": "ImageView", "id": id, "path": "file:///tmp/same%20name.png"}
                }),
            ));
        }
        let mut output = vec![json!({"type": "input_text", "text": "unrelated"})];
        for img in images {
            let mut bytes = b"\x89PNG\r\n\x1a\n".to_vec();
            bytes.extend_from_slice(img);
            output.push(json!({
                "type": "input_image",
                "image_url": format!("data:image/png;base64,{}", STANDARD.encode(bytes)),
            }));
        }
        s.push_str(&row(
            "response_item",
            json!({
                "type": "custom_tool_call_output",
                "call_id": call,
                "internal_chat_message_metadata_passthrough": {"turn_id": turn},
                "output": output,
            }),
        ));
        s
    }

    #[test]
    fn recovers_reused_names_and_appends() {
        let tmp = tempfile::tempdir().unwrap();
        let home = tmp.path();
        let file = home.join("sessions/2027/01/01/rollout-date-demo.jsonl");
        fs::create_dir_all(file.parent().unwrap()).unwrap();
        let header = "{\"type\":\"session_meta\",\"payload\":{\"id\":\"demo\"}}\n";
        fs::write(
            &file,
            format!(
                "{header}{}",
                batch("turn", "one", &["a", "b"], &[b"first", b"second"])
            ),
        )
        .unwrap();
        let meta = json!({"id": "demo", "path": file.to_str().unwrap()});
        assert_eq!(
            read_recorded_image(home, &meta, "turn", "a", "/tmp/same name.png"),
            b"\x89PNG\r\n\x1a\nfirst"
        );
        assert_eq!(
            read_recorded_image(home, &meta, "turn", "b", "/tmp/same name.png"),
            b"\x89PNG\r\n\x1a\nsecond"
        );
        let mut f = fs::OpenOptions::new().append(true).open(&file).unwrap();
        f.write_all(batch("turn", "one", &["c"], &[b"third"]).as_bytes())
            .unwrap();
        assert_eq!(
            read_recorded_image(home, &meta, "turn", "c", "/tmp/same name.png"),
            b"\x89PNG\r\n\x1a\nthird"
        );
        assert_eq!(
            read_recorded_image(home, &meta, "turn", "a", "/tmp/same name.png"),
            b"\x89PNG\r\n\x1a\nfirst"
        );
    }

    #[test]
    fn fails_closed_for_mismatches_and_external_paths() {
        let tmp = tempfile::tempdir().unwrap();
        let home = tmp.path();
        let file = home.join("sessions/2027/01/01/rollout-date-demo.jsonl");
        fs::create_dir_all(file.parent().unwrap()).unwrap();
        let header = "{\"type\":\"session_meta\",\"payload\":{\"id\":\"demo\"}}\n";
        let meta = json!({"id": "demo", "path": file.to_str().unwrap()});
        for bad in [
            batch("turn", "wrong", &["a", "b"], &[b"first", b"second"]),
            batch("wrong", "one", &["a", "b"], &[b"first", b"second"]),
            batch("turn", "one", &["a", "b"], &[b"only_one"]),
            batch("turn", "one", &["a", "b"], &[b"first", b"second"])
                .replace("\"thread_id\":\"demo\"", "\"thread_id\":\"other\""),
            batch("turn", "one", &["a", "b"], &[b"first", b"second"])
                .replace("input_image", "input_text"),
        ] {
            fs::write(&file, format!("{header}{bad}")).unwrap();
            assert!(read_recorded_image(home, &meta, "turn", "a", "/tmp/same name.png").is_empty());
        }
        let outside = home.join(file.file_name().unwrap());
        fs::write(
            &outside,
            format!("{header}{}", batch("turn", "one", &["a"], &[b"x"])),
        )
        .unwrap();
        fs::remove_file(&file).unwrap();
        std::os::unix::fs::symlink(&outside, &file).unwrap();
        assert!(read_recorded_image(home, &meta, "turn", "a", "/tmp/same name.png").is_empty());
        let bad_meta = json!({"id": "demo", "path": outside.to_str().unwrap()});
        assert!(read_recorded_image(home, &bad_meta, "turn", "a", "/tmp/same name.png").is_empty());
    }
}
