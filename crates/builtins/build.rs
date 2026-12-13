//! Finds every plugin under `plugins/` whose `plugin.toml` says `tier = "builtin"` and compiles its
//! `src/lib.rs` into this crate as a module. A plugin of kind `adapter` must export
//! `pub fn adapter() -> impl rita_sdk::Adapter`; any other must export
//! `pub fn plugin() -> impl rita_sdk::Plugin`. Nothing else needs editing.

use std::{env, fs, path::Path};

fn main() {
    let root = Path::new(&env::var("CARGO_MANIFEST_DIR").unwrap()).join("../../plugins");
    let root = root.canonicalize().expect("plugins/ exists");
    println!("cargo:rerun-if-changed={}", root.display());
    let mut names: Vec<String> =
        fs::read_dir(&root).unwrap().flatten().map(|e| e.file_name().to_string_lossy().into_owned()).collect();
    names.sort();
    let (mut mods, mut plugins, mut adapters) = (String::new(), String::new(), String::new());
    for name in names {
        let dir = root.join(&name);
        let manifest = dir.join("plugin.toml");
        let Ok(text) = fs::read_to_string(&manifest) else { continue };
        println!("cargo:rerun-if-changed={}", manifest.display());
        let compact: String = text.chars().filter(|c| !c.is_whitespace()).collect();
        if !compact.contains("tier=\"builtin\"") {
            continue;
        }
        let lib = dir.join("src/lib.rs");
        assert!(lib.is_file(), "built-in plugin {name} has no src/lib.rs");
        println!("cargo:rerun-if-changed={}", dir.join("src").display());
        let module = name.replace('-', "_");
        mods += &format!("#[path = {:?}]\npub mod {module};\n", lib.display().to_string());
        let kinds = compact.split("kinds=[").nth(1).and_then(|k| k.split(']').next()).unwrap_or("");
        if kinds.contains("\"adapter\"") {
            adapters += &format!("        Box::new({module}::adapter()),\n");
        } else {
            plugins += &format!(
                "        Builtin {{ name: {name:?}, manifest: include_str!({:?}), plugin: std::sync::Arc::new({module}::plugin()) }},\n",
                manifest.display().to_string()
            );
        }
    }
    let out = format!(
        "{mods}\n/// Every built-in plugin, in name order.\npub fn plugins() -> Vec<Builtin> {{\n    vec![\n{plugins}    ]\n}}\n\n\
         /// Every built-in adapter, in name order.\npub fn adapters() -> Vec<Box<dyn rita_sdk::Adapter>> {{\n    vec![\n{adapters}    ]\n}}\n"
    );
    fs::write(Path::new(&env::var("OUT_DIR").unwrap()).join("registry.rs"), out).unwrap();
}
