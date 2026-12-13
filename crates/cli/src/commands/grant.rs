//! `rita grant`: the operator's side of the grant flow.
//!
//! Listing is open. Approving, denying and revoking need a person at a terminal (stdin is a TTY and
//! no agent-session marker is set) and the operator token, which this command reads from the
//! operator's own directory and the daemon checks. An agent can never grant.

use crate::app;
use clap::{Arg, ArgMatches, Command};
use rita_core::{grants, operator, util};
use serde_json::{json, Value};
use std::io::IsTerminal;
use std::time::Duration;

pub fn command() -> Command {
    let id = || Arg::new("id").required(true);
    Command::new("grant")
        .about("List, approve, deny and revoke grants (operator terminal only)")
        .subcommand_required(true)
        .arg_required_else_help(true)
        .subcommand(
            Command::new("list")
                .about("Pending and active grants")
                .arg(Arg::new("all").long("all").action(clap::ArgAction::SetTrue).help("Include expired, denied and revoked"))
                .arg(Arg::new("json").long("json").action(clap::ArgAction::SetTrue)),
        )
        .subcommand(
            Command::new("approve")
                .about("Approve a pending request by id, or pre-approve a grant by name")
                .arg(id().help("Request id from `rita grant list`, or a grant name to pre-approve"))
                .arg(Arg::new("for").long("for").value_name("DURATION").help("For every session, for this long (30m, 2h; 8h at most)"))
                .arg(Arg::new("session").long("session").value_name("ID").help("Only for this session, until it ends")),
        )
        .subcommand(Command::new("deny").about("Refuse a pending request").arg(id()))
        .subcommand(Command::new("revoke").about("Revoke a grant by id, or `all`").arg(id()))
}

fn write(request: Value) -> i32 {
    let env = |k: &str| std::env::var(k).ok();
    if let Err(e) = grants::ensure_operator(std::io::stdin().is_terminal(), &env) {
        return app::fail(e);
    }
    let token = match operator::load_or_create() {
        Ok(t) => t,
        Err(e) => return app::fail(e),
    };
    let home = app::home();
    let mut request = request;
    request["op"] = json!("grant");
    request["token"] = json!(token);
    // The daemon checks the token; with no daemon the same check runs here.
    let result = match app::ask_daemon(&home, &request, Duration::from_secs(5)) {
        Some(reply) if reply["ok"] == true => Ok(reply["grant"].clone()),
        Some(reply) => Err(reply["error"].as_str().unwrap_or("refused").to_string()),
        None => app::open_store(&home).and_then(|store| app::grant_write(&*store, &home, &request)),
    };
    match result {
        Err(e) => app::fail(e),
        Ok(Value::Array(revoked)) => {
            println!("revoked {} grant(s).", revoked.len());
            0
        }
        Ok(g) => {
            let until = g["expires_ms"].as_i64().map(|ms| format!(" until {}", util::iso(ms))).unwrap_or_default();
            let scope = g["session"].as_str().map(|s| format!(" for session {s}")).unwrap_or_else(|| " for every session".into());
            let status = g["status"].as_str().unwrap_or_default();
            let tail = if status == "active" { format!("{scope}{until}") } else { String::new() };
            println!("grant {} ({}) is {status}{tail}.", g["id"].as_str().unwrap_or_default(), g["name"].as_str().unwrap_or_default());
            0
        }
    }
}

pub fn run(m: &ArgMatches) -> i32 {
    let (name, sub) = m.subcommand().expect("required");
    let id = || json!(sub.get_one::<String>("id").expect("required"));
    match name {
        "list" => list(sub),
        "approve" => {
            let mut request = json!({"action": "approve", "id": id()});
            if let Some(d) = sub.get_one::<String>("for") {
                match util::parse_duration_ms(d) {
                    Some(ms) => request["for_ms"] = json!(ms),
                    None => return app::fail(format!("--for {d:?} is not a duration. Fix: use 30m, 2h or 90s.")),
                }
            }
            if let Some(s) = sub.get_one::<String>("session") {
                request["session"] = json!(s);
            }
            write(request)
        }
        "deny" => write(json!({"action": "deny", "id": id()})),
        "revoke" => write(json!({"action": "revoke", "id": id()})),
        _ => unreachable!("clap checks the subcommand"),
    }
}

fn list(m: &ArgMatches) -> i32 {
    let store = match app::open_store(&app::home()) {
        Ok(s) => s,
        Err(e) => return app::fail(e),
    };
    let now = util::now_ms();
    let all = store.grant_list(None).unwrap_or_default();
    let shown: Vec<_> = all
        .iter()
        .filter(|g| m.get_flag("all") || matches!(grants::display_status(g, now), "pending" | "active"))
        .collect();
    if m.get_flag("json") {
        let rows: Vec<Value> = shown
            .iter()
            .map(|g| {
                let mut v = json!(g);
                v["status"] = json!(grants::display_status(g, now));
                v
            })
            .collect();
        println!("{}", json!(rows));
        return 0;
    }
    if shown.is_empty() {
        println!("no pending or active grants.");
        return 0;
    }
    let rows: Vec<Vec<String>> = shown
        .iter()
        .map(|g| {
            vec![
                g.id.clone(),
                g.name.clone(),
                grants::display_status(g, now).to_string(),
                g.session.clone().unwrap_or_else(|| "every session".into()),
                g.expires_ms.map(util::iso).unwrap_or_else(|| "-".into()),
                g.rule.clone(),
                g.reason.chars().take(60).collect(),
            ]
        })
        .collect();
    app::table(&["ID", "GRANT", "STATUS", "SESSION", "EXPIRES", "RULE", "REASON"], &rows);
    0
}
