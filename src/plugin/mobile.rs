//! Per-user Mac companion. The release executable carries its own verified payload.
use crate::*;
use std::{ffi::CStr, os::unix::ffi::OsStrExt};

const LABEL: &str = "com.yikebocai.righty.mobile";
const APP: &str = "Righty Mobile.app";
const ARCHIVE: &[u8] = include_bytes!(concat!(env!("OUT_DIR"), "/mobile.zip"));

fn launch(args: &[&str]) -> Result<bool> {
    Ok(Command::new("/bin/launchctl")
        .args(args)
        .output()?
        .status
        .success())
}

// Installer tests and offline staging can set HOME. Never touch the real
// login session when targeting any directory other than the account home.
fn domain(home: &Path) -> Result<Option<String>> {
    let uid = unsafe { libc::getuid() };
    let mut entry = std::mem::MaybeUninit::uninit();
    let mut result = std::ptr::null_mut();
    let mut buf = vec![0; 16384];
    let account_home = unsafe {
        let err = libc::getpwuid_r(
            uid,
            entry.as_mut_ptr(),
            buf.as_mut_ptr(),
            buf.len(),
            &mut result,
        );
        ensure!(
            err == 0 && !result.is_null(),
            "cannot identify login account"
        );
        PathBuf::from(std::ffi::OsStr::from_bytes(
            CStr::from_ptr((*result).pw_dir).to_bytes(),
        ))
    };
    let name = format!("gui/{uid}");
    Ok((account_home.canonicalize()? == home && launch(&["print", &name])?).then_some(name))
}

fn unload(domain: &str) -> Result<()> {
    let job = format!("{domain}/{LABEL}");
    if launch(&["print", &job])? {
        ensure!(launch(&["bootout", &job])?, "cannot unload Righty Mobile");
    }
    Ok(())
}

fn load(domain: &str, plist: &Path) -> Result<()> {
    let path = plist.to_str().context("invalid plist path")?;
    let job = format!("{domain}/{LABEL}");
    for _ in 0..15 {
        if launch(&["bootstrap", domain, path])? {
            return Ok(());
        }
        std::thread::sleep(std::time::Duration::from_millis(200));
    }
    ensure!(launch(&["print", &job])?, "cannot start Righty Mobile");
    Ok(())
}

fn definition(home: &Path, app: &Path) -> Result<Vec<u8>> {
    let mut paths: Vec<_> = ["/usr/bin", "/bin", "/usr/sbin", "/sbin"]
        .map(PathBuf::from)
        .into();
    paths.extend(
        env::split_paths(&env::var_os("PATH").unwrap_or_default())
            .filter(|p| p.is_absolute() && (p.join("codex").is_file() || p.join("node").is_file())),
    );
    paths.extend([
        home.join(".local/bin"),
        "/opt/homebrew/bin".into(),
        "/usr/local/bin".into(),
    ]);
    let mut vars =
        json!({"HOME":home, "PATH":env::join_paths(paths)?.to_str().context("invalid PATH")?});
    if let Some(path) = env::var_os("CODEX_HOME")
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
    {
        vars["CODEX_HOME"] = json!(path);
    }
    let job = json!({
        "Label": LABEL, "RunAtLoad": true, "LimitLoadToSessionType":"Aqua",
        "KeepAlive":{"SuccessfulExit":false}, "ThrottleInterval":15,
        "ProgramArguments":[app.join("Contents/MacOS/Righty Mobile")],
        "EnvironmentVariables":vars, "WorkingDirectory": home,
    });
    let mut tmp = NamedTempFile::new()?;
    serde_json::to_writer(&mut tmp, &job)?;
    let xml = Command::new("/usr/bin/plutil")
        .args(["-convert", "xml1", "-o", "-", "--"])
        .arg(tmp.path())
        .output()?;
    ensure!(xml.status.success(), "cannot create login item");
    Ok(xml.stdout)
}

pub fn sync() -> Result<()> {
    let home = home()?;
    let exe = env::current_exe()?;
    if exe != home.join(".local/bin/righty") && !exe.components().any(|c| c.as_os_str() == "Cellar")
    {
        return Ok(());
    }
    setup()
}

