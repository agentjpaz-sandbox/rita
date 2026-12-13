//! The plugin's actions as the SDK serves them: args name the work, config decides what is executed.

mod common;

use common::{fixture_repo, sh, tmp};
use rita_loop::wire::plugin;
use rita_sdk::{MockApi, Plugin};
use serde_json::{json, Value};
use std::path::Path;

fn api(state: &Path, extra: &[(&str, Value)]) -> MockApi {
    let mut pairs = vec![("state_dir", json!(state)), ("aliases", json!({"plan": "some-model"}))];
    pairs.extend(extra.iter().cloned());
    MockApi::with_config(&pairs)
}

fn start_args(repo: &Path) -> Value {
    json!({"kind": "investigate", "subject": "Q-9", "task": "Where is the retry limit set?", "repo": repo})
}

#[test]
fn errors_are_replies_with_a_code() {
    let root = tmp("wire-errors");
    let api = api(&root.join("state"), &[]);
    let p = plugin();
    assert_eq!(p.invoke("merge", &json!({}), &api).unwrap_err().code, "unknown_action");
    assert_eq!(p.invoke("status", &json!({}), &api).unwrap_err().code, "bad_args");
    assert_eq!(p.invoke("status", &json!({"run": "nope-1"}), &api).unwrap_err().code, "unknown_run");
    assert_eq!(p.invoke("render", &json!({"run": "nope-1"}), &api).unwrap_err().code, "unknown_run");
    // No state directory at all (not under the core, none configured) is a config error, not a panic.
    assert_eq!(p.invoke("status", &json!({"run": "x"}), &MockApi::default()).unwrap_err().code, "bad_config");
}

/// Seeded red: a caller cannot choose what gets executed or how it is judged.
#[test]
fn start_refuses_commands_and_budgets_from_the_caller() {
    let root = tmp("wire-args");
    let repo = fixture_repo(&root);
    let api = api(&root.join("state"), &[]);
    for (key, value) in [
        ("verify", json!({"command": ["true"]})),
        ("verify_command", json!(["true"])),
        ("worker_command", json!(["true"])),
        ("budgets", json!({"max_fires": 999})),
        ("aliases", json!({"plan": "x"})),
        ("state_dir", json!("/tmp/elsewhere")),
    ] {
        let mut args = start_args(&repo);
        args[key] = value;
        let err = plugin().invoke("start", &args, &api).unwrap_err();
        assert_eq!(err.code, "bad_args", "{key}");
        assert!(err.message.contains("[config.loop]"), "{}", err.message);
    }
    assert!(plugin().invoke("start", &start_args(&repo), &api).is_ok());
}

#[test]
fn an_unbound_alias_refuses_the_start() {
    let root = tmp("wire-alias");
    let repo = fixture_repo(&root);
    let api = MockApi::with_config(&[("state_dir", json!(root.join("state")))]);
    assert_eq!(plugin().invoke("start", &start_args(&repo), &api).unwrap_err().code, "unbound_alias");
}

#[test]
fn an_investigate_run_with_command_adapters() {
    let root = tmp("wire");
    let repo = fixture_repo(&root);
    let state = root.join("state");
    // The "model" is a command: brief on stdin, report as the last line of stdout.
    let worker = root.join("worker.py");
    std::fs::write(
        &worker,
        "import json,sys,pathlib\nb=json.loads(sys.stdin.readline())\npathlib.Path(b['artifacts'],'answer.md').write_text('src/client.txt:2\\n')\nprint('thinking...')\nprint(json.dumps({'claimed_done':True,'input_tokens':7}))\n",
    )
    .unwrap();
    let api = api(&state, &[("worker_command", json!(["python3", worker]))]);
    let p = plugin();
    let started = p.invoke("start", &start_args(&repo), &api).unwrap();
    let run = started["row"]["run"].as_str().unwrap().to_string();
    let again = p.invoke("start", &start_args(&repo), &api).unwrap();
    assert_eq!(again["row"]["run"], run.as_str(), "a duplicate start returns the same run");

    let args = json!({"run": run});
    let stepped = p.invoke("step", &args, &api).unwrap();
    let row = &stepped["row"];
    assert_eq!(
        (row["stage"].as_str(), row["result"].as_str(), row["next_stage"].as_str()),
        (Some("INVESTIGATE"), Some("pass"), Some("DONE"))
    );
    assert_eq!(row["worker"]["input_tokens"], 7);
    let status = p.invoke("status", &args, &api).unwrap();
    assert_eq!(status["row"]["kind"], "loop.complete");
    assert_eq!(status["row"]["outcome"], "done");
    assert_eq!(p.invoke("step", &args, &api).unwrap_err().code, "terminal");
    assert!(p.invoke("render", &args, &api).unwrap()["text"].as_str().unwrap().contains("INVESTIGATE"));
    assert_eq!(sh(&repo, "git status --porcelain"), "");
}

#[test]
fn a_step_with_no_worker_adapter_does_not_pass() {
    let root = tmp("wire-noworker");
    let repo = fixture_repo(&root);
    let api = api(&root.join("state"), &[]);
    let started = plugin().invoke("start", &start_args(&repo), &api).unwrap();
    let args = json!({"run": started["row"]["run"]});
    let stepped = plugin().invoke("step", &args, &api).unwrap();
    let row = &stepped["row"];
    assert_eq!((row["result"].as_str(), row["next_stage"].as_str()), (Some("fail"), Some("INVESTIGATE")));
    assert!(row["reason"].as_str().unwrap().contains("no adapter command configured"));
}

/// Seeded red: the review plugin is only wired with the operator's trust store, and only one way.
#[test]
fn the_review_plugin_needs_a_trust_store_and_excludes_a_review_command() {
    let root = tmp("wire-review");
    let repo = fixture_repo(&root);
    let state = root.join("state");
    let run = plugin().invoke("start", &start_args(&repo), &api(&state, &[])).unwrap()["row"]["run"].clone();
    let args = json!({"run": run});
    let key = json!(["/FHNjmIYoaONpH7QAjDwWAgW7RO6MwOsXeuRFUiQgCU="]);
    for (extra, why) in [
        (vec![("review_plugin", json!("review"))], "needs review_trusted_keys"),
        (
            vec![
                ("review_plugin", json!("review")),
                ("review_trusted_keys", key.clone()),
                ("review_command", json!(["x"])),
            ],
            "both set",
        ),
        (vec![("review_trusted_keys", json!("not a list"))], "review_trusted_keys must be"),
    ] {
        let err = plugin().invoke("step", &args, &api(&state, &extra)).unwrap_err();
        assert_eq!(err.code, "bad_config", "{why}");
        assert!(err.message.contains(why) && err.message.contains("Fix:"), "{}", err.message);
    }
    // Wired properly, the step runs (this INVESTIGATE stage never reaches the reviewer).
    let ok = api(
        &state,
        &[("review_plugin", json!("review")), ("review_trusted_keys", key.clone()), ("rita_command", json!(["rita"]))],
    );
    assert!(plugin().invoke("step", &args, &ok).is_ok());
    // Outside a core plugin state directory, with no stand-in command, the daemon cannot be found.
    let lost = api(&state, &[("review_plugin", json!("review")), ("review_trusted_keys", key)]);
    let err = plugin().invoke("step", &args, &lost).unwrap_err();
    assert!(
        err.code == "bad_config" && err.message.contains("run this plugin under the rita daemon"),
        "{}",
        err.message
    );
}
