//! `rita gate`: ask before running a tool, from any wrapper. For agents that have no hooks.

use clap::{Arg, ArgMatches, Command};
use rita_sdk::{EventKind, Request};
use serde_json::json;

pub fn command() -> Command {
    Command::new("gate")
        .about("Ask whether a shell command may run (exit 0 allow, 2 deny, 3 ask)")
        .arg(Arg::new("session").long("session").default_value("gate").help("Session id for grants and audit"))
        .arg(Arg::new("command").required(true).num_args(1..).trailing_var_arg(true).help("The command line"))
}

pub fn run(m: &ArgMatches) -> i32 {
    let words: Vec<String> = m.get_many::<String>("command").expect("required").cloned().collect();
    let cwd = std::env::current_dir().unwrap_or_default();
    let input = json!({"tool_name": "Bash", "tool_input": {"command": words.join(" ")}, "cwd": cwd, "agent": "gate"});
    let session = m.get_one::<String>("session").expect("defaulted");
    let outcome = super::hook::decide(Request::new(EventKind::PreTool, session, input));
    match outcome.decision.as_str() {
        "allow" => 0,
        other => {
            eprintln!("{}", outcome.reason);
            if other == "deny" { 2 } else { 3 }
        }
    }
}
