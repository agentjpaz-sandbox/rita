//! The only file in this crate that touches the rita wire protocol: the gate's `invoke` actions
//! (`check`, `evaluate`/`status`, `merge`) and one to verify a receipt.
//!
//! Config keys (profile, this plugin's section). The forge keys are the forge plugin's own
//! (`kind`, `base_url`, `token_secret`, `timeout_s`, `fake_state`), repeated here because the
//! gate links the forge crate instead of calling the forge plugin.
//! - `status_context`: default `rita/review`
//! - `trusted_keys`: a list of public keys (base64 of the 32 raw bytes), or a table of key id
//!   (`ed25519:<16 hex>`) to public key
//! - `allow_fake_engine`: test-only; accept receipts from the review plugin's fake model
//! - `receipts_dir`: a directory of receipt JSON files, read at each look. The review plugin
//!   writes every receipt it signs there when its own `receipts_dir` names the same directory
//! - `reviewer`: the plugin to run when no recorded verdict can be reused (`"review"`), through
//!   the daemon (see [`crate::invoke`]); unset, the gate only consumes receipts
//! - `review_timeout_s` (3600); `rita_command` (tests: a command standing in for `rita`)
//! - `lock_dir`: default `<state path>/gate-locks`; without one, merges are refused
//! - `mode`: `enforce` (default) or `shadow`
//! - `ci_timeout_s` (900), `ci_poll_s` (10)
//! - `min_review_tier`: `full` (default) or `quick`; a clean verdict of a lower tier does not count
//! - `extra_review_tiers`: tiers outside quick < full whose clean verdict counts, e.g. `["hotfix"]`

use crate::gate::{Action, Config, Gate, Mode, ReceiptSource, Request, ReviewRun, Reviewer, SystemClock};
use crate::invoke;
use crate::receipt::{authenticate, sha256_hex, Expect, Keyring};
use rita_forge::{Forge, Pr, Repo};
use rita_sdk::{Api, ErrorBody, Handlers};
use serde_json::{json, Value};
use std::path::PathBuf;

fn error(code: &str, message: impl Into<String>) -> ErrorBody {
    ErrorBody { code: code.to_string(), message: message.into() }
}

/// Receipts from the call's arguments plus every `*.json` file in the configured directory.
/// A file whose receipt names another repository or pull request is skipped: it could never count
/// here, and listing every other pull request's receipts as rejected would bury the real reasons.
struct Offered {
    inline: Vec<Value>,
    dir: Option<PathBuf>,
}

fn names_other(receipt: &Value, repo: &Repo, pr: u64) -> bool {
    let subject = &receipt["body"]["subject"];
    subject["repo"].as_str().is_some_and(|r| r != repo.to_string()) || subject["pr"].as_u64().is_some_and(|n| n != pr)
}

impl ReceiptSource for Offered {
    fn receipts(&self, repo: &Repo, pr: u64) -> Result<Vec<Value>, String> {
        let mut out = self.inline.clone();
        let Some(dir) = &self.dir else { return Ok(out) };
        let mut paths: Vec<PathBuf> = std::fs::read_dir(dir)
            .map_err(|e| format!("{}: {e}", dir.display()))?
            .filter_map(|e| e.ok().map(|e| e.path()))
            .filter(|p| p.extension().is_some_and(|x| x == "json"))
            .collect();
        paths.sort();
        for path in paths {
            // An unreadable file is an error: a blocking verdict may be in it.
            let text = std::fs::read(&path).map_err(|e| format!("{}: {e}", path.display()))?;
            match serde_json::from_slice::<Value>(&text).map_err(|e| format!("{}: {e}", path.display()))? {
                Value::Array(items) => out.extend(items.into_iter().filter(|r| !names_other(r, repo, pr))),
                one if names_other(&one, repo, pr) => {}
                one => out.push(one),
            }
        }
        Ok(out)
    }
}

/// The review plugin, run through the core on the pull request's diff as the forge serves it.
/// Its receipt is judged like any other: the gate's trust store, this pull request, this head.
struct PluginReviewer<'a> {
    forge: &'a dyn Forge,
    via: invoke::Via,
    plugin: String,
    tier: String,
    scratch: PathBuf,
    session: String,
    timeout: std::time::Duration,
}

