//! `rita channel`: grant requests carried to operators through channel plugins, and back.
//!
//! The daemon runs [`watch`]. For every pending grant and every enabled plugin of kind `channel`
//! it makes a one-time code, sends the ask with `channel.send`, and then reads answers with
//! `channel.poll`. The code exists only in that one `channel.send` call and in the channel
//! message: it is not stored here, not audited (invoke arguments are hashed) and never returned
//! to a hook, so the agent's side cannot see it. The plugin decides whether a reply counts
//! (allow-listed sender, a reply to the ask, the code); an accepted answer is applied through
//! [`app::grant_apply`], the same store write, receipt and audit row as `rita grant approve`.
//!
//! Switches: `shadow` announces asks and decides nothing. A channel's answers decide grants only
//! with its switch on `enforce` and `approvals = true` in its `[config.<name>]` section.

use crate::app;
use clap::{ArgMatches, Command};
use rita_core::profile::Switch;
use rita_core::{util, Engine};
use serde_json::{json, Value};
use std::sync::Arc;
use std::time::Duration;

/// The store namespace for what was announced where. Plugins cannot read it.
const NS: &str = "channel-asks";
const ALPHABET: &[u8] = b"ABCDEFGHJKMNPQRSTVWXYZ23456789";

pub fn command() -> Command {
    Command::new("channel").about("Grant requests announced in channels, and their state")
}

pub fn run(_: &ArgMatches) -> i32 {
    let store = match app::open_store(&app::home()) {
        Ok(s) => s,
        Err(e) => return app::fail(e),
    };
    let rows: Vec<Vec<String>> = store
        .kv_list(NS, "")
        .unwrap_or_default()
        .into_iter()
        .map(|(key, value)| {
            let v: Value = serde_json::from_str(&value).unwrap_or(Value::Null);
            let (plugin, grant) = key.split_once('/').unwrap_or((&key, ""));
            let expires = v["expires_ms"].as_i64().map(util::iso).unwrap_or_else(|| "-".into());
            vec![plugin.to_string(), grant.to_string(), v["state"].as_str().unwrap_or("-").to_string(), expires]
        })
        .collect();
    if rows.is_empty() {
        println!("no grant request has been announced in a channel.");
    } else {
        app::table(&["CHANNEL", "GRANT", "STATE", "ASK EXPIRES"], &rows);
    }
    0
}

/// A code an operator can type: eight characters with no look-alikes, as `XXXX-XXXX`.
fn new_code() -> Option<(String, String)> {
    let bytes = util::random_bytes().ok()?;
    let pick = |b: &u8| ALPHABET[*b as usize % ALPHABET.len()] as char;
    let code: String = bytes[..8].iter().map(pick).collect();
    Some((format!("{}-{}", &code[..4], &code[4..]), rita_store::hex(&bytes[8..16])))
}

/// What an answer does to the grant, or `None` when it decides nothing.
fn decision(option: &str) -> Option<&'static str> {
    match option {
        "approve" => Some("approve"),
        "deny" => Some("deny"),
        _ => None,
    }
}

/// Start the watcher thread: its own thread, never on the hook path. While no channel plugin is
/// enabled it only wakes every five seconds to look at the loaded profile.
pub fn watch(engine: Arc<Engine>) {
    std::thread::spawn(move || loop {
        std::thread::sleep(Duration::from_millis(tick(&engine)));
    });
}

/// One pass over pending grants and channels. Returns how long to sleep before the next, in ms.
pub fn tick(engine: &Engine) -> u64 {
    let loaded = engine.loaded();
    let channels: Vec<_> = loaded.plugins.iter().filter(|e| e.manifest.has_kind("channel") && e.switch != Switch::Off).collect();
    if channels.is_empty() {
        return 5000; // no channel enabled: nothing is read, written or called
    }
    let mut wait = 5000.0_f64;
    for entry in channels {
        let plugin = entry.manifest.name.as_str();
        let decides = entry.switch == Switch::Enforce && entry.config["approvals"] == true;
        wait = wait.min(entry.config["poll_s"].as_f64().unwrap_or(5.0) * 1000.0);
        let ttl_ms = (entry.config["ask_ttl_s"].as_f64().unwrap_or(900.0) * 1000.0) as i64;
        let pending = engine.store.grant_list(Some("pending")).unwrap_or_default();
        for g in &pending {
            if !crate::commands::approvals::accepted(&*engine.store, &g.id).iter().any(|m| m == "channel") {
                continue; // this request's approval modes do not include channels
            }
            let key = format!("{plugin}/{}", g.id);
            let now = util::now_ms();
            let record = engine.store.kv_get(NS, &key).ok().flatten().and_then(|t| serde_json::from_str::<Value>(&t).ok());
            let next = match record {
                None => announce(engine, plugin, g, now, ttl_ms),
                Some(r) if r["state"] == "retry" && r["retry_ms"].as_i64().unwrap_or(0) <= now => {
                    announce(engine, plugin, g, now, ttl_ms)
                }
                Some(r) if r["state"] == "asked" => answer(engine, plugin, g, &r, decides),
                Some(_) => None,
            };
            if let Some(next) = next {
                let _ = engine.store.kv_put(NS, &key, &next.to_string(), now);
            }
        }
        // Forget asks whose grant is no longer pending.
        for (key, _) in engine.store.kv_list(NS, &format!("{plugin}/")).unwrap_or_default() {
            if !pending.iter().any(|g| key == format!("{plugin}/{}", g.id)) {
                let _ = engine.store.kv_delete(NS, &key);
            }
        }
    }
    engine.flush();
    wait.clamp(100.0, 60_000.0) as u64
}

