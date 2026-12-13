//! `rita hook <event>`: the thin client an agent's hook runs.
//!
//! It reads the hook payload on stdin, hands the event to the daemon over the Unix socket and
//! prints the adapter's output. If the daemon is down it evaluates core policy, the profile's
//! policy and the built-in plugins in this process, then starts the daemon for the next event.

use crate::app;
use clap::{Arg, ArgMatches, Command};
use rita_sdk::{Adapter, EventKind, HookOutput, Outcome, Request};
use serde_json::{json, Value};
use std::io::Read;
use std::time::Duration;

pub fn command() -> Command {
    Command::new("hook")
        .about("Handle one agent hook event (reads the hook's JSON on stdin)")
        .arg(Arg::new("event").required(true).help("session_start, prompt, pre_tool, post_tool, session_end or turn_end"))
        .arg(
            Arg::new("adapter")
                .long("adapter")
                .default_value("claude-code")
                .help("Which agent's hook format to speak; `raw` takes and returns rita's own JSON"),
        )
}

/// The `raw` adapter: rita's own shapes, for wrappers and agents with no hooks.
/// stdin: `{"session": "...", "input": {...}}`. stdout: the outcome. Exit 0 allow, 2 deny, 3 ask.
struct Raw;

impl Adapter for Raw {
    fn name(&self) -> &str {
        "raw"
    }

    fn to_request(&self, hook: &str, raw: &Value) -> Option<Request> {
        let event = EventKind::parse(hook)?;
        let session = raw["session"].as_str().or(raw["session_id"].as_str()).unwrap_or_default();
        let input = raw.get("input").cloned().unwrap_or_else(|| raw.clone());
        Some(Request::new(event, session, input))
    }

    fn from_outcome(&self, _hook: &str, outcome: &Outcome) -> HookOutput {
        let exit_code = match outcome.decision.as_str() {
            "deny" => 2,
            "ask" => 3,
            _ => 0,
        };
        HookOutput { stdout: json!(outcome).to_string(), stderr: String::new(), exit_code }
    }

    fn turn_end(&self, hook: &str, raw: &Value) -> Option<String> {
        let session = raw["session"].as_str().or(raw["session_id"].as_str()).unwrap_or_default();
        matches!(hook, "turn_end" | "turn-end").then(|| session.to_string())
    }
}

pub fn adapter(name: &str) -> Option<Box<dyn Adapter>> {
    if name == "raw" {
        return Some(Box::new(Raw));
    }
    rita_builtins::adapters().into_iter().find(|a| a.name() == name)
}

/// One event through the daemon, or through this process when the daemon is down.
pub fn decide(mut req: Request) -> Outcome {
    let home = app::home();
    if req.event == EventKind::SessionStart && req.input.get("env_names").is_none() {
        // Names only, never values: preflight checks them against the profile's forbidden list.
        req.input["env_names"] = json!(std::env::vars_os().map(|(k, _)| k.to_string_lossy().into_owned()).collect::<Vec<_>>());
    }
    // Who drives the agent, from this process's environment (the agent runtime's, not the model's).
    let env = |k: &str| std::env::var(k).ok().filter(|v| !v.is_empty());
    req.input["agent_kind"] = json!(crate::commands::approvals::agent_kind(&env));
    if req.event == EventKind::SessionStart && req.input.get("agent_pid").is_none() {
        // The agent's process: when it is gone, the daemon ends the session (`process_gone`).
        req.input["agent_pid"] = json!(crate::sessions::agent_pid());
    }
    if req.input.get("cwd").is_none() {
        // Where the agent works: the session tracker keeps the name of its git checkout (not the path).
        if let Ok(dir) = std::env::current_dir() {
            req.input["cwd"] = json!(dir.to_string_lossy());
        }
    }
    let timeout = Duration::from_secs(8);
    if let Some(reply) = app::ask_daemon(&home, &json!({"op": "event", "request": req}), timeout) {
        if let Ok(outcome) = serde_json::from_value::<Outcome>(reply["outcome"].clone()) {
            return outcome;
        }
    }
    // The daemon is down or did not answer: enforce here, then bring it back.
    let outcome = match app::engine(home.clone(), false, "fallback") {
        Ok(engine) => {
            let outcome = crate::sessions::Tracker::fallback().handle(&engine, req);
            engine.flush();
            outcome
        }
        Err(e) if req.event.blocking() => Outcome {
            decision: "deny".into(),
            rule: "store-unavailable".into(),
            layer: "core".into(),
            via: "fallback".into(),
            reason: format!(
                "[rita core/store-unavailable] The store cannot be opened ({e}), so nothing can be audited or allowed. \
                 Fix: the operator checks the state directory and runs `rita up`."
            ),
            ..Outcome::default()
        },
        Err(e) => Outcome { decision: "allow".into(), via: "fallback".into(), alerts: vec![e], ..Outcome::default() },
    };
    if std::env::var_os("RITA_NO_AUTOSTART").is_none() {
        let _ = app::spawn_daemon(&home);
    }
    outcome
}

