//! The conformance plugin, written with the Rust SDK. Its behaviour is fixed by proto/README.md.

use rita_sdk::{decision_v1, run_stdio, ErrorBody, EventKind, Handlers, Reply};
use serde_json::json;

fn main() {
    let mut p = Handlers::new("conformance");
    p.on(EventKind::SessionStart, |_, _| Reply::context("conformance plugin loaded"));
    p.on(EventKind::Prompt, |_, _| Reply::route(decision_v1("fast", "build", "rule: conformance", 0.75, "rule")));
    p.on(EventKind::PreTool, |req, api| {
        let cmd = req.command();
        if cmd.contains("conformance-deny") {
            return Reply::deny("denied by conformance").rule("conf-deny").fix("do something else");
        }
        if cmd.contains("conformance-grant") {
            return Reply::deny("needs a grant").rule("conf-grant").grant("conf");
        }
        if cmd.contains("conformance-config") {
            let greeting = api.config("greeting");
            return Reply::context(format!("greeting={}", greeting.as_str().unwrap_or("None")));
        }
        if cmd.contains("conformance-secret") {
            return match api.secret("api-token") {
                Ok(handle) => Reply::context(format!("handle={handle}")),
                Err(e) => Reply::context(format!("error={}", e.code)),
            };
        }
        if cmd.contains("conformance-sign") {
            return match api.sign("secret://signing-key", b"conformance") {
                Ok(v) => Reply::context(format!("signed={}", v["key_id"].as_str().unwrap_or_default())),
                Err(e) => Reply::context(format!("error={}", e.code)),
            };
        }
        if cmd.contains("conformance-mask") {
            return match api.mask_tokens(&[("EMAIL", "User@Example.com")], &[]) {
                Ok(t) => Reply::context(format!("masked={}", t.join(","))),
                Err(e) => Reply::context(format!("error={}", e.code)),
            };
        }
        if cmd.contains("conformance-store") {
            let _ = api.store_put("k", json!({"n": 1}));
            let got = api.store_get("k").unwrap_or_default();
            return Reply::context(format!("stored={}", got["n"]));
        }
        if cmd.contains("conformance-meter") {
            let _ = api.meter("fast", 1000, 10, "conformance");
            return Reply::context("metered");
        }
        if cmd.contains("conformance-crash") {
            panic!("seeded crash");
        }
        if let (true, Some(d)) = (cmd.contains("conformance-decision"), &req.decision) {
            return Reply::context(format!("route={}", d["route"].as_str().unwrap_or_default()));
        }
        Reply::none()
    });
    p.action("status", |args, _| match args["target"].as_str().unwrap_or("dev") {
        "nowhere" => Err(ErrorBody { code: "unknown_target".into(), message: "unknown target 'nowhere'".into() }),
        target => Ok(json!({"target": target, "state": "ok"})),
    });
    // The seeded crash is expected: keep its backtrace out of the test output.
    std::panic::set_hook(Box::new(|_| {}));
    run_stdio(&p);
}
