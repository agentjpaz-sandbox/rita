//! Registers every file in `src/commands/` as a subcommand. Add a subcommand by adding a file that
//! exports `pub fn command() -> clap::Command` and `pub fn run(m: &clap::ArgMatches) -> i32`.
use std::{env, fs, path::Path};

fn main() {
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
