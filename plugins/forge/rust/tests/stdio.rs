//! The two binaries over stdio: `fake-forge` (line JSON) and the plugin shim's invoke actions.

use rita_forge::shim;
use rita_sdk::{simulate_invoke, MockApi, Plugin};
use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Write};
use std::process::{Command, Stdio};

const A: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";

fn talk(lines: &[Value]) -> Vec<Value> {
    let mut child =
        Command::new(env!("CARGO_BIN_EXE_fake-forge")).stdin(Stdio::piped()).stdout(Stdio::piped()).spawn().unwrap();
    let mut stdin = child.stdin.take().unwrap();
    let mut stdout = BufReader::new(child.stdout.take().unwrap());
    let mut out = Vec::new();
    for l in lines {
        writeln!(stdin, "{l}").unwrap();
        let mut answer = String::new();
        stdout.read_line(&mut answer).unwrap();
        out.push(serde_json::from_str(&answer).unwrap());
    }
    drop(stdin);
    assert!(child.wait().unwrap().success());
    out
}

#[test]
fn the_fake_forge_binary_answers_line_by_line() {
    let out = talk(&[
        json!({"op": "seed_pr", "args": {"repo": "acme/app", "pr": {"head": "feature", "head_sha": A, "diff": "d\n", "files": ["a"]}}}),
        json!({"op": "pr", "args": {"repo": "acme/app", "n": 1}}),
        json!({"v": 1, "id": "7", "invoke": "set_status", "args": {"repo": "acme/app", "sha": A, "status": {"context": "rita/review", "state": "success"}}}),
        json!({"op": "statuses", "args": {"repo": "acme/app", "sha": A}}),
        json!({"op": "diff", "args": {"repo": "acme/app", "n": 1}}),
        json!({"op": "script", "args": {"fault": {"op": "comment", "effect": {"do": "fail", "kind": "denied", "message": "403"}}}}),
        json!({"op": "comment", "args": {"repo": "acme/app", "n": 1, "body": "x"}}),
        json!({"op": "merge", "args": {"repo": "acme/app", "n": 1, "merge": {}}}),
        json!({"op": "no_such", "args": {"repo": "acme/app"}}),
        json!({"op": "log"}),
    ]);
    assert_eq!(out[0], json!({"result": {"number": 1}}));
    assert_eq!(out[1]["result"]["head_sha"], A);
    assert_eq!(out[2], json!({"id": "7", "result": null}));
    assert_eq!(out[3]["result"][0]["state"], "success");
    assert_eq!(out[4]["result"]["hex"], "640a");
    assert_eq!(out[6]["error"]["code"], "denied");
    // Seeded red: a merge with no expected head cannot even be expressed.
    assert_eq!((out[7].get("result"), out[7]["error"]["code"].as_str()), (None, Some("invalid")));
    assert_eq!(out[8]["error"]["code"], "unsupported");
    let ops: Vec<&str> = out[9]["result"].as_array().unwrap().iter().map(|c| c["op"].as_str().unwrap()).collect();
    assert_eq!(ops, ["pr", "set_status", "statuses", "diff", "comment"]);
}

#[test]
fn the_plugin_shim_runs_actions_against_the_configured_forge() {
    let dir = std::env::temp_dir().join(format!("rita-forge-shim-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let state = dir.join("state.json");
    let fake = rita_forge::FakeForge::at(&state).unwrap();
    fake.seed_pr("acme/app", rita_forge::fake::SeedPr::new("feature", A)).unwrap();

    let api = MockApi::with_config(&[("kind", json!("fake")), ("fake_state", json!(state.to_str().unwrap()))]);
    let plugin = shim::plugin();
    let pr = plugin.invoke("pr", &json!({"repo": "acme/app", "n": 1}), &api).unwrap();
    assert_eq!(pr["head_sha"], A);
    let err = plugin.invoke("pr", &json!({"repo": "acme/app", "n": 9}), &api).unwrap_err();
    assert_eq!(err.code, "not_found");
    std::fs::remove_dir_all(&dir).unwrap();

    // Seeded red: no config, an unknown kind, and a real forge with no secret all refuse.
    assert_eq!(simulate_invoke(&plugin, "pr", json!({"repo": "acme/app", "n": 1})).unwrap_err().code, "config");
    let api = MockApi::with_config(&[("kind", json!("gitea")), ("base_url", json!("http://127.0.0.1:1"))]);
    assert_eq!(plugin.invoke("pr", &json!({"repo": "acme/app", "n": 1}), &api).unwrap_err().code, "config");
    let api = MockApi::with_config(&[
        ("kind", json!("github")),
        ("base_url", json!("http://127.0.0.1:1")),
        ("token_secret", json!("forge:main")),
    ]);
    assert_eq!(plugin.invoke("pr", &json!({"repo": "acme/app", "n": 1}), &api).unwrap_err().code, "unavailable");
}