pub fn setup() -> Result<()> {
    let home = home()?;
    let apps = home.join("Applications");
    let app = apps.join(APP);
    let plist = home.join(format!("Library/LaunchAgents/{LABEL}.plist"));
    let receipt = home.join(".local/state/righty-mobile/managed/installed");
    fs::create_dir_all(&apps)?;
    let guard = lockfile(&home.join(".local/state/righty-mobile/installer.lock"))?;
    guard.lock()?;
    use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
    let managed = receipt.parent().unwrap();
    ensure!(!managed.is_symlink(), "invalid mobile state directory");
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(managed)?;
    fs::set_permissions(managed, fs::Permissions::from_mode(0o700))?;
    let old = fs::read(&receipt).ok();
    ensure!(
        !app.is_symlink()
            && !plist.is_symlink()
            && (old.is_some() || (!app.exists() && !plist.exists())),
        "Righty Mobile destination already in use"
    );
    let previous = fs::read(&plist).ok();
    let xml = definition(&home, &app)?;
    let hash = digest(ARCHIVE);
    let gui = domain(&home)?;
    if old.as_deref() == Some(hash.as_bytes())
        && previous.as_deref() == Some(&xml)
        && app.join("Contents/MacOS/Righty Mobile").is_file()
        && app.join("Contents/MacOS/righty-bridge").is_file()
        && app.join("Contents/MacOS/righty-preview").is_file()
    {
        if let Some(gui) = gui
            && !launch(&["print", &format!("{gui}/{LABEL}")])?
        {
            load(&gui, &plist)?;
        }
        return Ok(());
    }
    let stage = tempfile::tempdir_in(&apps)?;
    let archive = stage.path().join("mobile.zip");
    let new = stage.path().join(APP);
    let backup = stage.path().join("previous.app");
    fs::write(&archive, ARCHIVE)?;
    ensure!(
        Command::new("/usr/bin/ditto")
            .args(["-x", "-k"])
            .arg(&archive)
            .arg(stage.path())
            .status()?
            .success(),
        "cannot extract Righty Mobile"
    );
    ensure!(
        Command::new("/usr/bin/codesign")
            .args(["--verify", "--strict", "--deep"])
            .arg(&new)
            .status()?
            .success(),
        "invalid Righty Mobile bundle"
    );
    if let Some(gui) = &gui {
        unload(gui)?;
    }
    let installed = (|| -> Result<()> {
        if app.exists() {
            fs::rename(&app, &backup)?;
        }
        fs::rename(&new, &app)?;
        write(&plist, &xml)?;
        write(&receipt, &hash)?;
        if let Some(gui) = &gui {
            load(gui, &plist)?;
        }
        Ok(())
    })();
    if let Err(err) = installed {
        if !new.exists() {
            fs::rename(&app, &new)?;
        }
        if backup.exists() {
            fs::rename(&backup, &app)?;
        }
        if let Some(old) = old {
            write(&receipt, old)?;
        } else if receipt.exists() {
            fs::remove_file(&receipt)?;
        }
        if let Some(body) = previous {
            write(&plist, body)?;
            if let Some(gui) = &gui {
                load(gui, &plist)?;
            }
        } else if plist.exists() {
            fs::remove_file(&plist)?;
        }
        return Err(err);
    }
    Ok(())
}

pub fn uninstall() -> Result<()> {
    let home = home()?;
    let root = home.join(".local/state/righty-mobile");
    let managed = root.join("managed");
    if !managed.join("installed").is_file() {
        return Ok(());
    }
    let guard = lockfile(&root.join("installer.lock"))?;
    guard.lock()?;
    if let Some(gui) = domain(&home)? {
        unload(&gui)?;
    }
    let plist = home.join(format!("Library/LaunchAgents/{LABEL}.plist"));
    if plist.exists() {
        fs::remove_file(plist)?;
    }
    let app = home.join("Applications").join(APP);
    if app.exists() {
        fs::remove_dir_all(app)?;
    }
    // Leave separately configured developer servers and allowlists untouched.
    fs::remove_dir_all(managed)?;
    Ok(())
}
