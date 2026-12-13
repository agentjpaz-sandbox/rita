//! `rita agent`: agent definitions (`agents/<id>.toml`) and their headless runs.
//!
//! `new` scaffolds one, `test` runs its scenarios against the fake model, `validate` checks the
//! definitions, `list` shows all of them. These run the `agents` plugin's logic (`plugins/agents`)
//! directly, so they work whatever the active profile enables.
//!
//! `start` validates, bundles and registers an agent with how it is to run (backend, inputs,
//! an optional fixed interval); the daemon's supervisor (`src/runner.rs`) then runs it on its
//! triggers. `stop` takes it off and ends a run in flight. `status` and `runs` read the run
//! records from the core store; `emit` sends a named event to the agents that start on it.

use crate::app;
use crate::runner;
use clap::{Arg, ArgAction, ArgMatches, Command};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::time::Duration;

pub fn command() -> Command {
    let id = || Arg::new("id").required(true).help("The agent id (the file name without .toml)");
    let json = || Arg::new("json").long("json").action(ArgAction::SetTrue);
    let opt = |name: &'static str, value: &'static str, help: &'static str| {
        Arg::new(name).long(name).value_name(value).help(help)
    };
    Command::new("agent")
        .about("Scaffold, test, start, stop and watch agents")
        .subcommand_required(true)
        .arg_required_else_help(true)
        .subcommand(
            Command::new("new")
                .about("Scaffold a definition and a scenario stub")
                .arg(id())
                .arg(Arg::new("from").long("from").value_name("ID").help("Inherit from this agent (narrowing only)"))
                .arg(Arg::new("skill").long("skill").action(ArgAction::SetTrue).help("Also write a skill skeleton")),
        )
        .subcommand(Command::new("test").about("Run an agent's scenarios against the fake model").arg(id()).arg(json()))
        .subcommand(
            Command::new("validate")
                .about("Validate definitions (all of them when none is named)")
                .arg(Arg::new("ids").num_args(0..)),
        )
        .subcommand(
            Command::new("start")
                .about("Validate, bundle and register an agent; the daemon runs it headless on its triggers")
                .arg(id())
                .arg(opt("backend", "KIND", "fake (default), command or claude"))
                .arg(opt("every", "DURATION", "Run on this fixed interval instead of the definition's schedule"))
                .arg(opt("script", "FILE", "The fake model's script (default agents/fake/<id>.toml)"))
                .arg(
                    Arg::new("input")
                        .long("input")
                        .value_name("NAME=FILE")
                        .action(ArgAction::Append)
                        .help("An input: signals=, feedback=, infra=, feedback_format="),
                )
                .arg(
                    Arg::new("command")
                        .long("command")
                        .value_name("ARGV")
                        .num_args(1..)
                        .allow_hyphen_values(true)
                        .help("The command backend's program and arguments (last option)"),
                )
                .arg(opt("claude-bin", "PATH", "The Claude Code binary for --backend claude (default: claude)"))
                .arg(opt("model", "NAME", "The model the claude backend asks for (default: its own)"))
                .arg(opt("workdir", "DIR", "The backend's working directory and sandbox worktree (default: here)"))
                .arg(
                    Arg::new("env")
                        .long("env")
                        .value_name("NAME")
                        .action(ArgAction::Append)
                        .help("Pass this environment variable to the backend (the rest is an allowlist)"),
                )
                .arg(opt("timeout", "DURATION", "One run's time limit (default 10m)"))
                .arg(opt("backoff", "DURATION", "First retry delay after a crash, doubled each time (default 30s)")),
        )
        .subcommand(Command::new("stop").about("Stop an agent: no further runs, and a run in flight ends").arg(id()))
        .subcommand(Command::new("list").about("Every definition: valid or not, registered or not").arg(json()))
        .subcommand(Command::new("status").about("An agent's schedule, its last run and its open grant requests").arg(id()).arg(json()))
        .subcommand(
            Command::new("runs")
                .about("An agent's runs, newest first, with their findings and proposals")
                .arg(id())
                .arg(json())
                .arg(Arg::new("n").short('n').value_name("N").default_value("10").help("How many (0: all)")),
        )
        .subcommand(
            Command::new("emit")
                .about("Send a named event (e.g. alert.fired) to the running agents that start on it")
                .arg(Arg::new("event").required(true))
                .arg(opt("payload", "JSON", "The event's payload; it may name inputs (signals, feedback, infra)")),
        )
}

