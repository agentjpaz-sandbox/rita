//! `rita sandbox [options] -- <command>`: run a command inside the kernel sandbox (`src/sandbox.rs`).
//!
//! The headless agent runner puts this in front of a backend's command when `[switches] sandbox`
//! is `shadow` or `enforce`. It can also be run by hand. `--probe` prints what the kernel offers.

use crate::app;
use crate::sandbox::{self, Mode, Net, Spec};
use clap::{Arg, ArgAction, ArgMatches, Command};
use serde_json::json;
use std::path::PathBuf;

pub fn command() -> Command {
    let many = |name: &'static str, value: &'static str, help: &'static str| {
        Arg::new(name).long(name).value_name(value).action(ArgAction::Append).help(help)
    };
    Command::new("sandbox")
        .about("Run a command in the kernel sandbox (Landlock): no rita state, no $HOME, no TCP unless allowed")
        .arg(Arg::new("probe").long("probe").action(ArgAction::SetTrue).help("Print the kernel's Landlock ABI and exit"))
        .arg(Arg::new("mode").long("mode").value_name("enforce|shadow").default_value("enforce"))
        .arg(Arg::new("worktree").long("worktree").value_name("DIR").help("Read and write (default: the current directory)"))
        .arg(Arg::new("tmp").long("tmp").value_name("DIR").help("The private TMPDIR (default: a new one under the system tmp)"))
        .arg(many("read", "PATH", "Also allow read and execute"))
        .arg(many("write", "PATH", "Also allow read and write"))
        .arg(many("protect", "DIR", "Also never allow this directory (on top of rita's state and the operator token)"))
        .arg(Arg::new("net").long("net").value_name("none|https").default_value("none").help("TCP: none, or connect to 443 only"))
        .arg(many("env", "NAME", "Keep this environment variable (the rest is dropped but for a short base list)"))
        .arg(Arg::new("session").long("session").value_name("ID").help("The session the audit row is filed under"))
        .arg(Arg::new("argv").num_args(1..).last(true).value_name("COMMAND").help("The command, after --"))
}

pub fn run(m: &ArgMatches) -> i32 {
    if m.get_flag("probe") {
        let abi = sandbox::abi();
        println!("{}", json!({"mechanism": "landlock", "abi": abi, "enforce": abi >= sandbox::MIN_ABI, "min_abi": sandbox::MIN_ABI}));
        return 0;
    }
    let paths = |name: &str| m.get_many::<String>(name).into_iter().flatten().map(PathBuf::from).collect::<Vec<_>>();
    let mode = match m.get_one::<String>("mode").map(String::as_str) {
        Some("enforce") => Mode::Enforce,
        Some("shadow") => Mode::Shadow,
        other => return app::fail(format!("--mode {other:?}. Fix: enforce or shadow (off means: do not use rita sandbox).")),
    };
    let Some(net) = m.get_one::<String>("net").and_then(|n| Net::parse(n)) else {
        return app::fail("--net must be none or https.");
    };
    let argv: Vec<String> = m.get_many::<String>("argv").into_iter().flatten().cloned().collect();
    if argv.is_empty() {
        return app::fail("no command. Fix: rita sandbox [options] -- <command> [args...]");
    }
    let tmp = m.get_one::<String>("tmp").map(PathBuf::from).unwrap_or_else(|| {
        std::env::temp_dir().join(format!("rita-sandbox-{}-{}", std::process::id(), rita_core::util::now_ms()))
    });
    let session = m
        .get_one::<String>("session")
        .cloned()
        .or_else(|| std::env::var("RITA_AGENT_SESSION").ok().filter(|s| !s.is_empty()))
        .unwrap_or_else(|| "sandbox".into());
    sandbox::run(Spec {
        mode,
        worktree: m.get_one::<String>("worktree").map(PathBuf::from).unwrap_or_else(|| std::env::current_dir().unwrap_or_default()),
        tmp,
        read: paths("read"),
        write: paths("write"),
        protect: paths("protect"),
        net,
        env: m.get_many::<String>("env").into_iter().flatten().cloned().collect(),
        session,
        argv,
    })
}
