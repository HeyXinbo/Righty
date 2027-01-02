fn main() {
    // include_dir! embeds the shared mobile UI from outside this crate.
    println!("cargo:rerun-if-changed=../web");
}