/// Where the definitions live: `RITA_AGENTS_PATH`, else `agents/` under the checkout root.
fn agents_dir(home: &rita_core::util::Home) -> Option<PathBuf> {
    std::env::var_os("RITA_AGENTS_PATH")
        .map(PathBuf::from)
        .or_else(|| home.root.as_ref().map(|r| r.join("agents")))
        .filter(|p| p.is_dir())
}

fn absolute(p: &str) -> String {
    let path = Path::new(p);
    let full = if path.is_absolute() { path.to_path_buf() } else { std::env::current_dir().unwrap_or_default().join(path) };
    full.to_string_lossy().into_owned()
}

fn duration(sub: &ArgMatches, name: &str) -> Result<Option<i64>, String> {
    match sub.get_one::<String>(name) {
        None => Ok(None),
        Some(s) => rita_core::util::parse_duration_ms(s)
            .map(Some)
            .ok_or_else(|| format!("--{name} {s:?} is not a duration. Fix: 2s, 10m, 1h.")),
    }
}

/// How the supervisor is to run the agent, from `start`'s options. Checked by the plugin.
fn run_config(sub: &ArgMatches, home: &rita_core::util::Home, plugin: &Path, agents: &Path) -> Result<Value, String> {
    let mut cfg = json!({"agents_dir": agents, "plugin_dir": plugin});
    if let Some(b) = sub.get_one::<String>("backend") {
        cfg["backend"] = json!(b);
    }
    for (key, name) in [("every_ms", "every"), ("timeout_ms", "timeout"), ("backoff_ms", "backoff")] {
        if let Some(ms) = duration(sub, name)? {
            cfg[key] = json!(ms);
        }
    }
    if let Some(s) = sub.get_one::<String>("script") {
        cfg["script"] = json!(absolute(s));
    }
    let mut inputs = serde_json::Map::new();
    for item in sub.get_many::<String>("input").into_iter().flatten() {
        let (k, v) = item.split_once('=').ok_or_else(|| format!("--input {item:?}: expected NAME=FILE"))?;
        inputs.insert(k.into(), json!(if k == "feedback_format" { v.to_string() } else { absolute(v) }));
    }
    cfg["inputs"] = Value::Object(inputs);
    if let Some(argv) = sub.get_many::<String>("command") {
        cfg["argv"] = json!(argv.cloned().collect::<Vec<_>>());
        cfg.as_object_mut().map(|m| m.entry("backend").or_insert(json!("command")));
    }
    if let Some(bin) = sub.get_one::<String>("claude-bin") {
        cfg["bin"] = json!(bin);
    }
    if let Some(model) = sub.get_one::<String>("model") {
        cfg["model"] = json!(model);
    }
    cfg["workdir"] = json!(absolute(sub.get_one::<String>("workdir").map(String::as_str).unwrap_or(".")));
    if let Some(names) = sub.get_many::<String>("env") {
        cfg["env"] = json!(names.cloned().collect::<Vec<_>>());
    }
    if cfg["backend"] == "claude" {
        if let Some(cc) = home.plugin_dirs().into_iter().map(|d| d.join("claude-code")).find(|d| d.join("hooks/hooks.json").is_file()) {
            cfg["claude_plugin_dir"] = json!(cc);
        }
        if let Ok(exe) = std::env::current_exe() {
            cfg["rita_bin"] = json!(exe);
        }
    }
    Ok(cfg)
}

fn wake(home: &rita_core::util::Home) -> bool {
    app::ask_daemon(home, &json!({"op": "agent", "cmd": "wake"}), Duration::from_secs(2)).is_some_and(|v| v["ok"] == true)
}

