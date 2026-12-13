//! The plugin host: one contract, three ways to load it.
//!
//! - built-in: a Rust value compiled into the binary, called directly;
//! - warm: a long-lived child process, one JSON line per message over stdio;
//! - on demand: a process started for one call.
//!
//! Subscribers to an event are called at once, each against its own deadline. A crash, a timeout
//! or a malformed reply is a [`Failure`]: the engine counts it as no opinion, or as a deny when the
//! plugin is required. The host refuses anything a plugin did not declare in its manifest.

use crate::grants;
use crate::manifest::{Manifest, Tier};
use crate::meter::{Call, Prices};
use crate::profile::Switch;
use crate::secrets::{self, Secrets};
use crate::util::{now_ms, Home};
use rita_sdk::{Api, ApiError, Plugin, Reply, Request};
use rita_store::{NewAudit, Store};
use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Write};
use std::path::PathBuf;
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{Receiver, RecvTimeoutError};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// A plugin compiled into the binary, with its manifest text.
#[derive(Clone)]
pub struct Builtin {
    pub manifest: &'static str,
    pub plugin: Arc<dyn Plugin>,
}

#[derive(Debug, Clone, PartialEq)]
pub enum Failure {
    Timeout,
    Crashed(String),
    /// The plugin answered with an error, or with something that is not a reply.
    Error(String),
    /// The plugin is enabled but could not be found or loaded.
    Missing(String),
}

impl std::fmt::Display for Failure {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Failure::Timeout => f.write_str("missed its deadline"),
            Failure::Crashed(why) => write!(f, "crashed ({why})"),
            Failure::Error(why) => write!(f, "returned an error ({why})"),
            Failure::Missing(why) => write!(f, "is not loaded ({why})"),
        }
    }
}

enum Runner {
    Builtin(Arc<dyn Plugin>),
    Warm(Mutex<Option<Proc>>),
    OnDemand,
    Missing(String),
}

/// One enabled plugin, as loaded for the active profile.
pub struct Entry {
    pub manifest: Manifest,
    pub dir: Option<PathBuf>,
    pub switch: Switch,
    pub required: bool,
    /// This plugin's `[config.<name>]` section from the profile.
    pub config: Value,
    runner: Runner,
}

impl Entry {
    pub fn builtin(manifest: Manifest, plugin: Arc<dyn Plugin>) -> Entry {
        Entry {
            manifest,
            dir: None,
            switch: Switch::Off,
            required: false,
            config: json!({}),
            runner: Runner::Builtin(plugin),
        }
    }

    pub fn external(manifest: Manifest, dir: PathBuf) -> Entry {
        let runner = if manifest.tier == Tier::Warm { Runner::Warm(Mutex::new(None)) } else { Runner::OnDemand };
        Entry { manifest, dir: Some(dir), switch: Switch::Off, required: false, config: json!({}), runner }
    }

    /// A placeholder for a plugin the profile enables but that cannot be loaded.
    pub fn missing(name: &str, why: String) -> Entry {
        let manifest = Manifest::parse(&format!("[plugin]\nname = {name:?}\nkinds = [\"guard\"]\nprotocol = 1\n"))
            .unwrap_or_else(|_| {
                Manifest::parse("[plugin]\nname = \"invalid\"\nkinds = [\"guard\"]\nprotocol = 1\n").unwrap()
            });
        Entry {
            manifest,
            dir: None,
            switch: Switch::Off,
            required: false,
            config: json!({}),
            runner: Runner::Missing(why),
        }
    }

    /// Keep the manifest (and so the subscriptions) but mark the plugin as unable to run.
    pub fn unavailable(mut self, why: String) -> Entry {
        self.runner = Runner::Missing(why);
        self
    }

    pub fn is_missing(&self) -> Option<&str> {
        match &self.runner {
            Runner::Missing(why) => Some(why),
            _ => None,
        }
    }

