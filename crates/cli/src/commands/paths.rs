//! `rita paths`: where this rita finds its root, Python SDK, profiles and plugins. For add-ons and
//! their CI, so they ask the installed rita instead of assuming a checkout.

use crate::app;
use clap::{Arg, ArgMatches, Command};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};

const KEYS: [&str; 6] = ["root", "sdk-python", "config", "state", "profiles", "plugins"];

pub fn command() -> Command {
    Command::new("paths")
        .about("Where this rita finds its root, Python SDK, profiles and plugins (for add-ons and their CI)")
        .arg(Arg::new("key").value_parser(KEYS).help("One value (a list prints one directory per line); none prints all as JSON"))
}

pub fn run(m: &ArgMatches) -> i32 {
    let home = app::home();
    let s = |p: &Path| p.display().to_string();
    let list = |v: Vec<PathBuf>| v.iter().map(|p| s(p)).collect::<Vec<_>>();
    let all = json!({
        "root": home.root.as_deref().map(s),
        "sdk-python": home.sdk_python().as_deref().map(s),
        "config": s(&home.config),
        "state": s(&home.state),
        "profiles": list(home.profile_dirs()),
        "plugins": list(home.plugin_dirs()),
    });
    let Some(key) = m.get_one::<String>("key") else {
        println!("{}", serde_json::to_string_pretty(&all).unwrap_or_default());
        return 0;
    };
    match &all[key.as_str()] {
        Value::Array(dirs) => dirs.iter().filter_map(Value::as_str).for_each(|d| println!("{d}")),
        Value::String(v) => println!("{v}"),
        _ => {
            eprintln!(
                "rita paths: no {key} found. Fix: run a released rita (bin/rita beside share/rita), or set RITA_ROOT to a checkout."
            );
            return 1;
        }
    }
    0
}
