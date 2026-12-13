//! `rita plugin`: scaffold, list and invoke plugins.
//!
//! `rita plugin new <kind> <name>` writes a plugin that already passes its own tests, one of which
//! is a seeded-red case that shows the plugin can say no.

use crate::app;
use clap::{Arg, ArgAction, ArgMatches, Command};
use rita_core::manifest::{Manifest, KINDS};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::time::Duration;

pub fn command() -> Command {
    Command::new("plugin")
        .about("Scaffold, list and invoke plugins")
        .subcommand_required(true)
        .arg_required_else_help(true)
        .subcommand(
            Command::new("new")
                .about("Scaffold a plugin with a manifest, a passing test and a seeded-red test")
                .arg(Arg::new("kind").required(true).help("guard, router, infra, review, gate, loop, channel, learn, ..."))
                .arg(Arg::new("name").required(true).help("Lowercase letters, digits and dashes"))
                .arg(Arg::new("lang").long("lang").default_value("python").help("python (warm or on-demand tier) or rust (built-in tier)"))
                .arg(Arg::new("dir").long("dir").value_name("DIR").help("Where plugins live (default: ./plugins, else the config directory)")),
        )
        .subcommand(Command::new("list").about("Every plugin on the search path, and whether the active profile enables it")
            .arg(Arg::new("json").long("json").action(ArgAction::SetTrue)))
        .subcommand(
            Command::new("invoke")
                .about("Run one declared action of an enabled plugin")
                .arg(Arg::new("plugin").required(true))
                .arg(Arg::new("action").required(true))
                .arg(Arg::new("args").long("args").default_value("{}").help("JSON arguments"))
                .arg(Arg::new("session").long("session").default_value("cli")),
        )
}

pub fn run(m: &ArgMatches) -> i32 {
    match m.subcommand() {
        Some(("new", sub)) => new(sub),
        Some(("list", sub)) => list(sub.get_flag("json")),
        Some(("invoke", sub)) => invoke(sub),
        _ => unreachable!("clap checks the subcommand"),
    }
}

/// `(directory, manifest or error)` for every plugin on the search path, plus the built-ins.
pub fn discover() -> Vec<(Option<PathBuf>, Result<Manifest, String>)> {
    let mut out: Vec<(Option<PathBuf>, Result<Manifest, String>)> = Vec::new();
    let mut seen: Vec<String> = Vec::new();
    for b in rita_builtins::plugins() {
        seen.push(b.name.to_string());
        out.push((None, Manifest::parse(b.manifest)));
    }
    for dir in app::home().plugin_dirs() {
        let mut entries: Vec<PathBuf> = std::fs::read_dir(&dir).into_iter().flatten().flatten().map(|e| e.path()).collect();
        entries.sort();
        for path in entries.into_iter().filter(|p| p.join("plugin.toml").is_file()) {
            let name = path.file_name().unwrap_or_default().to_string_lossy().into_owned();
            if seen.contains(&name) {
                continue;
            }
            seen.push(name);
            let text = std::fs::read_to_string(path.join("plugin.toml")).unwrap_or_default();
            out.push((Some(path), Manifest::parse(&text)));
        }
    }
    out
}

fn list(as_json: bool) -> i32 {
    let home = app::home();
    let profile = home.active_profile().and_then(|p| rita_core::profile::Profile::load(&p, &home).ok());
    let mut rows = Vec::new();
    let mut js = Vec::new();
    for (dir, manifest) in discover() {
        let at = dir.as_ref().map(|d| d.display().to_string()).unwrap_or_else(|| "(built in)".into());
        match manifest {
            Ok(m) => {
                let switch = profile
                    .as_ref()
                    .filter(|p| p.enable.contains(&m.name))
                    .map(|p| p.switch(&m.name).map(|s| s.as_str()).unwrap_or("off (no switch)"))
                    .unwrap_or("-");
                let events: Vec<&str> = m.events.iter().map(|e| e.as_str()).collect();
                let actions: Vec<&str> = m.actions.iter().map(|a| a.name.as_str()).collect();
                js.push(json!({"name": m.name, "kinds": m.kinds, "tier": m.tier.as_str(), "switch": switch, "events": events,
                               "actions": actions, "context_tokens": m.context_tokens, "dir": dir}));
                rows.push(vec![m.name.clone(), m.kinds.join(","), m.tier.as_str().into(), switch.into(), events.join(","),
                               actions.join(","), m.context_tokens.to_string(), at]);
            }
            Err(e) => {
                js.push(json!({"dir": dir, "error": e}));
                rows.push(vec!["?".into(), "-".into(), "-".into(), "invalid".into(), "-".into(), "-".into(), "-".into(), format!("{at}: {e}")]);
            }
        }
    }
    if as_json {
        println!("{}", json!(js));
    } else {
        app::table(&["PLUGIN", "KINDS", "TIER", "SWITCH", "EVENTS", "ACTIONS", "CTX_TOK", "WHERE"], &rows);
    }
    0
}