    pub fn is_external(&self) -> bool {
        matches!(self.runner, Runner::Warm(_) | Runner::OnDemand)
    }

    /// Start a warm plugin's process ahead of its first event.
    pub fn prestart(&self, home: &Home) {
        if let Runner::Warm(slot) = &self.runner {
            let mut slot = slot.lock().unwrap_or_else(|p| p.into_inner());
            if slot.is_none() {
                *slot = Proc::spawn(self, home).ok();
            }
        }
    }
}

/// What the host knows while a plugin answers one event: enough to serve its `api` calls.
pub struct Ctx<'a> {
    pub home: &'a Home,
    pub store: &'a dyn Store,
    pub secrets: &'a Secrets,
    pub prices: &'a Prices,
    /// Secrets the profile marks sign-only: `secrets.reveal` refuses them.
    pub sign_only: &'a [String],
}

struct CoreApi<'a> {
    ctx: &'a Ctx<'a>,
    entry: &'a Entry,
    session: &'a str,
    cwd: &'a str,
    /// What the plugin is answering: an event name, or `invoke`.
    doing: &'a str,
}

/// The secret that keys the masking scheme's tokens (`mask.tokens`).
const MASK_KEY: &str = "mask-key";

fn denied(what: &str, fix: &str) -> ApiError {
    ApiError { code: "capability_denied".into(), message: what.into(), fix: Some(fix.into()) }
}

impl CoreApi<'_> {
    fn declared_secret(&self, name: &str) -> Result<(), ApiError> {
        if self.entry.manifest.secrets.iter().any(|s| s == name) {
            return Ok(());
        }
        Err(denied(
            &format!("plugin {:?} did not declare the secret {name:?}", self.entry.manifest.name),
            &format!("add {name:?} to [capabilities] secrets in plugin.toml."),
        ))
    }

    /// The declared secret behind `args.handle`, and its value.
    fn secret<'v>(&self, args: &'v Value) -> Result<(&'v str, secrets::Secret), ApiError> {
        let name = secrets::name_of(args["handle"].as_str().unwrap_or_default())
            .ok_or_else(|| ApiError::new("bad_request", "not a secret handle"))?;
        self.declared_secret(name)?;
        let value = self.ctx.secrets.resolve(name).ok_or_else(|| ApiError {
            code: "not_found".into(),
            message: format!("no backend has the secret {name:?}"),
            fix: Some(format!(
                "set {} or add the file under the config directory's secrets/.",
                secrets::EnvBackend::var(name)
            )),
        })?;
        Ok((name, value))
    }

    /// One audit row naming the secret (never its value) or the grant asked about. Unrecorded use does not happen.
    fn record(&self, decision: &str, rule: &str, grant: &str, reason: &str) -> Result<(), ApiError> {
        let audit = NewAudit {
            ts_ms: now_ms(),
            session: self.session.into(),
            event: self.doing.into(),
            decision: decision.into(),
            rule: rule.into(),
            grant: grant.into(),
            reason: reason.into(),
            plugin: self.entry.manifest.name.clone(),
            ..NewAudit::default()
        };
        self.ctx.store.audit_append(&audit).map(|_| ()).map_err(|e| ApiError::new("audit", e.to_string()))
    }

    fn kv(&self, verb: &str, args: &Value) -> Result<Value, ApiError> {
        if !self.entry.manifest.store {
            return Err(denied(
                &format!("plugin {:?} did not declare store access", self.entry.manifest.name),
                "set store = true under [capabilities] in plugin.toml.",
            ));
        }
        let ns = format!("plugin:{}", self.entry.manifest.name);
        let key = args["key"].as_str().unwrap_or_default();
        let err = |e: rita_store::StoreError| ApiError::new("store", e.to_string());
        let parse = |s: String| serde_json::from_str(&s).unwrap_or(Value::Null);
        match verb {
            "store.get" => Ok(self.ctx.store.kv_get(&ns, key).map_err(err)?.map(parse).unwrap_or(Value::Null)),
            "store.put" => {
                self.ctx.store.kv_put(&ns, key, &args["value"].to_string(), now_ms()).map_err(err)?;
                Ok(Value::Null)
            }
            "store.delete" => self.ctx.store.kv_delete(&ns, key).map(|_| Value::Null).map_err(err),
            _ => {
                let rows = self.ctx.store.kv_list(&ns, args["prefix"].as_str().unwrap_or_default()).map_err(err)?;
                Ok(Value::Array(rows.into_iter().map(|(k, v)| json!({"key": k, "value": parse(v)})).collect()))
            }
        }
    }
}

