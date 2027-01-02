use std::{env, process::Command};

fn main() {
    println!("cargo:rustc-check-cfg=cfg(mobile_bundle)");
    println!("cargo:rerun-if-changed=build.rs");
    if env::var("CARGO_CFG_TARGET_OS").unwrap() != "macos"
        || env::var("PROFILE").unwrap() != "release"
    {
        return;
    }
    assert_eq!(
        env::var("HOST"),
        env::var("TARGET"),
        "Build on the target Mac architecture"
    );
    println!("cargo:rerun-if-env-changed=RIGHTY_BRIDGE_BACKEND");
    for path in [
        "src/mobile/bridge-rs/Cargo.toml",
        "src/mobile/bridge-rs/Cargo.lock",
        "src/mobile/bridge-rs/src",
        "scripts/macos/bundle.sh",
        "src/mobile/brand/mark.svg",
        "src/mobile/macos",
        "src/mobile/pyproject.toml",
        "src/mobile/uv.lock",
        "src/mobile/righty_mobile",
    ] {
        println!("cargo:rerun-if-changed={path}");
    }
    let result = Command::new("bash")
        .arg("scripts/macos/bundle.sh")
        .arg(env::var_os("OUT_DIR").unwrap())
        .arg(env!("CARGO_PKG_VERSION"))
        .status()
        .expect("build mobile bundle");
    assert!(result.success(), "Failed to bundle Righty Mobile");
    println!("cargo:rustc-cfg=mobile_bundle");
}
