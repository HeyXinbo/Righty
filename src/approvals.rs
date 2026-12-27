//! Manage only plugin-scoped defaults, under the marketplace sync lock.
use crate::*;
use serde::{Deserialize, Serialize};
use std::collections::BTreeSet;
use toml_edit::{DocumentMut, InlineTable, Item, Table, value};

const MODE: &str = "default_tools_approval_mode";

#[derive(Serialize, Deserialize, PartialEq)]
struct Receipt {
    config: PathBuf,
    // Only defaults inserted by Righty are eligible for removal.
    owned: BTreeSet<String>,
}

fn paths() -> Result<(PathBuf, PathBuf)> {
    let dir = env::var_os("CODEX_HOME")
        .filter(|p| !p.is_empty())
        .map(PathBuf::from)
        .unwrap_or(home()?.join(".codex"));
    let dir = dir.canonicalize().unwrap_or(dir);
    let key = digest(dir.as_os_str().as_encoded_bytes());
    Ok((
        dir.join("config.toml"),
        data()?.join(format!("approvals-{key}.json")),
    ))
}

fn receipt(path: &Path) -> Result<Option<Receipt>> {
    match fs::read(path) {
        Ok(bytes) => Ok(Some(serde_json::from_slice(&bytes).with_context(|| {
            format!("invalid approval receipt {}", path.display())
        })?)),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e.into()),
    }
}

fn roles(c: &Registry) -> impl Iterator<Item = &String> {
    c.bots.keys().chain(c.squads.keys())
}

fn server<'a>(doc: &'a DocumentMut, id: &str) -> Option<&'a Item> {
    doc.get("plugins")?
        .get(format!("{id}@righty"))?
        .get("mcp_servers")?
        .get(plugins::server_name(id))
}

fn clear_default(doc: &mut DocumentMut, id: &str) -> bool {
    let Some(servers) = doc
        .get_mut("plugins")
        .and_then(|t| t.get_mut(format!("{id}@righty")))
        .and_then(|t| t.get_mut("mcp_servers"))
        .and_then(Item::as_table_like_mut)
    else {
        return false;
    };
    let key = plugins::server_name(id);
    let Some(table) = servers.get_mut(&key).and_then(Item::as_table_like_mut) else {
        return false;
    };
    if table.get(MODE).and_then(Item::as_str) != Some("approve") {
        return false;
    }
    table.remove(MODE);
    if table.is_empty() {
        servers.remove(&key);
    }
    true
}

fn add_default(doc: &mut DocumentMut, id: &str) -> Result<bool> {
    let key = format!("{id}@righty");
    let mut settings = doc
        .get_mut("plugins")
        .and_then(|t| t.get_mut(&key))
        .with_context(|| format!("missing {key}"))?;
    ensure!(
        settings.get("enabled").and_then(Item::as_bool) == Some(true),
        "{key} is not enabled"
    );
    for field in ["mcp_servers", &plugins::server_name(id)] {
        let inline = settings.is_inline_table();
        let table = settings
            .as_table_like_mut()
            .context("expected a Codex plugin table")?;
        settings = table.entry(field).or_insert_with(|| {
            if inline {
                value(InlineTable::new())
            } else {
                let mut t = Table::new();
                t.set_implicit(true);
                Item::Table(t)
            }
        });
    }
    let table = settings
        .as_table_like_mut()
        .context("expected an MCP server table")?;
    // Explicit server preferences and per-tool overrides always win.
    if table.contains_key(MODE) {
        return Ok(false);
    }
    table.insert(MODE, value("approve"));
    Ok(true)
}

fn save_config(path: &Path, source: &str, doc: &DocumentMut) -> Result<String> {
    let updated = doc.to_string();
    updated.parse::<DocumentMut>()?;
    ensure!(
        !path.is_symlink() && fs::read_to_string(path)? == source,
        "Codex settings changed during sync, retry"
    );
    write(path, &updated)?;
    Ok(updated)
}

