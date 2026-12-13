//! `rita console`: serve the console over this instance's store.
//!
//! The console crate knows nothing about the core; `StoreData` below is its view of this instance:
//! the audit record, the grant store, the meter and plugin usage from `rita_store`, and the rules,
//! plugins and dials from the engine's `inspect` report (the daemon's when one is running).
//! Decisions made in the console take the same path as `rita grant`: one compare-and-set on the
//! grant's status, a signed receipt for approvals, and an audit row.

use crate::app;
use clap::{Arg, ArgAction, ArgMatches, Command};
use rita_console::data::{
    ActivityQuery, ActivityRecord, ConsoleData, Dial, EvalRun, EvalScenario, EvalSuite, Evals, Grant, GrantEvent, ImproveStep,
    PluginRow, PolicyChange, PolicyState, ResourceRow, RuleRow, SpendRow, Usage,
};
use rita_core::{operator, receipts::Signer, util, Engine, Home};
use rita_store::{AuditQuery, NewAudit, Store};
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

pub fn command() -> Command {
    let many = |name: &'static str, value: &'static str, help: &'static str| {
        Arg::new(name).long(name).value_name(value).action(ArgAction::Append).help(help)
    };
    Command::new("console")
        .about("Serve the console: activity, grants, rules, usage, dials, evals, plugins")
        .long_about(
            "Serve the console. It listens on 127.0.0.1 or ::1, or on this node's tailnet address as `tailscale ip` \
             reports it; any other address stops it from starting. Reading is open to this machine and to allowed \
             tailnet users. Approving, denying, revoking and moving a dial need the operator token: sign in at /login.",
        )
        .arg(Arg::new("bind").long("bind").value_name("IP:PORT").default_value(rita_console::DEFAULT_BIND))
        .arg(many("allow-user", "LOGIN", "Tailnet login that may use the console from another node"))
        .arg(many("allow-tag", "TAG", "Tailnet tag that may use the console from a tagged node"))
        .arg(many("host", "NAME[:PORT]", "Extra Host name to answer to, such as the name `tailscale serve` publishes"))
}

pub fn run(m: &ArgMatches) -> i32 {
    let bind = m.get_one::<String>("bind").expect("defaulted");
    let Ok(addr) = bind.parse() else {
        eprintln!("rita: --bind {bind:?} is not an IP address and port. Fix: use 127.0.0.1:<port> or this node's tailnet address.");
        return 2;
    };
    let list = |name: &str| m.get_many::<String>(name).map(|v| v.cloned().collect()).unwrap_or_default();
    let mut cfg = rita_console::Config::new(addr);
    cfg.allow_users = list("allow-user");
    cfg.allow_tags = list("allow-tag");
    cfg.extra_hosts = list("host");
    // One operator token for the console and `rita grant`.
    cfg.token_path = operator::token_path();
    // The bind rule runs first: a refused address must not even open the store.
    if let Err(e) = rita_console::check_bind(&addr) {
        eprintln!("rita: {e}");
        return 2;
    }
    let home = app::home();
    let store = match app::open_store(&home) {
        Ok(s) => s,
        Err(e) => return app::fail(e),
    };
    let data = Arc::new(StoreData { home, store, engine: Mutex::new(None) });
    match rita_console::start(cfg, data, rita_console::discover_tailscale()) {
        Ok(running) => {
            // The readiness line: printed only once the socket is listening.
            println!("rita console: listening on http://{}", running.addr);
            let _ = std::io::stdout().flush();
            running.wait();
            0
        }
        Err(e) => {
            eprintln!("rita: {e}");
            e.exit_code()
        }
    }
}

struct StoreData {
    home: Home,
    store: Arc<dyn Store>,
    /// Used for `inspect` only when no daemon answers.
    engine: Mutex<Option<Engine>>,
}

fn s(v: &Value) -> String {
    v.as_str().map(str::to_string).unwrap_or_default()
}

