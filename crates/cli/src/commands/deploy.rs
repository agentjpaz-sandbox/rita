//! `rita deploy <single|k3s> --target <name>`: rita deploying itself through an infra provider.
//!
//! The command decides nothing about permission and runs no cluster tool itself. It finds the
//! enabled `infra` plugin whose config names the target, then invokes that plugin's contract verbs
//! in order: `plan`, `apply` with the plan's hash, `verify`. Every step is an audited invoke; a
//! write on a target that needs a grant comes back as an ask (exit 3) until the operator approves.

use crate::app;
use clap::{Arg, ArgAction, ArgMatches, Command};
use serde_json::{json, Value};
use std::path::PathBuf;
use std::time::Duration;

pub fn command() -> Command {
    Command::new("deploy")
        .about("Deploy rita itself to a target through its infra provider (plan, apply, verify)")
        .arg(Arg::new("mode").required(true).value_parser(["single", "k3s"]).help("Which deploy/ layout to apply"))
        .arg(Arg::new("target").long("target").required(true).help("A target named in the profile under [config.<provider>.targets]"))
        .arg(Arg::new("plan").long("plan").action(ArgAction::SetTrue).help("Stop after the plan: change nothing"))
        .arg(Arg::new("dir").long("dir").help("The directory to apply (default: deploy/k3s/overlays/local or deploy/single)"))
        .arg(Arg::new("session").long("session").default_value("cli"))
}

pub fn run(m: &ArgMatches) -> i32 {
    let get = |k: &str| m.get_one::<String>(k).cloned().unwrap_or_default();
    let (mode, target, session) = (get("mode"), get("target"), get("session"));
    let home = app::home();
    let dir = match m.get_one::<String>("dir") {
        Some(d) => PathBuf::from(d),
        None => match &home.root {
            Some(root) => root.join(if mode == "k3s" { "deploy/k3s/overlays/local" } else { "deploy/single" }),
            None => return app::fail("the deploy/ directory was not found. Fix: pass --dir, or set RITA_ROOT to the checkout."),
        },
    };
    let dir = dir.canonicalize().unwrap_or(dir);
    let engine = match app::engine(home.clone(), true, "cli") {
        Ok(e) => e,
        Err(e) => return app::fail(e),
    };
    let loaded = engine.loaded();
    let provider = loaded.plugins.iter().find(|p| p.manifest.has_kind("infra") && p.config["targets"][&target].is_object());
    let Some(provider) = provider.map(|p| p.manifest.name.clone()) else {
        return app::fail(format!(
            "no enabled infra plugin has a target named {target:?}. Fix: add [config.<provider>.targets.{target}] to the profile \
             (kind, tags and the provider's settings) and enable that provider."
        ));
    };
    let call = |action: &str, mut args: Value| -> Value {
        args["target"] = json!(target);
        args["mode"] = json!(mode);
        let request = json!({"op": "invoke", "plugin": provider, "action": action, "args": args, "session": session});
        let out = match app::ask_daemon(&home, &request, Duration::from_secs(3600)) {
            Some(reply) => reply["invoke"].clone(),
            None => engine.invoke(&provider, action, request["args"].clone(), &session),
        };
        let line = match out["result"]["summary"].as_str() {
            Some(summary) => format!("{} ({})", summary, out["result"]["state"].as_str().unwrap_or("?")),
            None => out["error"]["message"].as_str().or(out["reason"].as_str()).unwrap_or("no answer").to_string(),
        };
        println!("{provider}.{action} on {target}: {line}");
        out
    };
    // 0 done, 1 failed, 3 waiting for the operator.
    let failed = |out: &Value| -> Option<i32> {
        if out["ok"] == true && out["result"]["state"] != "errored" {
            return None;
        }
        let text = out["error"]["message"].as_str().unwrap_or_default();
        Some(if out["decision"] == "ask" || text.contains("grant_required") { 3 } else { 1 })
    };
    let code = (|| {
        let plan = call("plan", json!({"dir": dir}));
        if let Some(code) = failed(&plan) {
            return code;
        }
        let data = &plan["result"]["data"];
        println!("plan_hash: {}", data["plan_hash"].as_str().unwrap_or_default());
        if let Some(flags) = data["flags"].as_array().filter(|f| !f.is_empty()) {
            println!("flags: {}", flags.iter().filter_map(Value::as_str).collect::<Vec<_>>().join(", "));
        }
        if let Some(diff) = data["diff"].as_str().filter(|d| !d.trim().is_empty()) {
            println!("{}", diff.trim_end());
        }
        if m.get_flag("plan") {
            return 0;
        }
        if plan["result"]["state"] != "clean" {
            let apply = call("apply", json!({"dir": dir, "plan_hash": data["plan_hash"]}));
            if let Some(code) = failed(&apply) {
                return code;
            }
        }
        failed(&call("verify", json!({}))).unwrap_or(0)
    })();
    engine.flush();
    engine.shutdown();
    code
}