impl Api for CoreApi<'_> {
    fn call(&self, verb: &str, args: Value) -> Result<Value, ApiError> {
        let m = &self.entry.manifest;
        match verb {
            "config.get" => Ok(match args["key"].as_str() {
                Some(key) => self.entry.config.get(key).cloned().unwrap_or(Value::Null),
                None => self.entry.config.clone(),
            }),
            "paths.get" => match args["name"].as_str().unwrap_or_default() {
                "state" => {
                    let dir = self.ctx.home.state.join("plugins").join(&m.name);
                    std::fs::create_dir_all(&dir).map_err(|e| ApiError::new("io", e.to_string()))?;
                    Ok(json!(dir))
                }
                "plugin" => Ok(json!(self.entry.dir)),
                "cwd" => Ok(json!(self.cwd)),
                other => Err(ApiError {
                    code: "bad_request".into(),
                    message: format!("unknown path {other:?}"),
                    fix: Some("use state, plugin or cwd.".into()),
                }),
            },
            "secrets.handle" => {
                let name = args["name"].as_str().unwrap_or_default();
                self.declared_secret(name)?;
                Ok(json!({"handle": secrets::handle(name), "available": self.ctx.secrets.resolve(name).is_some()}))
            }
            "secrets.reveal" => {
                let (name, value) = self.secret(&args)?;
                if self.ctx.sign_only.iter().any(|s| s == name) {
                    self.record("secret_denied", name, "", "")?;
                    return Err(denied(
                        &format!("the secret {name:?} is a sign-only key: its bytes never leave the core"),
                        "call secrets.sign with the handle and the bytes to sign; secrets.public_key gives verifiers the key.",
                    ));
                }
                // Every reveal is on the record, by name; the value never is.
                self.record("secret_revealed", name, "", "")?;
                Ok(json!(value.expose()))
            }
            "secrets.sign" | "secrets.public_key" => {
                let (name, value) = self.secret(&args)?;
                let seed = secrets::signing_seed(&value).ok_or_else(|| {
                    ApiError::new(
                        "bad_request",
                        format!("the secret {name:?} is not an ed25519 key (PKCS#8 PEM or 64 hex)"),
                    )
                })?;
                let key = crate::receipts::Signer::from_seed(seed);
                let mut out = json!({"key_id": key.key_id(), "public_key_hex": key.public_key()});
                if verb == "secrets.sign" {
                    let data = args["data_hex"]
                        .as_str()
                        .and_then(crate::receipts::unhex)
                        .ok_or_else(|| ApiError::new("bad_request", "data_hex must be the bytes to sign, as hex"))?;
                    self.record("secret_signed", name, "", "")?;
                    out["signature_hex"] = json!(key.sign_raw(&data));
                }
                Ok(out)
            }
            // Tokens of the masking scheme (proto/README.md, "Masking") under the `mask-key` secret,
            // else this plugin's `salt` setting. The key never leaves the core; only tokens do.
            "mask.tokens" => {
                self.declared_secret(MASK_KEY)?;
                let secret = self.ctx.secrets.resolve(MASK_KEY);
                let salt = self.entry.config["salt"].as_str().unwrap_or("rita");
                let mut key = secret.as_ref().map_or(salt, |s| s.expose()).as_bytes().to_vec();
                let scopes = args["scope"].as_array().cloned().unwrap_or_else(|| vec![args["scope"].clone()]);
                for scope in scopes.iter().filter_map(Value::as_str) {
                    key = crate::util::hmac_sha256(&key, format!("scope:{scope}").as_bytes()).to_vec();
                }
                let bad = || {
                    ApiError::new(
                        "bad_request",
                        "values must be [{\"kind\": \"EMAIL\", \"value\": \"...\"}], kind A-Z 0-9 _",
                    )
                };
                let kind_ok = |k: &str| {
                    k.starts_with(|c: char| c.is_ascii_uppercase())
                        && k.chars().all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || c == '_')
                };
                let mut tokens = Vec::new();
                for v in args["values"].as_array().ok_or_else(bad)? {
                    let (Some(kind), Some(value)) = (v["kind"].as_str().filter(|k| kind_ok(k)), v["value"].as_str())
                    else {
                        return Err(bad());
                    };
                    let digest =
                        crate::util::hmac_sha256(&key, format!("{kind}:{}", value.to_lowercase().trim()).as_bytes());
                    tokens.push(format!("<{kind}:{}>", rita_store::hex(&digest[..4])));
                }
                if secret.is_some() {
                    self.record("secret_masked", MASK_KEY, "", "")?;
                }
                Ok(json!({"tokens": tokens, "key": if secret.is_some() { MASK_KEY } else { "salt" }}))
            }
            "meter.record" => {
                if !m.meter {
                    return Err(denied(
                        &format!("plugin {:?} did not declare metering", m.name),
                        "set meter = true under [capabilities] in plugin.toml.",
                    ));
                }
                let call = Call {
                    session: self.session.into(),
                    plugin: m.name.clone(),
                    model: args["model"].as_str().unwrap_or_default().into(),
                    purpose: args["purpose"].as_str().unwrap_or_default().into(),
                    input_tokens: args["input_tokens"].as_u64().unwrap_or(0),
                    output_tokens: args["output_tokens"].as_u64().unwrap_or(0),
                    list_price: args["list_price"].as_bool().unwrap_or(false),
                };
                let (row, known) = self
                    .ctx
                    .prices
                    .record(self.ctx.store, call, now_ms())
                    .map_err(|e| ApiError::new("store", e.to_string()))?;
                Ok(json!({"usd": row.usd, "known_model": known}))
            }
            "meter.rows" => {
                if !m.meter {
                    return Err(denied(
                        &format!("plugin {:?} did not declare metering", m.name),
                        "set meter = true under [capabilities].",
                    ));
                }
                let rows = self.ctx.store.meter_rows(args["since_ms"].as_i64().unwrap_or(0), 0);
                Ok(json!(rows.map_err(|e| ApiError::new("store", e.to_string()))?))
            }
            "store.get" | "store.put" | "store.list" | "store.delete" => self.kv(verb, &args),
            // Is this named grant active for the session? If not, a request is opened for the operator.
            // Either way it is on the record. Asking can never loosen anything: only the operator approves.
            "grants.check" => {
                let name = args["name"].as_str().filter(|n| !n.is_empty());
                let name = name.ok_or_else(|| ApiError::new("bad_request", "grants.check needs a grant name"))?;
                let err = |e: rita_store::StoreError| ApiError::new("store", e.to_string());
                let (now, rule) = (now_ms(), format!("{}.{}", m.name, self.doing));
                let reason = args["reason"].as_str().unwrap_or_default();
                let active = grants::active(self.ctx.store, name, self.session, now).map_err(err)?;
                let (decision, out) = match active {
                    Some(g) => ("granted", json!({"active": true, "id": g.id})),
                    None => {
                        let g = grants::request(self.ctx.store, name, self.session, &rule, reason, now).map_err(err)?;
                        ("ask", json!({"active": false, "request": g.id}))
                    }
                };
                self.record(decision, &rule, name, reason)?;
                Ok(out)
            }
            other => Err(ApiError {
                code: "unknown_verb".into(),
                message: format!("{other:?} is not an api verb of protocol {}", rita_sdk::PROTOCOL),
                fix: Some("see proto/README.md for the verbs.".into()),
            }),
        }
    }
}