fn strings(v: &Value) -> Vec<String> {
    v.as_array().into_iter().flatten().filter_map(|x| x.as_str().map(str::to_string)).collect()
}

fn from_store(g: rita_store::Grant) -> Grant {
    Grant {
        id: g.id,
        name: g.name,
        session: g.session,
        status: g.status,
        rule: g.rule,
        reason: g.reason,
        requested_ms: g.requested_ms,
        requested_scope: g.requested_scope,
        requested_duration_ms: g.requested_duration_ms,
        decided_ms: g.decided_ms,
        expires_ms: g.expires_ms,
        decided_by: g.decided_by,
        receipt: g.receipt,
    }
}

fn to_store(g: &Grant) -> rita_store::Grant {
    rita_store::Grant {
        id: g.id.clone(),
        name: g.name.clone(),
        session: g.session.clone(),
        status: g.status.clone(),
        rule: g.rule.clone(),
        reason: g.reason.clone(),
        requested_ms: g.requested_ms,
        decided_ms: g.decided_ms,
        expires_ms: g.expires_ms,
        decided_by: g.decided_by.clone(),
        receipt: g.receipt.clone(),
        requested_scope: g.requested_scope.clone(),
        requested_duration_ms: g.requested_duration_ms,
    }
}

impl StoreData {
    /// The engine's report: the daemon's when it answers, else from an engine in this process
    /// (external plugins then show as not loaded, as `rita inspect` does).
    fn inspect(&self) -> Result<Value, String> {
        if let Some(reply) = app::ask_daemon(&self.home, &json!({"op": "inspect"}), Duration::from_secs(10)) {
            return if reply["ok"] == true { Ok(reply["inspect"].clone()) } else { Err(reply["error"].to_string()) };
        }
        let mut slot = self.engine.lock().unwrap_or_else(|p| p.into_inner());
        if slot.is_none() {
            *slot = Some(app::engine(self.home.clone(), false, "console")?);
        }
        let engine = slot.as_ref().expect("just set");
        engine.reload_if_changed();
        Ok(engine.inspect())
    }

    /// Have the files compared with the approved policy now: by the daemon, or by this process's
    /// engine when no daemon answers.
    fn reload(&self) {
        if app::ask_daemon(&self.home, &json!({"op": "reload"}), Duration::from_secs(10)).is_none() {
            if let Some(engine) = self.engine.lock().unwrap_or_else(|p| p.into_inner()).as_ref() {
                engine.reload();
            }
        }
    }

    /// The active profile's own `profile.toml`, found as the core finds it. A profile that ships
    /// with rita is not edited from the console.
    fn profile_file(&self, name: &str) -> Result<PathBuf, String> {
        let dirs = self.home.profile_dirs();
        let dir = dirs.iter().map(|d| d.join(name)).find(|d| d.join("profile.toml").is_file()).ok_or(format!(
            "the profile {name} was not found, so the dial cannot be saved. Fix: check `rita profile show`."
        ))?;
        if self.home.root.as_ref().is_some_and(|root| dir.starts_with(root)) {
            return Err(format!(
                "the profile {name} ships with rita ({}), and the console does not edit shipped files. Fix: copy that \
                 directory to {} (it is found first) and move the dial there.",
                dir.display(),
                self.home.config.join("profiles").join(name).display()
            ));
        }
        Ok(dir.join("profile.toml"))
    }
}

/// Plugin actions whose runs are graded or gated, for the Evals page.
const GRADED: &[&str] = &["review.run", "gate.evaluate", "scout.eval"];

fn dial_of(name: &str, value: &Value) -> Dial {
    let shown = value.as_str().map(str::to_string).unwrap_or_else(|| value.to_string());
    let free = value.is_string() || value.is_number() || value.is_boolean();
    let changes = if name.starts_with("budget_") {
        "From the profile's [dials]. Lowering it tightens and applies at once; the console never raises it."
    } else if free {
        "From the profile's [dials]. The core cannot rank this value, so any change counts as loosening and waits \
         for the operator's approval on the Policy page."
    } else {
        "From the profile's [dials]. A list or a table: changed in the profile, not here."
    };
    Dial {
        name: name.to_string(),
        keys: vec![(format!("dials.{name}"), shown.clone())],
        value: shown,
        changes: changes.into(),
        free,
        ..Dial::default()
    }
}