pub fn run(m: &ArgMatches) -> i32 {
    let home = app::home();
    let (name, sub) = m.subcommand().expect("subcommand required");
    match name {
        "status" => return status(&home, sub),
        "runs" => return list_runs(&home, sub),
        "emit" => return emit(&home, sub),
        _ => {}
    }
    let Some(plugin) = home.plugin_dirs().into_iter().map(|d| d.join("agents")).find(|d| d.join("plugin.toml").is_file()) else {
        return app::fail("the agents plugin was not found. Fix: run from a rita checkout, or set RITA_PLUGIN_PATH.");
    };
    let Some(agents) = agents_dir(&home) else {
        return app::fail("no agents directory. Fix: run from a rita checkout, or set RITA_AGENTS_PATH.");
    };
    let mut args: Vec<String> = vec!["-m".into(), "agentdef".into(), "--agents-dir".into(), agents.to_string_lossy().into()];
    args.extend(["--state-dir".into(), home.state.join("plugins/agents").to_string_lossy().into(), name.into()]);
    if name == "validate" {
        args.extend(sub.get_many::<String>("ids").into_iter().flatten().cloned());
    } else if let Some(id) = sub.try_get_one::<String>("id").ok().flatten() {
        args.push(id.clone());
    }
    if name == "start" {
        match run_config(sub, &home, &plugin, &agents) {
            Ok(cfg) => args.extend(["--run-config".into(), cfg.to_string()]),
            Err(e) => return app::fail(e),
        }
    }
    if let Some(from) = sub.try_get_one::<String>("from").ok().flatten() {
        args.extend(["--from".into(), from.clone()]);
    }
    for flag in ["skill", "json"] {
        if sub.try_get_one::<bool>(flag).ok().flatten() == Some(&true) {
            args.push(format!("--{flag}"));
        }
    }
    let code = match std::process::Command::new("python3")
        .args(&args)
        .current_dir(&plugin)
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .status()
    {
        Ok(status) => status.code().unwrap_or(1),
        Err(e) => return app::fail(format!("cannot run python3: {e}. Fix: install Python 3.11 or newer.")),
    };
    if code == 0 && (name == "start" || name == "stop") && !wake(&home) && name == "start" {
        println!("the daemon is not running, so nothing runs yet. Fix: `rita up`; the agent then runs on its triggers.");
    }
    code
}

fn pending_asks(store: &dyn rita_store::Store, id: &str) -> Vec<rita_store::Grant> {
    let mine = format!("agent-{id}");
    store
        .grant_list(Some("pending"))
        .unwrap_or_default()
        .into_iter()
        .filter(|g| g.session.as_deref().is_some_and(|s| s == mine || s.starts_with(&format!("{mine}-"))))
        .collect()
}

fn when(ms: &Value) -> String {
    ms.as_i64().map(rita_core::util::iso).unwrap_or_else(|| "-".into())
}

fn status(home: &rita_core::util::Home, sub: &ArgMatches) -> i32 {
    let id = sub.get_one::<String>("id").expect("required");
    let store = match app::open_store(home) {
        Ok(s) => s,
        Err(e) => return app::fail(e),
    };
    let registry = runner::read_registry(&home.state);
    let entry = registry.get(id.as_str()).cloned();
    let state = runner::state_get(&*store, id);
    let runs = runner::runs(&*store, id);
    let last = runs.last().cloned().unwrap_or(Value::Null);
    let asks: Vec<Value> = pending_asks(&*store, id)
        .into_iter()
        .map(|g| json!({"id": g.id, "name": g.name, "session": g.session, "reason": g.reason}))
        .collect();
    let started = entry.is_some();
    let report = json!({
        "id": id,
        "state": if state["running"].is_string() { "running" } else if started { "waiting" } else { "stopped" },
        "backend": entry.as_ref().map(|e| e["run"]["backend"].clone()),
        "every_ms": entry.as_ref().map(|e| e["run"]["every_ms"].clone()),
        "next_due_ms": if started { state["next_due_ms"].clone() } else { Value::Null },
        "failures": state["failures"],
        "spent_today_usd": state["spent_day"],
        "runs": runs.len(),
        "last_run": last,
        "pending_grants": asks,
    });
    if sub.get_flag("json") {
        println!("{}", serde_json::to_string_pretty(&report).unwrap_or_default());
        return 0;
    }
    println!("{id}: {}", report["state"].as_str().unwrap_or_default());
    if started {
        println!("  backend {}, next run {}", report["backend"].as_str().unwrap_or("fake"), when(&report["next_due_ms"]));
    }
    println!("  runs {}, consecutive failures {}, spent today ${:.4}", runs.len(), state["failures"].as_u64().unwrap_or(0),
        state["spent_day"].as_f64().unwrap_or(0.0));
    if !last.is_null() {
        println!(
            "  last run {} ({}): {}, {} findings, {} proposals, {} asks. {}",
            last["run"].as_str().unwrap_or_default(),
            last["started_at"].as_str().unwrap_or_default(),
            last["outcome"].as_str().unwrap_or_default(),
            last["findings"].as_array().map_or(0, Vec::len),
            last["proposals"].as_array().map_or(0, Vec::len),
            last["asks"].as_array().map_or(0, Vec::len),
            last["reason"].as_str().unwrap_or_default()
        );
    }
    for a in &asks {
        println!(
            "  waiting on the operator: grant {} ({}): `rita grant approve {}`",
            a["name"].as_str().unwrap_or_default(),
            a["id"].as_str().unwrap_or_default(),
            a["id"].as_str().unwrap_or_default()
        );
    }
    0
}