/// A running plugin process and the lines it has written.
struct Proc {
    child: Child,
    stdin: ChildStdin,
    lines: Receiver<String>,
}

impl Drop for Proc {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

impl Proc {
    fn spawn(entry: &Entry, home: &Home) -> Result<Proc, Failure> {
        let dir = entry.dir.clone().unwrap_or_default();
        let argv = &entry.manifest.command;
        let first = argv.first().ok_or_else(|| Failure::Missing("no command".into()))?;
        let program = if first.contains('/') { dir.join(first) } else { PathBuf::from(first) };
        let mut cmd = Command::new(program);
        cmd.args(&argv[1..]).current_dir(&dir).stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::inherit());
        // Plugins get their settings and secrets through the api, not from the environment.
        cmd.env_clear();
        for key in ["PATH", "HOME", "LANG", "TMPDIR"] {
            if let Some(v) = std::env::var_os(key) {
                cmd.env(key, v);
            }
        }
        if let Some(sdk) = home.sdk_python() {
            cmd.env("PYTHONPATH", sdk);
        }
        cmd.env("PYTHONUNBUFFERED", "1").env("PYTHONDONTWRITEBYTECODE", "1");
        cmd.env("RITA_PLUGIN", &entry.manifest.name).env("RITA_PROTOCOL", rita_sdk::PROTOCOL.to_string());
        let mut child = cmd.spawn().map_err(|e| Failure::Crashed(format!("cannot start {first:?}: {e}")))?;
        let stdin = child.stdin.take().expect("piped");
        let stdout = child.stdout.take().expect("piped");
        let (tx, lines) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            for line in BufReader::new(stdout).lines() {
                let Ok(line) = line else { break };
                if tx.send(line).is_err() {
                    break;
                }
            }
        });
        Ok(Proc { child, stdin, lines })
    }

    /// Send one request and serve the plugin's api calls until its reply arrives or time runs out.
    fn call(&mut self, id: &str, line: String, api: &dyn Api, deadline: Instant) -> Result<Reply, Failure> {
        let mut send = |text: String| {
            writeln!(self.stdin, "{text}").and_then(|_| self.stdin.flush()).map_err(|e| Failure::Crashed(e.to_string()))
        };
        send(line)?;
        loop {
            let left = deadline.saturating_duration_since(Instant::now());
            let line = match self.lines.recv_timeout(left) {
                Ok(l) => l,
                Err(RecvTimeoutError::Timeout) => return Err(Failure::Timeout),
                Err(RecvTimeoutError::Disconnected) => return Err(Failure::Crashed("the process exited".into())),
            };
            let v: Value = serde_json::from_str(&line).map_err(|e| Failure::Error(format!("not JSON: {e}")))?;
            if let Some(verb) = v["api"].as_str() {
                let answer = match api.call(verb, v["args"].clone()) {
                    Ok(value) => json!({"api_reply": v["id"], "ok": true, "value": value}),
                    Err(error) => json!({"api_reply": v["id"], "ok": false, "error": error}),
                };
                send(answer.to_string())?;
                continue;
            }
            // A reply to an earlier request that timed out: skip it.
            if v["id"].as_str().is_some_and(|got| got != id) {
                continue;
            }
            let reply: Reply = serde_json::from_value(v).map_err(|e| Failure::Error(format!("not a reply: {e}")))?;
            return match &reply.error {
                Some(err) => Err(Failure::Error(format!("{}: {}", err.code, err.message))),
                None => Ok(reply),
            };
        }
    }
}