pub fn run(m: &ArgMatches) -> i32 {
    let hook = m.get_one::<String>("event").expect("required");
    let name = m.get_one::<String>("adapter").expect("defaulted");
    let Some(adapter) = adapter(name) else {
        let known: Vec<String> = rita_builtins::adapters().iter().map(|a| a.name().to_string()).collect();
        return app::fail(format!("unknown adapter {name:?}. Fix: use raw or one of: {}.", known.join(", ")));
    };
    let mut text = String::new();
    let _ = std::io::stdin().read_to_string(&mut text);
    let raw: Value = match serde_json::from_str(if text.trim().is_empty() { "{}" } else { &text }) {
        Ok(v) => v,
        Err(e) => {
            // A payload that cannot be read is not a reason to let a tool call through.
            let blocked = Outcome {
                decision: "deny".into(),
                rule: "bad-hook-payload".into(),
                layer: "core".into(),
                reason: format!("[rita core/bad-hook-payload] The hook payload is not JSON ({e}). Fix: check the adapter."),
                ..Outcome::default()
            };
            let blocking = EventKind::parse(hook).is_some_and(EventKind::blocking);
            let outcome = if blocking { blocked } else { Outcome::allow() };
            return emit(&adapter.from_outcome(hook, &outcome));
        }
    };
    // A headless agent run names its rita session; the runtime's own id is not it.
    let run_session = std::env::var("RITA_AGENT_SESSION").ok().filter(|s| !s.is_empty());
    if let Some(session) = adapter.turn_end(hook, &raw) {
        // The end of a turn: recorded and settled, never answered, so the agent stops as it meant to.
        turn_end(&run_session.unwrap_or(session));
        return 0;
    }
    let Some(mut req) = adapter.to_request(hook, &raw) else {
        // A hook this adapter maps to nothing: say nothing.
        return 0;
    };
    if let Some(session) = run_session {
        req.session = session;
    }
    emit(&adapter.from_outcome(hook, &decide(req)))
}

/// The end of one turn, through the daemon or in this process when the daemon is down
/// (`sessions::Tracker::turn_end`). Nothing is printed: a turn's end has no answer.
fn turn_end(session: &str) {
    let home = app::home();
    let op = json!({"op": "turn_end", "session": session});
    if app::ask_daemon(&home, &op, Duration::from_secs(8)).is_some_and(|r| r["ok"] == true) {
        return;
    }
    if let Ok(engine) = app::engine(home.clone(), false, "fallback") {
        crate::sessions::Tracker::fallback().turn_end(&engine, session);
        engine.flush();
    }
    if std::env::var_os("RITA_NO_AUTOSTART").is_none() {
        let _ = app::spawn_daemon(&home);
    }
}

fn emit(out: &HookOutput) -> i32 {
    if !out.stdout.is_empty() {
        println!("{}", out.stdout);
    }
    if !out.stderr.is_empty() {
        eprintln!("{}", out.stderr);
    }
    out.exit_code
}