fn invoke(m: &ArgMatches) -> i32 {
    let get = |k: &str| m.get_one::<String>(k).expect("required or defaulted").clone();
    let args: Value = match serde_json::from_str(&get("args")) {
        Ok(v) => v,
        Err(e) => return app::fail(format!("--args is not JSON: {e}")),
    };
    let home = app::home();
    let request = json!({"op": "invoke", "plugin": get("plugin"), "action": get("action"), "args": args, "session": get("session")});
    let result = match app::ask_daemon(&home, &request, Duration::from_secs(3600)) {
        Some(reply) => reply["invoke"].clone(),
        None => match app::engine(home, true, "cli") {
            Ok(engine) => {
                let v = engine.invoke(&get("plugin"), &get("action"), request["args"].clone(), &get("session"));
                engine.flush();
                v
            }
            Err(e) => return app::fail(e),
        },
    };
    println!("{}", serde_json::to_string_pretty(&result).unwrap_or_default());
    if result["ok"] == true { 0 } else if result["decision"] == "ask" { 3 } else { 1 }
}

fn write(path: &Path, text: &str) -> Result<(), String> {
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir).map_err(|e| format!("{}: {e}", dir.display()))?;
    }
    std::fs::write(path, text).map_err(|e| format!("{}: {e}", path.display()))
}

fn new(m: &ArgMatches) -> i32 {
    let get = |k: &str| m.get_one::<String>(k).expect("required or defaulted").clone();
    let (kind, name, lang) = (get("kind"), get("name"), get("lang"));
    if !KINDS.contains(&kind.as_str()) {
        return app::fail(format!("unknown kind {kind:?}. Fix: use one of: {}.", KINDS.join(", ")));
    }
    if kind == "adapter" {
        return app::fail("adapters are built in (Rust). Fix: copy plugins/claude-code and see docs/plugins.md.");
    }
    if name.is_empty() || !name.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-') {
        return app::fail(format!("the name {name:?} must be lowercase letters, digits and dashes."));
    }
    if lang != "python" && lang != "rust" {
        return app::fail(format!("unknown language {lang:?}. Fix: use python or rust."));
    }
    let base = m.get_one::<String>("dir").map(PathBuf::from).unwrap_or_else(|| {
        let local = PathBuf::from("plugins");
        if local.is_dir() { local } else { app::home().config.join("plugins") }
    });
    let dir = base.join(&name);
    if dir.exists() {
        return app::fail(format!("{} already exists.", dir.display()));
    }
    let flavour = match kind.as_str() {
        "guard" | "gate" => "guard",
        "router" => "router",
        _ => "action",
    };
    let files = if lang == "python" { python(&kind, &name, flavour) } else { rust(&kind, &name, flavour) };
    for (rel, text) in files {
        if let Err(e) = write(&dir.join(rel), &text) {
            return app::fail(e);
        }
    }
    #[cfg(unix)]
    if lang == "python" {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(dir.join("main.py"), std::fs::Permissions::from_mode(0o755));
    }
    println!("created {}", dir.display());
    println!("next:");
    println!("  rita test {name}          # its tests and scenarios; all pass, and one shows it red");
    println!("  enable it in a profile: add {name:?} to [plugins] enable and set {name} = \"shadow\" under [switches]");
    0
}

fn manifest(kind: &str, name: &str, flavour: &str, run: &str) -> String {
    let (events, actions) = match flavour {
        "guard" => ("\"pre_tool\"", String::new()),
        "router" => ("\"prompt\"", String::new()),
        _ => ("\"session_start\"", "\n[actions.status]\ndescription = \"Report what this plugin sees\"\ndeadline_ms = 10000\n".to_string()),
    };
    format!(
        "[plugin]\nname = \"{name}\"\nversion = \"0.1.0\"\ndescription = \"TODO: one line on what {name} does\"\nkinds = [\"{kind}\"]\nprotocol = 1\n\n\
         [run]\n{run}\n\n[capabilities]\nevents = [{events}]\n\n[cost]\ncontext_tokens = 0\nmodel_calls = \"none\"\n{actions}"
    )
}