/// The result of calling one plugin for one event.
pub struct Called<'a> {
    pub entry: &'a Entry,
    pub result: Result<Reply, Failure>,
    pub wall: Duration,
}

fn call_one<'a>(entry: &'a Entry, req: &Request, ctx: &Ctx) -> Called<'a> {
    let start = Instant::now();
    let api = CoreApi { ctx, entry, session: &req.session, cwd: req.cwd(), doing: req.event.as_str() };
    let line = || serde_json::to_string(req).map_err(|e| Failure::Error(e.to_string()));
    let deadline = start + Duration::from_millis(entry.manifest.deadline_ms);
    let result = match &entry.runner {
        Runner::Missing(why) => Err(Failure::Missing(why.clone())),
        Runner::Builtin(plugin) => std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| plugin.handle(req, &api)))
            .map_err(|_| Failure::Crashed("panic".into())),
        Runner::Warm(slot) => {
            let mut slot = slot.lock().unwrap_or_else(|p| p.into_inner());
            if slot.is_none() {
                match Proc::spawn(entry, ctx.home) {
                    Ok(p) => *slot = Some(p),
                    Err(e) => return Called { entry, result: Err(e), wall: start.elapsed() },
                }
            }
            let result = line().and_then(|l| slot.as_mut().expect("spawned").call(&req.id, l, &api, deadline));
            // After a timeout or a crash the stream is in an unknown state: drop the process and
            // start a fresh one on the next event.
            if matches!(result, Err(Failure::Timeout | Failure::Crashed(_))) {
                *slot = None;
            }
            result
        }
        Runner::OnDemand => {
            line().and_then(|l| Proc::spawn(entry, ctx.home).and_then(|mut p| p.call(&req.id, l, &api, deadline)))
        }
    };
    Called { entry, result, wall: start.elapsed() }
}