impl Reviewer for PluginReviewer<'_> {
    fn review(&self, repo: &Repo, pr: &Pr, _attempt: u32) -> ReviewRun {
        let cannot = |note: String| ReviewRun { rc: 5, receipt: None, note };
        let diff = match self.forge.diff(repo, pr.number) {
            Ok(d) => d,
            Err(e) => return cannot(format!("the diff could not be read for the review: {e}")),
        };
        let call = invoke::ReviewCall {
            plugin: &self.plugin,
            diff: &diff,
            scratch: &self.scratch,
            head_sha: &pr.head_sha,
            base_sha: pr.base_sha.as_deref().unwrap_or(""),
            repo: &repo.to_string(),
            pr: Some(pr.number),
            tier: &self.tier,
            author_session: &self.session,
        };
        match invoke::review(&self.via, &call, self.timeout) {
            // The review plugin's 6 is "no review slot"; the gate calls that 12.
            Ok(a) => {
                ReviewRun { rc: if a.exit_code == 6 { 12 } else { a.exit_code }, receipt: a.receipt, note: a.error }
            }
            Err(e) => cannot(e),
        }
    }
}

fn keyring(api: &dyn Api) -> Result<Keyring, ErrorBody> {
    let bad = || {
        error("config", "trusted_keys must be a list of base64 public keys, or a table of key id to base64 public key")
    };
    let mut ring =
        Keyring { allow_fake_engine: api.config("allow_fake_engine").as_bool() == Some(true), ..Keyring::default() };
    match api.config("trusted_keys") {
        Value::Null => {}
        // A list of keys: each is filed under the id derived from it.
        Value::Array(keys) => {
            for key in keys {
                ring = ring.with(key.as_str().ok_or_else(bad)?);
            }
        }
        Value::Object(map) => {
            for (id, key) in map {
                ring.keys.insert(id, key.as_str().ok_or_else(bad)?.to_string());
            }
        }
        _ => return Err(bad()),
    }
    Ok(ring)
}

fn config(api: &dyn Api) -> Result<Config, ErrorBody> {
    let mut cfg = Config::default();
    if let Some(c) = api.config("status_context").as_str() {
        cfg.status_context = c.to_string();
    }
    if let Some(n) = api.config("ci_timeout_s").as_u64() {
        cfg.ci_timeout_s = n;
    }
    if let Some(n) = api.config("ci_poll_s").as_u64() {
        cfg.ci_poll_s = n;
    }
    cfg.mode = match api.config("mode").as_str() {
        None | Some("enforce") => Mode::Enforce,
        Some("shadow") => Mode::Shadow,
        Some(other) => return Err(error("config", format!("mode is {other:?}; set it to enforce or shadow"))),
    };
    match api.config("min_review_tier") {
        Value::Null => {}
        Value::String(t) if crate::gate::tier_rank(&t).is_some() => cfg.min_review_tier = t,
        other => return Err(error("config", format!("min_review_tier is {other}; set it to \"quick\" or \"full\""))),
    }
    match api.config("extra_review_tiers") {
        Value::Null => {}
        Value::Array(tiers) if tiers.iter().all(Value::is_string) => {
            cfg.extra_review_tiers = tiers.iter().filter_map(|t| t.as_str().map(str::to_string)).collect();
        }
        other => return Err(error("config", format!("extra_review_tiers is {other}; set it to a list of tier names"))),
    }
    cfg.lock_dir = match api.config("lock_dir").as_str() {
        Some(dir) if !dir.is_empty() => Some(PathBuf::from(dir)),
        _ => api.path("state").ok().filter(|p| !p.is_empty()).map(|p| PathBuf::from(p).join("gate-locks")),
    };
    if let Some(dir) = &cfg.lock_dir {
        // Best effort: if this fails the lock step refuses the merge and says why.
        let _ = std::fs::create_dir_all(dir);
    }
    Ok(cfg)
}

