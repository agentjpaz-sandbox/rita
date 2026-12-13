//! The example Rust plugin: a guard served over stdio by the SDK's runner.
//!
//! - `session_start`: says it is loaded.
//! - `pre_tool`: denies a Bash command that contains the configured `deny_word` (default `echo-deny`).

use rita_sdk::{run_stdio, EventKind, Handlers, Reply};

pub fn plugin() -> Handlers {
    let mut p = Handlers::new("echo-rs");
    p.on(EventKind::SessionStart, |_req, _api| Reply::context("echo-rs is loaded."));
    p.on(EventKind::PreTool, |req, api| {
        let configured = api.config("deny_word");
        let word = configured.as_str().unwrap_or("echo-deny");
        if req.command().contains(word) {
            return Reply::deny(format!("echo-rs: the command contains {word:?}."))
                .rule("echo-word")
                .fix("Remove the word and run the command again.");
        }
        Reply::none()
    });
    p
}

fn main() {
    run_stdio(&plugin());
}

#[cfg(test)]
mod tests {
    use super::*;
    use rita_sdk::{simulate, simulate_with, MockApi};
    use serde_json::json;

    fn bash(cmd: &str) -> serde_json::Value {
        json!({"tool_name": "Bash", "tool_input": {"command": cmd}})
    }

    #[test]
    fn allows_an_ordinary_command() {
        assert!(simulate(&plugin(), EventKind::PreTool, bash("ls")).is_none());
    }

    /// Seeded red: the guard is seen denying.
    #[test]
    fn denies_the_seeded_word() {
        let r = simulate(&plugin(), EventKind::PreTool, bash("printf echo-deny"));
        assert!(r.is_deny());
        assert_eq!(r.rule.as_deref(), Some("echo-word"));
    }

    #[test]
    fn reads_the_word_from_config() {
        let api = MockApi::with_config(&[("deny_word", json!("zebra"))]);
        assert!(simulate_with(&plugin(), EventKind::PreTool, bash("say zebra"), &api).is_deny());
        assert!(simulate_with(&plugin(), EventKind::PreTool, bash("printf echo-deny"), &api).is_none());
    }
}