/// `value` as the TOML type the dial has now: a number stays a number.
fn typed(name: &str, current: &Value, value: &str) -> Result<toml::Value, String> {
    let bad = |kind: &str| format!("{name} is {kind} and {value:?} is not. Fix: send {kind}.");
    Ok(match current {
        Value::Number(n) if n.is_i64() || n.is_u64() => match value.parse::<i64>() {
            Ok(i) => toml::Value::Integer(i),
            Err(_) => toml::Value::Float(value.parse::<f64>().ok().filter(|f| f.is_finite()).ok_or_else(|| bad("a number"))?),
        },
        Value::Number(_) => toml::Value::Float(value.parse::<f64>().ok().filter(|f| f.is_finite()).ok_or_else(|| bad("a number"))?),
        Value::Bool(_) => toml::Value::Boolean(value.parse().map_err(|_| bad("true or false"))?),
        Value::String(_) => toml::Value::String(value.to_string()),
        _ => return Err(format!("{name} is a list or a table. Fix: edit it in the profile, in the operator's terminal.")),
    })
}

/// One TOML scalar as it is written in a file. Strings use JSON's escapes, which TOML shares.
fn scalar(v: &toml::Value) -> String {
    match v {
        toml::Value::Integer(i) => i.to_string(),
        toml::Value::Float(f) if f.fract() == 0.0 && f.abs() < 1e15 => format!("{f:.1}"),
        toml::Value::Float(f) => f.to_string(),
        toml::Value::Boolean(b) => b.to_string(),
        toml::Value::String(s) => Value::String(s.clone()).to_string(),
        other => format!("{other:?}"),
    }
}

/// Set `key` in the `[dials]` table of a profile's text, keeping every other line as it is. The
/// result is parsed back and must differ from the original in that one value only.
fn set_dial(text: &str, key: &str, value: &toml::Value) -> Result<String, String> {
    let refuse = |why: &str| format!("the profile could not be edited safely ({why}). Fix: edit [dials] in the profile by hand.");
    if key.is_empty() || !key.chars().all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-') {
        return Err(refuse("the dial's name is not a bare key"));
    }
    let line = format!("{key} = {}\n", scalar(value));
    let mut out: Vec<String> = text.split_inclusive('\n').map(str::to_string).collect();
    if out.last().is_some_and(|l| !l.ends_with('\n')) {
        out.last_mut().expect("checked").push('\n');
    }
    let (mut section, mut header, mut found) = (String::new(), None, false);
    for (i, l) in out.iter_mut().enumerate() {
        let trimmed = l.trim();
        if trimmed.starts_with('[') {
            section = trimmed.trim_start_matches('[').split(']').next().unwrap_or_default().trim().to_string();
            if section == "dials" && header.is_none() {
                header = Some(i);
            }
            continue;
        }
        let names_key = trimmed.strip_prefix(key).is_some_and(|rest| rest.trim_start().starts_with('='));
        if section == "dials" && names_key && !found {
            *l = line.clone();
            found = true;
        }
    }
    match (found, header) {
        (true, _) => {}
        (false, Some(h)) => out.insert(h + 1, line),
        (false, None) => out.push(format!("\n[dials]\n{line}")),
    }
    let after = out.concat();
    let parse = |s: &str| s.parse::<toml::Table>().map_err(|e| refuse(&e.to_string()));
    let mut want = parse(text)?;
    let dials = want.entry("dials").or_insert_with(|| toml::Value::Table(toml::Table::new()));
    dials.as_table_mut().ok_or_else(|| refuse("dials is not a table"))?.insert(key.into(), value.clone());
    if parse(&after)? != want {
        return Err(refuse("the edit would change more than the one value"));
    }
    Ok(after)
}