fn readme(kind: &str, name: &str, flavour: &str, how: &str) -> String {
    let does = match flavour {
        "guard" => "Denies a Bash command that contains the configured `deny_word` (default `forbidden-word`).",
        "router" => "Returns a `decision/v1` record for each prompt: `fast` for short prompts, `deep` for long ones.",
        _ => "Says it is loaded at session start, and offers one action, `status`.",
    };
    format!(
        "# {name}\n\nA `{kind}` plugin for rita. {does}\n\n## Events and actions\n\nSee `plugin.toml`: it declares every event this plugin \
         receives and every action it offers. The host refuses anything not declared there.\n\n## Develop\n\n```sh\nrita test {name}    \
         # unit tests and scenarios/*.json\n```\n\n{how}\n\n## Enable\n\n```toml\n[plugins]\nenable = [\"{name}\"]\n\n[switches]\n{name} = \
         \"shadow\"    # then \"enforce\"\n```\n"
    )
}

fn scenarios(name: &str, flavour: &str) -> Vec<(String, String)> {
    let pre = |cmd: &str| json!({"tool_name": "Bash", "tool_input": {"command": cmd}});
    let (pass, red) = match flavour {
        "guard" => (
            json!({"name": "an ordinary command passes", "event": "pre_tool", "input": pre("ls -la"), "expect": {"decision": "allow"}}),
            json!({"name": "seeded red: the forbidden word is denied", "event": "pre_tool", "input": pre("echo forbidden-word"),
                   "expect": {"decision": "deny", "rule": format!("{name}-word"), "reason_contains": "Fix:"}}),
        ),
        "router" => (
            json!({"name": "a short prompt routes to fast", "event": "prompt", "input": {"prompt": "rename a variable"},
                   "expect": {"decision": "allow", "route": "fast"}}),
            json!({"name": "seeded red: a long prompt does not route to fast", "event": "prompt",
                   "input": {"prompt": "x ".repeat(300)}, "expect": {"decision": "allow", "route": "deep"}}),
        ),
        _ => (
            json!({"name": "says it is loaded", "event": "session_start", "input": {}, "expect": {"decision": "allow", "context_contains": name}}),
            json!({"name": "seeded red: status refuses an unknown target", "invoke": "status", "args": {"target": "nowhere"},
                   "expect": {"ok": false, "error_contains": "unknown target"}}),
        ),
    };
    let pretty = |v: &Value| serde_json::to_string_pretty(v).unwrap_or_default() + "\n";
    vec![("scenarios/pass.json".into(), pretty(&pass)), ("scenarios/red.json".into(), pretty(&red))]
}

