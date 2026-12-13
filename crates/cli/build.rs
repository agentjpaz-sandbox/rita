//! Registers every file in `src/commands/` as a subcommand. Add a subcommand by adding a file that
//! exports `pub fn command() -> clap::Command` and `pub fn run(m: &clap::ArgMatches) -> i32`.
use std::{env, fs, path::Path, process::Command};

fn main() {
    version();
    let dir = Path::new(&env::var("CARGO_MANIFEST_DIR").unwrap()).join("src/commands");
    println!("cargo:rerun-if-changed={}", dir.display());
    let mut names: Vec<String> = fs::read_dir(&dir)
        .unwrap()
        .flatten()
        .filter_map(|e| e.file_name().to_string_lossy().strip_suffix(".rs").map(str::to_string))
        .collect();
    names.sort();
    let mut out = String::new();
    for n in &names {
        out += &format!("#[path = {:?}]\npub mod {n};\n", dir.join(format!("{n}.rs")).display().to_string());
    }
    out += "\npub type Run = fn(&clap::ArgMatches) -> i32;\n\npub fn all() -> Vec<(clap::Command, Run)> {\n    vec![\n";
    for n in &names {
        out += &format!("        ({n}::command(), {n}::run as Run),\n");
    }
    out += "    ]\n}\n";
    fs::write(Path::new(&env::var("OUT_DIR").unwrap()).join("commands.rs"), out).unwrap();
}

/// `rita --version`: the package version and, when known, the commit it was built from, so two
/// builds of one version (every beta is one) can be told apart. RITA_VERSION for `main.rs`.
fn version() {
    let manifest = env::var("CARGO_MANIFEST_DIR").unwrap();
    let repo = Path::new(&manifest).join("../..");
    println!("cargo:rerun-if-changed={}", repo.join(".git/HEAD").display());
    println!("cargo:rerun-if-env-changed=GITHUB_SHA");
    let git = Command::new("git")
        .args(["rev-parse", "--short=7", "HEAD"])
        .current_dir(&repo)
        .output()
        .ok()
        .filter(|o| o.status.success())
        .map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string());
    let commit = git.or_else(|| env::var("GITHUB_SHA").ok().map(|s| s.chars().take(7).collect()));
    let pkg = env::var("CARGO_PKG_VERSION").unwrap();
    let full = match commit.filter(|c| !c.is_empty()) {
        Some(c) => format!("{pkg} ({c})"),
        None => pkg,
    };
    println!("cargo:rustc-env=RITA_VERSION={full}");
}