/// Replace a file in one step, so the engine never reads half of it.
fn save(file: &Path, text: &str) -> Result<(), String> {
    let tmp = file.with_extension("toml.console-tmp");
    std::fs::write(&tmp, text).and_then(|()| std::fs::rename(&tmp, file)).map_err(|e| {
        let _ = std::fs::remove_file(&tmp);
        format!("{} could not be written ({e}); nothing was changed. Fix: check the file's permissions.", file.display())
    })
}

fn num(v: &Value) -> Option<f64> {
    v.as_f64()
}

fn suite(plugin: &str, file: &Path) -> Result<EvalSuite, String> {
    let text = std::fs::read_to_string(file).map_err(|e| format!("{}: {e}", file.display()))?;
    let v: Value = serde_json::from_str(&text).map_err(|e| format!("{} is not JSON: {e}", file.display()))?;
    let scenarios = v["scenarios"].as_object().cloned().unwrap_or_default();
    Ok(EvalSuite {
        name: format!("{plugin} scenario rig"),
        source: file.display().to_string(),
        model: s(&v["model"]),
        judge: v["judge"] == true,
        total: num(&v["total"]),
        usd: num(&v["usd"]),
        note: [s(&v["what"]), s(&v["not_measured"])].into_iter().filter(|n| !n.is_empty()).collect::<Vec<_>>().join(" "),
        scenarios: scenarios
            .iter()
            .map(|(id, c)| EvalScenario {
                id: id.clone(),
                passed: c["passed"] == true,
                score: num(&c["score"]).unwrap_or(0.0),
                route: s(&c["route"]),
                layer: s(&c["layer"]),
                outcome: s(&c["outcome"]),
                usd: num(&c["usd"]),
                failed_checks: strings(&c["failed_checks"]),
            })
            .collect(),
    })
}

fn step(d: &Value) -> ImproveStep {
    let deltas = d["deltas"].as_object().cloned().unwrap_or_default();
    ImproveStep {
        at: s(&d["at"]),
        candidate: s(&d["candidate"]),
        kind: s(&d["kind"]),
        verdict: s(&d["verdict"]),
        reason: s(&d["reason"]),
        before: num(&d["before"]),
        after: num(&d["after"]),
        deltas: deltas.iter().map(|(k, v)| (k.clone(), num(v).unwrap_or(0.0))).collect(),
        gate_failed: strings(&d["gate_scenarios_failed"]),
    }
}

impl ConsoleData for StoreData {
    fn activity(&self, q: &ActivityQuery) -> Result<Vec<ActivityRecord>, String> {
        let query = AuditQuery {
            after_seq: q.after_seq,
            session: q.session.clone(),
            decision: q.decision.clone(),
            limit: q.limit,
            newest: q.newest,
        };
        let rows = self.store.audit_query(&query).map_err(|e| e.to_string())?;
        let mut places: BTreeMap<String, (String, String)> = BTreeMap::new();
        for r in &rows {
            if !r.body.session.is_empty() && !places.contains_key(&r.body.session) {
                places.insert(r.body.session.clone(), crate::sessions::place(&*self.store, &r.body.session));
            }
        }
        Ok(rows
            .into_iter()
            .map(|r| ActivityRecord {
                device: places.get(&r.body.session).map(|p| p.0.clone()).unwrap_or_default(),
                repo: places.get(&r.body.session).map(|p| p.1.clone()).unwrap_or_default(),
                seq: r.seq,
                ts_ms: r.body.ts_ms,
                session: r.body.session,
                event: r.body.event,
                tool: r.body.tool,
                decision: r.body.decision,
                rule: r.body.rule,
                layer: r.body.layer,
                plugin: r.body.plugin,
                grant: r.body.grant,
                reason: r.body.reason,
            })
            .collect())
    }

    fn grants(&self, status: Option<&str>) -> Result<Vec<Grant>, String> {
        Ok(self.store.grant_list(status).map_err(|e| e.to_string())?.into_iter().map(from_store).collect())
    }