fn run(action: Action, args: &Value, session: &str, api: &dyn Api) -> Result<Value, ErrorBody> {
    let forge = rita_forge::shim::forge_from_config(api)?;
    let keys = keyring(api)?;
    let offered = Offered {
        inline: args["receipts"].as_array().cloned().unwrap_or_default(),
        dir: api.config("receipts_dir").as_str().filter(|d| !d.is_empty()).map(PathBuf::from),
    };
    let request = Request {
        repo: args["repo"].as_str().unwrap_or_default().to_string(),
        pr: args["pr"].as_u64(),
        head: args["head"].as_str().map(str::to_string),
        action,
        actor: args["actor"].as_str().unwrap_or_default().to_string(),
        session: args["session"].as_str().unwrap_or(session).to_string(),
    };
    let cfg = config(api)?;
    // With `reviewer` set, a head with no reusable verdict is reviewed. `check` only reads: it
    // never starts a review, so it consumes the receipts that exist.
    let reviewer = match api.config("reviewer") {
        Value::Null => None,
        Value::String(name) if !name.is_empty() && action != Action::Check => {
            let state = api.path("state").ok().filter(|p| !p.is_empty()).map(PathBuf::from).unwrap_or_default();
            Some(PluginReviewer {
                forge: forge.as_ref(),
                via: invoke::via(&api.config("rita_command"), &state).map_err(|e| error("config", e))?,
                plugin: name,
                tier: cfg.min_review_tier.clone(),
                scratch: if state.as_os_str().is_empty() { std::env::temp_dir() } else { state },
                session: if request.session.is_empty() { "gate".into() } else { request.session.clone() },
                timeout: std::time::Duration::from_secs(api.config("review_timeout_s").as_u64().unwrap_or(3600)),
            })
        }
        Value::String(_) => None,
        other => {
            return Err(error("config", format!("reviewer is {other}; set it to the review plugin's name, \"review\"")))
        }
    };
    let gate = Gate {
        forge: forge.as_ref(),
        keys: &keys,
        receipts: &offered,
        clock: &SystemClock,
        reviewer: reviewer.as_ref().map(|r| r as &dyn Reviewer),
        cfg,
    };
    serde_json::to_value(gate.run(&request)).map_err(|e| error("internal", e.to_string()))
}

fn verify_receipt(args: &Value, api: &dyn Api) -> Result<Value, ErrorBody> {
    let keys = keyring(api)?;
    let verified = match authenticate(&args["receipt"], &keys) {
        Ok(v) => v,
        Err(reject) => return Ok(json!({"valid": false, "reject": reject, "reason": reject.to_string()})),
    };
    // When the caller says what it is looking at, the receipt must be about exactly that.
    let text = |k: &str| args[k].as_str().map(str::to_string);
    if let Some(head) = text("head_sha") {
        let diff = match (text("diff_sha256"), text("diff_hex")) {
            (Some(d), _) => d,
            (None, Some(hex)) => {
                let bytes: Option<Vec<u8>> = (0..hex.len())
                    .step_by(2)
                    .map(|i| hex.get(i..i + 2).and_then(|b| u8::from_str_radix(b, 16).ok()))
                    .collect();
                sha256_hex(&bytes.ok_or_else(|| error("invalid", "diff_hex is not hex"))?)
            }
            (None, None) => verified.body.diff_sha256.clone(),
        };
        let expect = Expect {
            repo: args["repo"].as_str().unwrap_or(&verified.body.subject.repo),
            pr: args["pr"].as_u64().or(verified.body.subject.pr).unwrap_or(0),
            head_sha: &head,
            diff_sha256: &diff,
        };
        if let Err(reject) = verified.applies(&expect) {
            return Ok(json!({"valid": false, "reject": reject, "reason": reject.to_string()}));
        }
    }
    Ok(json!({"valid": true, "digest": verified.digest, "verdict": verified.body.verdict, "head_sha": verified.head(),
              "key_id": verified.body.key_id, "lenses": verified.body.lenses}))
}

/// The plugin. Arguments of `check`, `status` and `merge`: `repo` (`owner/name`), `pr` (number)
/// or `head` (branch), optional `receipts` (array), `actor`, and for `merge` `no_merge`.
/// The result is the gate's outcome; `exit` is the gate exit code (0 allows).
pub fn plugin() -> Handlers {
    let mut p = Handlers::new("gate");
    p.action("check", |args, api| run(Action::Check, args, "", api));
    p.action("status", |args, api| run(Action::Status, args, "", api));
    // `evaluate` is the name the review loop uses: judge the receipts and publish the verdict.
    p.action("evaluate", |args, api| run(Action::Status, args, "", api));
    p.action("merge", |args, api| {
        run(Action::Merge { no_merge: args["no_merge"].as_bool().unwrap_or(false) }, args, "", api)
    });
    p.action("verify_receipt", verify_receipt);
    p
}