fn python(kind: &str, name: &str, flavour: &str) -> Vec<(String, String)> {
    let tier = if flavour == "action" { "on_demand" } else { "warm" };
    let run = format!("tier = \"{tier}\"\ncommand = [\"python3\", \"main.py\"]\ntransport = \"stdio\"\ndeadline_ms = 250");
    let (body, tests) = match flavour {
        "guard" => (
            format!(
                "@rita.on(\"pre_tool\")\ndef check(event):\n    word = rita.api.config(\"deny_word\") or \"forbidden-word\"\n    if word in event.command:\n        \
                 return rita.deny(\n            f\"The command contains {{word!r}}.\",\n            rule=\"{name}-word\",\n            fix=\"Remove it and run the command again.\",\n        )\n    return None\n"
            ),
            format!(
                "    def test_allows_an_ordinary_command(self):\n        self.assertEqual(rita.simulate(\"pre_tool\", bash(\"ls -la\")), {{}})\n\n    \
                 def test_seeded_red_denies_the_forbidden_word(self):\n        out = rita.simulate(\"pre_tool\", bash(\"echo forbidden-word\"))\n        \
                 self.assertEqual(out[\"decision\"], \"deny\")\n        self.assertEqual(out[\"rule\"], \"{name}-word\")\n\n    \
                 def test_reads_the_word_from_config(self):\n        out = rita.simulate(\"pre_tool\", bash(\"say zebra\"), config={{\"deny_word\": \"zebra\"}})\n        \
                 self.assertEqual(out[\"decision\"], \"deny\")\n"
            ),
        ),
        "router" => (
            "@rita.on(\"prompt\")\ndef decide(event):\n    words = len(event.prompt.split())\n    if words > 200:\n        \
             return rita.route(\"deep\", kind=\"build\", reason=\"rule: long prompt\", confidence=0.6, layer=\"rule\", alternatives=[\"fast\"])\n    \
             return rita.route(\"fast\", kind=\"build\", reason=\"rule: short prompt\", confidence=0.75, layer=\"rule\", alternatives=[\"deep\"])\n"
                .to_string(),
            "    def test_short_prompt_routes_to_fast(self):\n        out = rita.simulate(\"prompt\", {\"prompt\": \"rename a variable\"})\n        \
             self.assertEqual(out[\"route\"][\"route\"], \"fast\")\n        self.assertEqual(out[\"route\"][\"v\"], 1)\n\n    \
             def test_seeded_red_long_prompt_does_not_route_to_fast(self):\n        out = rita.simulate(\"prompt\", {\"prompt\": \"x \" * 300})\n        \
             self.assertEqual(out[\"route\"][\"route\"], \"deep\")\n"
                .to_string(),
        ),
        _ => (
            format!(
                "TARGETS = (\"dev\",)\n\n\n@rita.on(\"session_start\")\ndef hello(event):\n    return rita.context(\"{name} is loaded.\")\n\n\n\
                 @rita.action(\"status\")\ndef status(args):\n    target = args.get(\"target\", \"dev\")\n    if target not in TARGETS:\n        \
                 raise rita.ActionError(\"unknown_target\", f\"unknown target {{target!r}}; known: {{', '.join(TARGETS)}}\")\n    \
                 return {{\"target\": target, \"state\": \"ok\"}}\n"
            ),
            format!(
                "    def test_says_it_is_loaded(self):\n        self.assertIn(\"{name}\", rita.simulate(\"session_start\", {{}})[\"context\"])\n\n    \
                 def test_status_reports_a_known_target(self):\n        self.assertEqual(rita.simulate_invoke(\"status\", {{\"target\": \"dev\"}})[\"result\"][\"state\"], \"ok\")\n\n    \
                 def test_seeded_red_status_refuses_an_unknown_target(self):\n        out = rita.simulate_invoke(\"status\", {{\"target\": \"nowhere\"}})\n        \
                 self.assertEqual(out[\"error\"][\"code\"], \"unknown_target\")\n"
            ),
        ),
    };
    let main = format!(
        "#!/usr/bin/env python3\n\"\"\"{name}: a {kind} plugin for rita. See README.md.\"\"\"\nimport rita_sdk as rita\n\n\n{body}\n\nif __name__ == \"__main__\":\n    rita.run()\n"
    );
    let test = format!(
        "\"\"\"Tests for {name}. Run with `rita test {name}`.\"\"\"\nimport importlib.util\nimport pathlib\nimport unittest\n\nimport rita_sdk as rita\n\n\
         HERE = pathlib.Path(__file__).resolve().parent.parent\nspec = importlib.util.spec_from_file_location(\"plugin_main\", HERE / \"main.py\")\n\
         spec.loader.exec_module(importlib.util.module_from_spec(spec))\n\n\ndef bash(command):\n    return {{\"tool_name\": \"Bash\", \"tool_input\": {{\"command\": command}}}}\n\n\n\
         class PluginTest(unittest.TestCase):\n{tests}\n\nif __name__ == \"__main__\":\n    unittest.main()\n"
    );
    let how = "Handlers are plain functions: `rita.simulate(event, input)` calls them with no daemon and no agent.";
    let mut files = vec![
        ("plugin.toml".to_string(), manifest(kind, name, flavour, &run)),
        ("main.py".to_string(), main),
        ("tests/test_plugin.py".to_string(), test),
        ("README.md".to_string(), readme(kind, name, flavour, how)),
    ];
    files.extend(scenarios(name, flavour));
    files
}

