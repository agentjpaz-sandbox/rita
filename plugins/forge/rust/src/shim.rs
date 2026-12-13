//! The only file in this crate that touches the rita wire protocol. Each forge operation is an
//! `invoke` action; the forge is built from the plugin's config section on every call.
//!
//! Config keys (profile, this plugin's section):
//! - `kind`: `gitea`, `github` or `fake`
//! - `base_url`: the forge's address (Gitea: site root; GitHub: API root)
//! - `token_secret`: the name of a secret declared in `plugin.toml`; resolved through the core
//! - `timeout_s`: per request, default 30
//! - `ca_file`: extra CA certificates (PEM) to trust, for a forge behind a private CA
//! - `fake_state`: for `kind = "fake"`, the file that holds the fake's state (created if absent)
//! - `fake_seed`: for `kind = "fake"` with no `fake_state`, a state file that is read and never written

use crate::http::Config;
use crate::types::ForgeError;
use crate::{rpc, FakeForge, Forge, GitHub, Gitea};
use rita_sdk::{Api, ErrorBody, Handlers};
use serde_json::{json, Value};
use std::time::Duration;

fn error(code: &str, message: impl Into<String>) -> ErrorBody {
    ErrorBody { code: code.to_string(), message: message.into() }
}

/// A forge error as a wire error: the code is the error kind in snake case.
pub fn wire_error(e: &ForgeError) -> ErrorBody {
    let code = serde_json::to_value(e.kind)
        .ok()
        .and_then(|v| v.as_str().map(str::to_string))
        .unwrap_or_else(|| "error".into());
    error(&code, e.message.clone())
}

/// Build the forge this plugin instance is configured for. Other plugins that link this crate
/// (the gate) call this with their own `Api`, so a profile configures a forge the same way everywhere.
pub fn forge_from_config(api: &dyn Api) -> Result<Box<dyn Forge>, ErrorBody> {
    let cfg = |key: &str| api.config(key).as_str().unwrap_or_default().to_string();
    let kind = cfg("kind");
    if kind == "fake" {
        let (state, seed) = (cfg("fake_state"), cfg("fake_seed"));
        let fake =
            match (state.is_empty(), seed.is_empty()) {
                (false, _) => FakeForge::at(std::path::Path::new(&state)),
                (true, false) => FakeForge::from_seed(std::path::Path::new(&seed)),
                (true, true) => return Err(error(
                    "config",
                    "kind = \"fake\" needs fake_state (a file the fake keeps its state in) or fake_seed (read only)",
                )),
            };
        return fake.map(|f| Box::new(f) as Box<dyn Forge>).map_err(|e| wire_error(&e));
    }
    if kind != "gitea" && kind != "github" {
        return Err(error("config", format!("kind is {kind:?}; set it to gitea, github or fake")));
    }
    let base_url = cfg("base_url");
    let secret = cfg("token_secret");
    if base_url.is_empty() || secret.is_empty() {
        return Err(error("config", "set base_url and token_secret in this plugin's config section"));
    }
    // The token never leaves the core except through this audited call, once per invoke.
    let handle = api.secret(&secret).map_err(|e| error(&e.code, e.message))?;
    let token = api.call("secrets.reveal", json!({"handle": handle})).map_err(|e| error(&e.code, e.message))?;
    let token = token.as_str().or(token["value"].as_str()).unwrap_or_default().to_string();
    if token.is_empty() {
        return Err(error("config", format!("the secret {secret:?} has no value")));
    }
    let mut config = Config::new(&base_url, Box::new(move || Ok(token.clone())));
    if let Some(s) = api.config("timeout_s").as_u64().filter(|s| (1..=600).contains(s)) {
        config.timeout = Duration::from_secs(s);
    }
    let ca_file = cfg("ca_file");
    if !ca_file.is_empty() {
        config.ca_file = Some(ca_file.into());
    }
    let forge: Result<Box<dyn Forge>, ForgeError> = match kind.as_str() {
        "gitea" => Gitea::new(config).map(|f| Box::new(f) as Box<dyn Forge>),
        _ => GitHub::new(config).map(|f| Box::new(f) as Box<dyn Forge>),
    };
    forge.map_err(|e| wire_error(&e))
}

/// The plugin: one action per forge operation, no event handlers.
pub fn plugin() -> Handlers {
    let mut p = Handlers::new("forge");
    for op in rpc::OPS {
        p.action(op, move |args: &Value, api: &dyn Api| {
            let forge = forge_from_config(api)?;
            rpc::dispatch(forge.as_ref(), op, args).map_err(|e| wire_error(&e))
        });
    }
    p
}

/// Answer one line for the `fake-forge` binary: `{"op": ..., "args": {...}}`, or the wire's
/// `{"v":1,"id": ..., "invoke": ..., "args": {...}}`. Seeding and scripting operations are accepted
/// too. The answer has the wire's reply shape: `{"id", "result"}` or `{"id", "error": {code, message}}`.
pub fn fake_line(fake: &FakeForge, line: &str) -> Value {
    let Ok(msg) = serde_json::from_str::<Value>(line) else {
        return json!({"error": {"code": "bad_request", "message": "the line is not a JSON object"}});
    };
    let op = msg["op"].as_str().or(msg["invoke"].as_str()).unwrap_or_default();
    let args = msg.get("args").cloned().unwrap_or(json!({}));
    let result = fake.control(op, &args).unwrap_or_else(|| rpc::dispatch(fake, op, &args));
    let mut out = match result {
        Ok(v) => json!({"result": v}),
        Err(e) => json!({"error": wire_error(&e)}),
    };
    if let Some(id) = msg.get("id") {
        out["id"] = id.clone();
    }
    out
}