fn list_runs(home: &rita_core::util::Home, sub: &ArgMatches) -> i32 {
    let id = sub.get_one::<String>("id").expect("required");
    let n: usize = sub.get_one::<String>("n").and_then(|s| s.parse().ok()).unwrap_or(10);
    let store = match app::open_store(home) {
        Ok(s) => s,
        Err(e) => return app::fail(e),
    };
    let mut runs = runner::runs(&*store, id);
    runs.reverse();
    if n > 0 {
        runs.truncate(n);
    }
    if sub.get_flag("json") {
        println!("{}", serde_json::to_string_pretty(&runs).unwrap_or_default());
        return 0;
    }
    if runs.is_empty() {
        println!("{id}: no runs yet");
        return 0;
    }
    for r in &runs {
        println!(
            "{}  {}  {:<16} ${:.4}  {} turns  {}",
            r["run"].as_str().unwrap_or_default(),
            r["started_at"].as_str().unwrap_or_default(),
            r["outcome"].as_str().unwrap_or_default(),
            r["usd"].as_f64().unwrap_or(0.0),
            r["turns"].as_u64().unwrap_or(0),
            r["reason"].as_str().unwrap_or_default()
        );
        for f in r["findings"].as_array().into_iter().flatten() {
            let what = f["summary"].as_str().map(str::to_string).unwrap_or_else(|| {
                format!("{} on {} ({})", f["service"].as_str().unwrap_or("?"), f["target"].as_str().unwrap_or("?"),
                    f["severity"].as_str().unwrap_or("?"))
            });
            println!("    finding: {what}; evidence {}", f["evidence"]);
        }
        for p in r["proposals"].as_array().into_iter().flatten() {
            let what = p["summary"].as_str().or(p["theme"].as_str()).unwrap_or("?");
            println!("    proposal #{}: {what}; evidence {}", p["rank"], p["evidence"]);
        }
        for a in r["asks"].as_array().into_iter().flatten() {
            println!("    asked: {} (grant request {})", a["name"].as_str().unwrap_or_default(), a["grant"].as_str().unwrap_or_default());
        }
    }
    0
}

fn emit(home: &rita_core::util::Home, sub: &ArgMatches) -> i32 {
    let event = sub.get_one::<String>("event").expect("required");
    let payload: Value = match sub.get_one::<String>("payload") {
        None => json!({}),
        Some(text) => match serde_json::from_str(text) {
            Ok(v) => v,
            Err(e) => return app::fail(format!("--payload is not JSON: {e}")),
        },
    };
    let req = json!({"op": "agent", "cmd": "emit", "event": event, "payload": payload});
    match app::ask_daemon(home, &req, Duration::from_secs(5)) {
        Some(v) if v["ok"] == true => {
            let queued: Vec<&str> = v["queued"].as_array().into_iter().flatten().filter_map(Value::as_str).collect();
            if queued.is_empty() {
                println!("{event}: no started agent runs on it");
            } else {
                println!("{event}: queued for {}", queued.join(", "));
            }
            0
        }
        Some(v) => app::fail(v["error"].as_str().unwrap_or("the daemon refused the event").to_string()),
        None => app::fail("the daemon is not running. Fix: `rita up`."),
    }
}