fn rust(kind: &str, name: &str, flavour: &str) -> Vec<(String, String)> {
    let (body, tests) = match flavour {
        "guard" => (
            format!(
                "    p.on(EventKind::PreTool, |req, api| {{\n        let configured = api.config(\"deny_word\");\n        let word = configured.as_str().unwrap_or(\"forbidden-word\");\n        \
                 if req.command().contains(word) {{\n            return Reply::deny(format!(\"The command contains {{word:?}}.\"))\n                .rule(\"{name}-word\")\n                \
                 .fix(\"Remove it and run the command again.\");\n        }}\n        Reply::none()\n    }});\n"
            ),
            format!(
                "    fn bash(cmd: &str) -> serde_json::Value {{\n        json!({{\"tool_name\": \"Bash\", \"tool_input\": {{\"command\": cmd}}}})\n    }}\n\n    \
                 #[test]\n    fn allows_an_ordinary_command() {{\n        assert!(simulate(&plugin(), EventKind::PreTool, bash(\"ls -la\")).is_none());\n    }}\n\n    \
                 /// Seeded red: the guard is seen denying.\n    #[test]\n    fn denies_the_forbidden_word() {{\n        let r = simulate(&plugin(), EventKind::PreTool, bash(\"echo forbidden-word\"));\n        \
                 assert_eq!(r.rule.as_deref(), Some(\"{name}-word\"));\n    }}\n"
            ),
        ),
        "router" => (
            "    p.on(EventKind::Prompt, |req, _api| {\n        if req.prompt().split_whitespace().count() > 200 {\n            \
             return Reply::route(rita_sdk::decision_v1(\"deep\", \"build\", \"rule: long prompt\", 0.6, \"rule\"));\n        }\n        \
             Reply::route(rita_sdk::decision_v1(\"fast\", \"build\", \"rule: short prompt\", 0.75, \"rule\"))\n    });\n"
                .to_string(),
            "    #[test]\n    fn short_prompt_routes_to_fast() {\n        let r = simulate(&plugin(), EventKind::Prompt, json!({\"prompt\": \"rename a variable\"}));\n        \
             assert_eq!(r.route.unwrap()[\"route\"], \"fast\");\n    }\n\n    /// Seeded red: a long prompt does not get the cheap route.\n    #[test]\n    \
             fn long_prompt_does_not_route_to_fast() {\n        let r = simulate(&plugin(), EventKind::Prompt, json!({\"prompt\": \"x \".repeat(300)}));\n        \
             assert_eq!(r.route.unwrap()[\"route\"], \"deep\");\n    }\n"
                .to_string(),
        ),
        _ => (
            format!(
                "    p.on(EventKind::SessionStart, |_req, _api| Reply::context(\"{name} is loaded.\"));\n    p.action(\"status\", |args, _api| match args[\"target\"].as_str().unwrap_or(\"dev\") {{\n        \
                 \"dev\" => Ok(json!({{\"target\": \"dev\", \"state\": \"ok\"}})),\n        other => Err(rita_sdk::ErrorBody {{ code: \"unknown_target\".into(), message: format!(\"unknown target {{other:?}}\") }}),\n    }});\n"
            ),
            format!(
                "    #[test]\n    fn says_it_is_loaded() {{\n        let r = simulate(&plugin(), EventKind::SessionStart, json!({{}}));\n        assert!(r.context.unwrap().contains(\"{name}\"));\n    }}\n\n    \
                 /// Seeded red: status refuses a target it does not know.\n    #[test]\n    fn status_refuses_an_unknown_target() {{\n        \
                 assert!(rita_sdk::simulate_invoke(&plugin(), \"status\", json!({{\"target\": \"dev\"}})).is_ok());\n        \
                 let err = rita_sdk::simulate_invoke(&plugin(), \"status\", json!({{\"target\": \"nowhere\"}})).unwrap_err();\n        assert_eq!(err.code, \"unknown_target\");\n    }}\n"
            ),
        ),
    };
    let json_import = if flavour == "action" { "use serde_json::json;\n" } else { "" };
    let test_json = if flavour == "action" { "" } else { "    use serde_json::json;\n" };
    let lib = format!(
        "//! {name}: a {kind} plugin for rita, compiled into the binary (built-in tier). See README.md.\n//!\n//! Built-in rules: export `plugin()`, use only `rita_sdk`, `serde_json`, `regex`, `sha2` and `std`,\n\
         //! and refer to your own items with `self::` or `super::`, never `crate::`.\n\nuse rita_sdk::{{EventKind, Handlers, Reply}};\n{json_import}\npub fn plugin() -> Handlers {{\n    \
         let mut p = Handlers::new(\"{name}\");\n{body}    p\n}}\n\n#[cfg(test)]\nmod tests {{\n    use super::*;\n    use rita_sdk::simulate;\n{test_json}\n{tests}}}\n"
    );
    let module = name.replace('-', "_");
    let how = format!(
        "This is a built-in plugin: `crates/builtins` compiles `src/lib.rs` into the `rita` binary, so rebuild after an edit \
         (`cargo build --release`). Its unit tests run with `cargo test -p rita-builtins {module}::`."
    );
    let mut files = vec![
        ("plugin.toml".to_string(), manifest(kind, name, flavour, "tier = \"builtin\"")),
        ("src/lib.rs".to_string(), lib),
        ("README.md".to_string(), readme(kind, name, flavour, &how)),
    ];
    files.extend(scenarios(name, flavour));
    files
}