/// Call every subscriber of an event. Built-ins run inline (they cost microseconds); external
/// plugins run in parallel so one slow plugin never delays another.
pub fn dispatch<'a>(subscribers: &[&'a Entry], req: &Request, ctx: &Ctx) -> Vec<Called<'a>> {
    let (external, inline): (Vec<&Entry>, Vec<&Entry>) = subscribers.iter().partition(|e| e.is_external());
    let mut out: Vec<Called> = inline.into_iter().map(|e| call_one(e, req, ctx)).collect();
    if external.len() <= 1 {
        out.extend(external.into_iter().map(|e| call_one(e, req, ctx)));
    } else {
        std::thread::scope(|scope| {
            let handles: Vec<_> = external.into_iter().map(|e| scope.spawn(move || call_one(e, req, ctx))).collect();
            out.extend(handles.into_iter().filter_map(|h| h.join().ok()));
        });
    }
    out
}

/// Run one declared action of a plugin. External plugins get a fresh process per invocation, so a
/// long action never holds up the event path.
pub fn invoke(entry: &Entry, inv: &rita_sdk::Invoke, deadline_ms: u64, ctx: &Ctx) -> Result<Value, Failure> {
    let api = CoreApi { ctx, entry, session: &inv.session, cwd: "", doing: "invoke" };
    let deadline = Instant::now() + Duration::from_millis(deadline_ms);
    match &entry.runner {
        Runner::Missing(why) => Err(Failure::Missing(why.clone())),
        Runner::Builtin(plugin) => {
            std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| plugin.invoke(&inv.invoke, &inv.args, &api)))
                .map_err(|_| Failure::Crashed("panic".into()))?
                .map_err(|e| Failure::Error(format!("{}: {}", e.code, e.message)))
        }
        Runner::Warm(_) | Runner::OnDemand => {
            let line = serde_json::to_string(inv).map_err(|e| Failure::Error(e.to_string()))?;
            let reply = Proc::spawn(entry, ctx.home)?.call(&inv.id, line, &api, deadline)?;
            reply.result.ok_or_else(|| Failure::Error("the reply has no result".into()))
        }
    }
}
