//! The built-in tier: plugins compiled into the binary and called directly.
//!
//! This crate has no plugin code of its own. `build.rs` scans `plugins/*/plugin.toml`; every
//! plugin that declares `tier = "builtin"` has its `src/lib.rs` compiled in here as a module, and
//! its tests run with `cargo test -p rita-builtins`. Rules for a built-in plugin's source:
//!
//! - export `pub fn plugin() -> impl rita_sdk::Plugin` (or `adapter()` for an adapter),
//! - use only `rita_sdk`, `serde_json`, `regex`, `sha2` and `std`,
//! - refer to your own items with `self::` or `super::`, never `crate::`.

/// A built-in plugin with its manifest text. The binary turns these into `rita_core::Builtin`.
pub struct Builtin {
    pub name: &'static str,
    pub manifest: &'static str,
    pub plugin: std::sync::Arc<dyn rita_sdk::Plugin>,
}

include!(concat!(env!("OUT_DIR"), "/registry.rs"));

#[cfg(test)]
mod tests {
    #[test]
    fn registry_names_match_their_manifests() {
        for b in super::plugins() {
            assert_eq!(b.plugin.name(), b.name);
            assert!(b.manifest.contains(&format!("name = \"{}\"", b.name)), "{}", b.name);
        }
    }
}
