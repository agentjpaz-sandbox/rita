//! Registers every file in `src/routes/` as a route. Add a route by adding a file that exports
//! `pub fn route(c: &crate::router::Ctx) -> Option<crate::router::Reply>`: `None` when the request
//! is not for it. Routes are tried in file-name order; the guard has already run.
//!
//! A route that is a page in the navigation says so in its own file, with one line
//! `//! nav: <order> <path> <Label>`. The navigation is built from those lines, lowest order first,
//! so adding a page edits no list.
use std::{env, fs, path::Path};

fn main() {
    let dir = Path::new(&env::var("CARGO_MANIFEST_DIR").unwrap()).join("src/routes");
    println!("cargo:rerun-if-changed={}", dir.display());
    let mut names: Vec<String> = fs::read_dir(&dir)
        .unwrap()
        .flatten()
        .filter_map(|e| e.file_name().to_string_lossy().strip_suffix(".rs").map(str::to_string))
        .collect();
    names.sort();
    let mut out = String::new();
    let mut nav: Vec<(u32, String, String)> = Vec::new();
    for n in &names {
        let file = dir.join(format!("{n}.rs"));
        println!("cargo:rerun-if-changed={}", file.display());
        out += &format!("#[path = {:?}]\npub mod {n};\n", file.display().to_string());
        let text = fs::read_to_string(&file).unwrap();
        for line in text.lines().filter_map(|l| l.trim().strip_prefix("//! nav:")) {
            let mut parts = line.split_whitespace();
            let (Some(order), Some(path), label) = (parts.next(), parts.next(), parts.collect::<Vec<_>>().join(" "))
            else {
                panic!("{}: a nav line is `//! nav: <order> <path> <Label>`", file.display());
            };
            let order = order.parse().unwrap_or_else(|_| panic!("{}: the nav order must be a number", file.display()));
            assert!(
                path.starts_with('/') && !label.is_empty(),
                "{}: the nav line needs a path and a label",
                file.display()
            );
            nav.push((order, path.to_string(), label));
        }
    }
    nav.sort();
    out += "\npub fn all() -> Vec<crate::router::Route> {\n    vec![\n";
    for n in &names {
        out += &format!("        {n}::route as crate::router::Route,\n");
    }
    out += "    ]\n}\n";
    out += "\n/// The pages in the navigation, from each route file's `//! nav:` line.\npub const NAV: &[(&str, &str)] = &[\n";
    for (_, path, label) in &nav {
        out += &format!("    ({path:?}, {label:?}),\n");
    }
    out += "];\n";
    fs::write(Path::new(&env::var("OUT_DIR").unwrap()).join("routes.rs"), out).unwrap();
}