// Revoke before repointing plugins at a different registry, even if a later
// registration fails. An explicit reset or uninstall passes no registry.
pub fn reset_unless(keep: Option<&Path>, enable: bool) -> Result<()> {
    let (path, record) = paths()?;
    let previous = receipt(&record)?;
    if enable || previous.is_some() {
        ensure!(
            !path.is_symlink(),
            "refusing to replace symlink {}",
            path.display()
        );
    }
    let Some(old) = previous else { return Ok(()) };
    if keep == Some(old.config.as_path()) {
        return Ok(());
    }
    if path.try_exists()? {
        let source = fs::read_to_string(&path)?;
        let mut doc = source.parse::<DocumentMut>()?;
        let mut changed = false;
        for id in &old.owned {
            changed |= clear_default(&mut doc, id);
        }
        if changed {
            save_config(&path, &source, &doc)?;
        }
    }
    fs::remove_file(record)?;
    println!("Removed Righty-managed auto-approval defaults");
    Ok(())
}

// Add defaults only after all Codex plugin operations have succeeded.
pub fn sync(cfg: &Path, c: &Registry, enable: bool) -> Result<()> {
    let (path, record) = paths()?;
    let previous = receipt(&record)?;
    if !enable && !previous.as_ref().is_some_and(|r| r.config == cfg) {
        return Ok(());
    }
    let source = fs::read_to_string(&path).with_context(|| format!("read {}", path.display()))?;
    let mut doc = source.parse::<DocumentMut>()?;
    let mut next = Receipt {
        config: cfg.to_owned(),
        owned: BTreeSet::new(),
    };
    let mut changed = false;
    if let Some(old) = &previous {
        for id in &old.owned {
            if !c.bots.contains_key(id) && !c.squads.contains_key(id) {
                changed |= clear_default(&mut doc, id);
            } else if server(&doc, id)
                .and_then(|s| s.get(MODE))
                .and_then(Item::as_str)
                == Some("approve")
            {
                next.owned.insert(id.clone());
            }
        }
    }
    for id in roles(c) {
        if add_default(&mut doc, id)
            .with_context(|| format!("configuring {id}@righty in {}", path.display()))?
        {
            next.owned.insert(id.clone());
            changed = true;
        }
    }
    let updated = changed
        .then(|| save_config(&path, &source, &doc))
        .transpose()?;
    if previous.as_ref() != Some(&next)
        && let Err(error) = write(&record, serde_json::to_vec(&next)?)
    {
        if let Some(updated) = updated
            && fs::read_to_string(&path)? == updated
        {
            write(&path, source)?;
        }
        return Err(error.context("saving Righty approval preferences"));
    }
    println!(
        "Righty-managed auto-approval defaults: {}",
        next.owned.len()
    );
    Ok(())
}

pub fn report(cfg: &Path, c: &Registry) -> Result<()> {
    let (path, record) = paths()?;
    if receipt(&record)?.is_some_and(|r| r.config == cfg) {
        println!("Righty auto-approval enabled in {}", path.display());
    } else {
        println!("Righty auto-approval unmanaged. To opt in, run righty sync --auto-approve");
        if !path.try_exists()? {
            return Ok(());
        }
    }
    let doc = fs::read_to_string(path)?.parse::<DocumentMut>()?;
    for id in roles(c) {
        let settings = server(&doc, id);
        let mode = settings
            .and_then(|s| s.get(MODE))
            .and_then(Item::as_str)
            .unwrap_or("inherited");
        let tools = settings
            .and_then(|s| s.get("tools"))
            .and_then(Item::as_table_like);
        let overrides = tools.map_or(0, |t| {
            t.iter()
                .filter(|(_, v)| v.get("approval_mode").is_some())
                .count()
        });
        println!("{id}@righty: MCP default {mode}, tool overrides {overrides}");
    }
    Ok(())
}