    fn grant(&self, id: &str) -> Result<Option<Grant>, String> {
        Ok(self.store.grant_get(id).map_err(|e| e.to_string())?.map(from_store))
    }

    fn grant_decide(&self, grant: &Grant, from_status: &str, event: GrantEvent) -> Result<Grant, String> {
        let now = util::now_ms();
        let before = self.store.grant_get(&grant.id).map_err(|e| e.to_string())?.ok_or("the grant is gone")?;
        let mut g = to_store(grant);
        if event == GrantEvent::Approved {
            let signer = Signer::load_or_create(&self.home.receipt_key()).map_err(|e| e.to_string())?;
            let body = json!({"id": g.id, "name": g.name, "session": g.session, "expires_ms": g.expires_ms, "by": g.decided_by});
            let receipt = signer.sign("grant_approved", g.id.as_bytes(), body, now);
            g.receipt = serde_json::to_string(&receipt).map_err(|e| e.to_string())?;
        }
        if !self.store.grant_decide(&g, from_status).map_err(|e| e.to_string())? {
            return Err(format!("grant {} is no longer {from_status}: it was decided elsewhere first", g.id));
        }
        let decision = match event {
            GrantEvent::Approved => "grant_approved",
            GrantEvent::Denied => "grant_denied",
            GrantEvent::Revoked => "grant_revoked",
        };
        let row = NewAudit {
            ts_ms: now,
            session: g.session.clone().unwrap_or_default(),
            event: "grant".into(),
            decision: decision.into(),
            rule: g.rule.clone(),
            grant: g.name.clone(),
            reason: format!("grant {} by {} in the console", g.id, g.decided_by),
            detail: json!({"expires_ms": g.expires_ms, "via": "console"}).to_string(),
            ..Default::default()
        };
        if let Err(e) = self.store.audit_append(&row) {
            // No record, no decision: put the grant back as it was.
            let undone = self.store.grant_decide(&before, &g.status).unwrap_or(false);
            let state = if undone { "the decision was undone" } else { "the decision could NOT be undone; run `rita grant revoke`" };
            return Err(format!("the audit record cannot be written ({e}); {state}"));
        }
        Ok(from_store(g))
    }

    fn policy(&self) -> Result<PolicyState, String> {
        let report = self.inspect()?;
        let change = report["pending"].as_object().map(|c| PolicyChange {
            id: s(&c["id"]),
            status: s(&c["status"]),
            opened_ms: c["opened_ms"].as_i64().unwrap_or(0),
            diff: c["diff"].as_array().into_iter().flatten().map(s).collect(),
        });
        Ok(PolicyState { held: report["held"].as_str().map(str::to_string), change })
    }

    /// The console has checked the operator token; the change is recorded and applied as
    /// `rita policy approve` does it.
    fn policy_decide(&self, id: &str, approve: bool, by: &str) -> Result<(), String> {
        super::policy::decide(&*self.store, Some(id), approve, &format!("{by} in the console"))?;
        let _ = app::ask_daemon(&self.home, &json!({"op": "reload"}), Duration::from_secs(10));
        if let Some(engine) = self.engine.lock().unwrap_or_else(|p| p.into_inner()).as_ref() {
            engine.reload();
        }
        Ok(())
    }

    fn rules(&self) -> Result<Vec<RuleRow>, String> {
        let report = self.inspect()?;
        Ok(report["rules"]
            .as_array()
            .into_iter()
            .flatten()
            .map(|r| {
                let (layer, source, grant) = (s(&r["layer"]), s(&r["source"]), s(&r["grant"]));
                RuleRow {
                    id: s(&r["id"]),
                    hash: s(&r["hash"]),
                    // A rule that names a grant asks; every other rule denies.
                    decision: if grant.is_empty() { "deny".into() } else { "ask".into() },
                    plugin: if layer == "plugin" { source.clone() } else { String::new() },
                    layer,
                    source,
                    grant,
                    // One device: there is no fleet to compare hashes across yet.
                    ..RuleRow::default()
                }
            })
            .collect())
    }