fn announce(engine: &Engine, plugin: &str, g: &rita_store::Grant, now: i64, ttl_ms: i64) -> Option<Value> {
    let (code, nonce) = new_code()?;
    let ask_id = format!("grant-{}-{nonce}", g.id);
    let expires_ms = now + ttl_ms;
    let session = g.session.clone().unwrap_or_default();
    let args = json!({
        "id": ask_id, "kind": "grant_ask", "severity": "warning",
        "title": format!("grant {:?} for session {session}", g.name),
        "body": format!("{}\nRule: {}. Request: {}.", g.reason, g.rule, g.id),
        "action": format!("or run `rita grant approve {}` in your own terminal", g.id),
        "ask": {"ask_id": ask_id, "code": code, "expires_at": expires_ms as f64 / 1000.0,
                "options": [{"id": "approve", "label": "approve"}, {"id": "deny", "label": "deny"}]},
    });
    let out = engine.invoke(plugin, "channel.send", args, &session);
    Some(if out["result"]["delivered"] == true {
        json!({"state": "asked", "ask_id": ask_id, "expires_ms": expires_ms})
    } else {
        // The channel is down or refused: the terminal still works; try again in a minute.
        json!({"state": "retry", "retry_ms": now + 60_000})
    })
}

fn answer(engine: &Engine, plugin: &str, g: &rita_store::Grant, record: &Value, decides: bool) -> Option<Value> {
    let done = |state: &str| Some(json!({"state": state, "ask_id": record["ask_id"], "expires_ms": record["expires_ms"]}));
    if !decides {
        return (record["expires_ms"].as_i64().unwrap_or(0) <= util::now_ms()).then(|| done("expired")).flatten();
    }
    let session = g.session.clone().unwrap_or_default();
    let out = engine.invoke(plugin, "channel.poll", json!({"ask_id": record["ask_id"]}), &session);
    let result = &out["result"];
    match result["state"].as_str() {
        Some("answered") => {
            let a = &result["answer"];
            let Some(action) = a["option_id"].as_str().and_then(decision) else { return done("ignored") };
            let by = format!("channel:{plugin}:{}", a["sender"].as_str().unwrap_or_default());
            let extra = json!({"channel": plugin, "sender": a["sender"], "message_id": a["message_id"], "ask_id": record["ask_id"]});
            match app::grant_apply(&*engine.store, &engine.home, &json!({"action": action, "id": g.id}), &by, extra) {
                Ok(_) => done("decided"),
                Err(e) => {
                    eprintln!("rita daemon: the {plugin} answer for grant {} was not applied: {e}", g.id);
                    done("failed")
                }
            }
        }
        Some(state @ ("expired" | "consumed")) => done(state),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn codes_are_typable_and_differ() {
        let (a, nonce) = new_code().unwrap();
        let (b, _) = new_code().unwrap();
        assert_eq!((a.len(), nonce.len()), (9, 16));
        assert!(a.chars().all(|c| c == '-' || ALPHABET.contains(&(c as u8))), "{a}");
        assert_ne!(a, b);
    }

    /// Seeded red: only the two named options decide a grant.
    #[test]
    fn only_approve_and_deny_decide() {
        assert_eq!(decision("approve"), Some("approve"));
        assert_eq!(decision("deny"), Some("deny"));
        assert_eq!(decision("Approve "), None);
        assert_eq!(decision(""), None);
    }
}