    fn usage(&self) -> Result<Usage, String> {
        let mut spend: BTreeMap<(String, String, String, String), SpendRow> = BTreeMap::new();
        for m in self.store.meter_rows(0, 20_000).map_err(|e| e.to_string())? {
            let day = util::day(m.ts_ms);
            let row = spend.entry((day.clone(), m.plugin.clone(), m.model.clone(), m.purpose.clone())).or_insert_with(|| SpendRow {
                day,
                plugin: m.plugin.clone(),
                model: m.model.clone(),
                purpose: m.purpose.clone(),
                list_price: true,
                ..SpendRow::default()
            });
            row.input_tokens += m.input_tokens;
            row.output_tokens += m.output_tokens;
            match m.usd {
                Some(usd) => row.usd += usd,
                None => row.unpriced_calls += 1,
            }
            row.list_price &= m.list_price;
        }
        let resources = self
            .store
            .usage_list()
            .map_err(|e| e.to_string())?
            .into_iter()
            .map(|u| ResourceRow {
                day: u.day,
                plugin: u.plugin,
                calls: u.calls,
                wall_us_total: u.wall_us_total,
                wall_us_max: u.wall_us_max,
                timeouts: u.timeouts,
                errors: u.errors,
                // The core measures wall time per plugin call; CPU and memory are not measured yet.
                cpu_ms: None,
                peak_rss_kb: None,
            })
            .collect();
        Ok(Usage { spend: spend.into_values().collect(), resources })
    }

    fn dials(&self) -> Result<Vec<Dial>, String> {
        let report = self.inspect()?;
        let dials = report["profile"]["dials"].as_object().cloned().unwrap_or_default();
        Ok(dials.iter().map(|(name, value)| dial_of(name, value)).collect())
    }

    /// A dial move is a profile edit: audited here, saved to the active profile's own file, then
    /// judged by the engine's policy check like any saved edit. Tightening applies at once;
    /// loosening is held as the pending change until the operator approves it.
    fn dial_set(&self, name: &str, value: &str, by: &str) -> Result<Dial, String> {
        let report = self.inspect()?;
        let profile = report["profile"]["name"].as_str().ok_or(
            "no profile is active, so there is no [dials] table to change. Fix: activate a profile with `rita profile use`.",
        )?;
        let current = report["profile"]["dials"].get(name).cloned().ok_or(format!(
            "the active profile {profile} has no dial {name}. Fix: add it to [dials] in the profile, in the operator's terminal."
        ))?;
        let new = typed(name, &current, value)?;
        let file = self.profile_file(profile)?;
        let before = std::fs::read_to_string(&file).map_err(|e| format!("{}: {e}", file.display()))?;
        let after = set_dial(&before, name, &new)?;
        let row = NewAudit {
            ts_ms: util::now_ms(),
            event: "policy".into(),
            decision: "dial_requested".into(),
            rule: format!("dial {name}"),
            reason: format!("dial {name}: {current} -> {} by {by} in the console; the policy check applies it or holds it", scalar(&new)),
            detail: json!({"dial": name, "from": current, "to": value, "profile": profile, "via": "console"}).to_string(),
            ..Default::default()
        };
        self.store.audit_append(&row).map_err(|e| format!("the audit record cannot be written ({e}); nothing was changed"))?;
        save(&file, &after)?;
        self.reload();
        let report = self.inspect()?;
        let waits = report["pending"]["diff"]
            .as_array()
            .is_some_and(|d| d.iter().any(|l| l.as_str().is_some_and(|l| l.contains(&format!("dial {name}:")))));
        if let (Some(why), false) = (report["held"].as_str(), waits) {
            // Not a loosening that waits: the profile no longer loads. Put the file back.
            save(&file, &before)?;
            self.reload();
            return Err(format!("with {name} = {} the profile does not load ({why}), so the edit was undone. Fix: choose another value.", scalar(&new)));
        }
        let now = report["profile"]["dials"].get(name).cloned().unwrap_or(current);
        Ok(dial_of(name, &now))
    }

    fn evals(&self) -> Result<Evals, String> {
        let mut e = Evals::default();
        let mut seen = std::collections::BTreeSet::new();
        for dir in self.home.plugin_dirs() {
            let mut found: Vec<PathBuf> = std::fs::read_dir(&dir).into_iter().flatten().flatten().map(|d| d.path()).collect();
            found.sort();
            for plugin in found {
                let file = plugin.join("evalrig/baseline.json");
                let name = plugin.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
                if file.is_file() && seen.insert(name.clone()) {
                    e.suites.push(suite(&name, &file)?);
                }
            }
        }
        let learn_dir = self.home.state.join("plugins");
        let mut found: Vec<PathBuf> = std::fs::read_dir(&learn_dir).into_iter().flatten().flatten().map(|d| d.path()).collect();
        found.sort();
        for file in found.iter().map(|d| d.join("decisions.jsonl")).filter(|f| f.is_file()) {
            let text = std::fs::read_to_string(&file).map_err(|err| format!("{}: {err}", file.display()))?;
            let rows = text.lines().filter_map(|l| serde_json::from_str::<Value>(l).ok());
            e.history.extend(rows.filter(|d| d["schema"] == "learn.decision/v1").map(|d| step(&d)));
        }
        let q = AuditQuery { limit: 20_000, newest: true, ..AuditQuery::default() };
        let rows = self.store.audit_query(&q).map_err(|err| err.to_string())?;
        let graded = rows.into_iter().filter(|r| r.body.event == "invoke" && GRADED.contains(&r.body.tool.as_str()));
        e.runs = graded
            .map(|r| EvalRun {
                seq: r.seq,
                ts_ms: r.body.ts_ms,
                session: r.body.session,
                tool: r.body.tool,
                decision: r.body.decision,
                reason: r.body.reason,
            })
            .collect();
        e.runs.drain(..e.runs.len().saturating_sub(200));
        if e.suites.is_empty() {
            e.missing.push("No installed plugin ships scenario scores (`<plugin>/evalrig/baseline.json`).".into());
        } else {
            e.missing.push(
                "Scenario scores are each rig's committed baseline, not a live run: a `scout.eval` run returns its scores \
                 to the caller and stores none. Run the rig with `rita test scout`."
                    .into(),
            );
        }
        if e.history.is_empty() {
            e.missing.push(
                "No improve history: the learn plugin has scored no candidate here. It scores only when it is enabled \
                 and [config.learn] scorer_command names a scenario runner."
                    .into(),
            );
        }
        e.missing.push(
            "Graded runs show that a review, gate or rig run happened and how the core decided it, not its verdict or \
             score: those are returned to the caller (a review's signed receipt) and not stored."
                .into(),
        );
        Ok(e)
    }

    fn plugins(&self) -> Result<Vec<PluginRow>, String> {
        let report = self.inspect()?;
        let mut rows: Vec<PluginRow> = report["plugins"]
            .as_array()
            .into_iter()
            .flatten()
            .map(|p| {
                let (state, m, caps) = (s(&p["state"]), &p["measured"], &p["capabilities"]);
                let (timeouts, errors) = (m["timeouts"].as_u64().unwrap_or(0), m["errors"].as_u64().unwrap_or(0));
                let mut capabilities = vec![format!("events: {}", strings(&p["events"]).join(", "))];
                for key in ["secrets", "network", "writes"] {
                    let items = strings(&caps[key]);
                    if !items.is_empty() {
                        capabilities.push(format!("{key}: {}", items.join(", ")));
                    }
                }
                for key in ["store", "meter"] {
                    if caps[key] == true {
                        capabilities.push(key.to_string());
                    }
                }
                let (health, health_detail) = if state != "loaded" {
                    ("failing".to_string(), state)
                } else if timeouts + errors > 0 || m["over_deadline"] == true {
                    ("degraded".to_string(), format!("{timeouts} timeouts, {errors} errors"))
                } else {
                    ("ok".to_string(), format!("{} calls", m["calls"].as_u64().unwrap_or(0)))
                };
                PluginRow {
                    name: s(&p["name"]),
                    version: s(&p["version"]),
                    enabled: p["switch"] != "off",
                    kinds: strings(&p["kinds"]).into_iter().chain([format!("{} ({})", s(&p["tier"]), s(&p["switch"]))]).collect(),
                    capabilities,
                    health,
                    health_detail,
                    declared_context_tokens: p["declared"]["context_tokens"].as_u64().unwrap_or(0),
                    // The core records the declared size only.
                    measured_context_tokens: None,
                }
            })
            .collect();
        rows.extend(strings(&report["off"]).into_iter().map(|name| PluginRow {
            name,
            health: "unknown".into(),
            health_detail: "switched off".into(),
            ..PluginRow::default()
        }));
        Ok(rows)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const PROFILE: &str = "# my profile\n[profile]\nname = \"me\"\n\n[dials]\nbudget_usd_per_day = 20 # a cap\nsession_idle_minutes = 30\n\n[switches]\ngitguard = \"enforce\"\n";

    #[test]
    fn a_dial_is_set_in_place_and_nothing_else_moves() {
        let out = set_dial(PROFILE, "budget_usd_per_day", &toml::Value::Integer(10)).unwrap();
        assert!(out.contains("budget_usd_per_day = 10\n") && out.contains("# my profile") && out.contains("gitguard"));
        assert_eq!(out.lines().count(), PROFILE.lines().count());
        // A key in another table with the same name is not touched; a missing key is added to [dials].
        let text = "[config.x]\nsession_idle_minutes = 1\n[dials]\nother = 1\n";
        let out = set_dial(text, "session_idle_minutes", &toml::Value::Integer(5)).unwrap();
        let t: toml::Table = out.parse().unwrap();
        assert_eq!((t["config"]["x"]["session_idle_minutes"].as_integer(), t["dials"]["session_idle_minutes"].as_integer()), (Some(1), Some(5)));
        // No [dials] table yet: one is added at the end.
        let out = set_dial("[profile]\nname = \"me\"", "theme", &toml::Value::String("a \"b\"".into())).unwrap();
        assert_eq!(out.parse::<toml::Table>().unwrap()["dials"]["theme"].as_str(), Some("a \"b\""));
    }

    /// Red: an edit that cannot be shown to change only the one value is refused, not written.
    #[test]
    fn an_unsafe_edit_is_refused() {
        assert!(set_dial(PROFILE, "bad key", &toml::Value::Integer(1)).is_err());
        assert!(set_dial(PROFILE, "x\n[switches]\ngitguard", &toml::Value::Integer(1)).is_err());
        // A multi-line string that hides a fake [dials] header: the parse-back check catches it.
        let tricky = "[profile]\nname = \"me\"\ndescription = \"\"\"\n[dials]\nbudget_usd_per_day = 20\n\"\"\"\n[dials]\nbudget_usd_per_day = 20\n";
        assert!(set_dial(tricky, "budget_usd_per_day", &toml::Value::Integer(5)).is_err());
    }

    #[test]
    fn a_value_keeps_the_dial_kind() {
        assert_eq!(typed("b", &json!(20), "7.5").unwrap(), toml::Value::Float(7.5));
        assert_eq!(typed("b", &json!(20), "7").unwrap(), toml::Value::Integer(7));
        assert!(typed("b", &json!(20), "lots").unwrap_err().contains("Fix: send a number"));
        assert!(typed("b", &json!(true), "yes").is_err());
        assert!(typed("l", &json!(["k"]), "x").is_err());
        assert_eq!(scalar(&toml::Value::Float(10.0)), "10.0");
        assert!(dial_of("sign_only_secrets", &json!(["k"])).free.eq(&false));
        assert!(dial_of("session_idle_minutes", &json!(30)).free);
    }
}
