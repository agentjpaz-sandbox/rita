//! The headless agent runner: a supervisor the daemon owns.
//!
//! `rita agent start <id>` writes the agent onto the registry (`state/plugins/agents/registry.json`,
//! written by the `agents` plugin). This supervisor reads it, fires each registered agent's
//! triggers (an interval, the definition's cron schedule or loop cadence, and named events sent
//! with `rita agent emit`) and runs the agent once per firing as a child process: the agents
//! plugin's run host (`plugins/agents/agentdef/runner.py`), which drives the chosen backend.
//!
//! Every run is a rita session (`agent-<id>-<n>`). The run host asks this supervisor before each
//! model turn (the budget: `usd_per_run`, `usd_per_day`, `max_turns`, metered into the core
//! store) and before each tool call. A tool call is decided by the agent's bundle (its allowlist,
//! its grants and pre-grants, the target's tags) and by the engine (policy, plugins, preflight),
//! and the stricter answer wins. A write the agent may only ask for becomes a pending grant
//! request, under the agent's standing session `agent-<id>`, exactly as an interactive session's
//! ask does; it is never performed until the operator approves it. Every decision is audited.
//!
//! State lives in the core store, so a daemon restart resumes the schedule: `agent-runner/<id>`
//! (next due time, failures, queue, today's spend) and `agent-runs/<id>/<n>` (one record per run,
//! with its findings and proposals). A run that crashes or times out is recorded and retried with
//! a doubling backoff; nothing starts an agent twice within [`MIN_GAP_MS`].

use crate::sessions::Tracker;
use rita_core::util::{day, iso, now_ms, sha256_hex};
use rita_core::{grants, Engine};
use rita_sdk::{EventKind, Request};
use rita_store::{MeterRow, NewAudit, Store};
use serde_json::{json, Value};
use std::collections::{BTreeSet, HashMap};
use std::io::{BufRead, BufReader, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, Condvar, Mutex};
use std::time::Duration;

pub const NS_STATE: &str = "agent-runner";
pub const NS_RUNS: &str = "agent-runs";
/// No agent starts twice within this, whatever its schedule says.
pub const MIN_GAP_MS: i64 = 500;
const TICK: Duration = Duration::from_millis(200);
const DEFAULT_BACKOFF_MS: i64 = 30_000;
const BACKOFF_CAP_MS: i64 = 3_600_000;
const DEFAULT_TIMEOUT_MS: i64 = 600_000;
/// A failed event run is retried this many times, then given up (and recorded as such).
const MAX_RETRIES: u64 = 5;
const KEEP_RUNS: usize = 200;
const MAX_OUTPUTS: usize = 200;
const MAX_QUEUE: usize = 32;

pub fn registry_path(state: &Path) -> PathBuf {
    state.join("plugins/agents/registry.json")
}

pub fn read_registry(state: &Path) -> serde_json::Map<String, Value> {
    std::fs::read_to_string(registry_path(state))
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default()
}

/// The agent's generated bundle (`headless.json`), as `start` wrote it.
pub fn bundle_of(entry: &Value) -> Value {
    entry["bundle"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .find(|p| p.ends_with("headless.json"))
        .and_then(|p| std::fs::read_to_string(p).ok())
        .and_then(|t| serde_json::from_str(&t).ok())
        .unwrap_or(Value::Null)
}

pub fn state_get(store: &dyn Store, id: &str) -> Value {
    store.kv_get(NS_STATE, id).ok().flatten().and_then(|t| serde_json::from_str(&t).ok()).unwrap_or_else(|| json!({}))
}

fn state_put(store: &dyn Store, id: &str, v: &Value) {
    let _ = store.kv_put(NS_STATE, id, &v.to_string(), now_ms());
}

fn run_key(id: &str, seq: u64) -> String {
    format!("{id}/{seq:06}")
}

/// Every run record of an agent, oldest first.
pub fn runs(store: &dyn Store, id: &str) -> Vec<Value> {
    store
        .kv_list(NS_RUNS, &format!("{id}/"))
        .unwrap_or_default()
        .into_iter()
        .filter_map(|(_, v)| serde_json::from_str(&v).ok())
        .collect()
}

// --- schedules -------------------------------------------------------------------------------

/// A five-field cron expression, UTC: minute hour day-of-month month day-of-week.
#[derive(Debug, Clone, PartialEq)]
pub struct Cron {
    fields: [BTreeSet<u32>; 5],
    dom_any: bool,
    dow_any: bool,
}

impl Cron {
    pub fn parse(text: &str) -> Option<Cron> {
        let parts: Vec<&str> = text.split_whitespace().collect();
        if parts.len() != 5 {
            return None;
        }
        let ranges = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)];
        let mut fields: [BTreeSet<u32>; 5] = Default::default();
        for (i, part) in parts.iter().enumerate() {
            let (lo, hi) = ranges[i];
            for item in part.split(',') {
                let (base, step) = match item.split_once('/') {
                    Some((b, s)) => (b, s.parse::<u32>().ok().filter(|s| *s > 0)?),
                    None => (item, 1),
                };
                let (from, to) = match base {
                    "*" => (lo, hi),
                    b => match b.split_once('-') {
                        Some((a, z)) => (a.parse().ok()?, z.parse().ok()?),
                        None => {
                            let n = b.parse().ok()?;
                            (n, if item.contains('/') { hi } else { n })
                        }
                    },
                };
                if from < lo || to > hi || from > to {
                    return None;
                }
                fields[i].extend((from..=to).step_by(step as usize).map(|n| if i == 4 { n % 7 } else { n }));
            }
        }
        Some(Cron { dom_any: parts[2] == "*", dow_any: parts[4] == "*", fields })
    }

    /// The first matching minute strictly after `after_ms`, within a year and a day.
    pub fn next_after(&self, after_ms: i64) -> Option<i64> {
        let day0 = after_ms.div_euclid(86_400_000);
        for d in day0..day0 + 367 {
            let start = d * 86_400_000;
            let stamp = iso(start);
            let month: u32 = stamp[5..7].parse().ok()?;
            let dom: u32 = stamp[8..10].parse().ok()?;
            let dow = (d + 4).rem_euclid(7) as u32; // 1970-01-01 was a Thursday
            let (dom_ok, dow_ok) = (self.fields[2].contains(&dom), self.fields[4].contains(&dow));
            let day_ok = match (self.dom_any, self.dow_any) {
                (true, true) => true,
                (false, true) => dom_ok,
                (true, false) => dow_ok,
                (false, false) => dom_ok || dow_ok,
            };
            if !self.fields[3].contains(&month) || !day_ok {
                continue;
            }
            for h in &self.fields[1] {
                for m in &self.fields[0] {
                    let t = start + i64::from(*h) * 3_600_000 + i64::from(*m) * 60_000;
                    if t > after_ms {
                        return Some(t);
                    }
                }
            }
        }
        None
    }
}

/// When an agent runs, from its registry entry (an operator's `--every`) and its bundle.
#[derive(Debug, Clone, PartialEq)]
pub struct Plan {
    pub every_ms: Option<i64>,
    pub cron: Option<Cron>,
    pub min_gap_ms: i64,
    pub events: Vec<String>,
    pub backoff_ms: i64,
    pub timeout_ms: i64,
}

impl Plan {
    pub fn of(entry: &Value, bundle: &Value) -> Plan {
        let run = &entry["run"];
        let mut cron = bundle["triggers"]["schedule"].as_str().and_then(Cron::parse);
        let mut min_gap_ms = MIN_GAP_MS;
        if let (None, Some(rel)) = (&cron, bundle["triggers"]["loop"].as_str()) {
            let dir = Path::new(run["agents_dir"].as_str().unwrap_or_default());
            let spec: Value = std::fs::read_to_string(dir.join(rel))
                .ok()
                .and_then(|t| serde_json::from_str(&t).ok())
                .unwrap_or(Value::Null);
            cron = spec["cadence"]["cron"].as_str().and_then(Cron::parse);
            min_gap_ms = min_gap_ms.max(spec["cadence"]["min_gap_s"].as_i64().unwrap_or(0) * 1000);
        }
        let every_ms = run["every_ms"].as_i64().map(|ms| ms.max(MIN_GAP_MS));
        if every_ms.is_some() {
            // The operator's interval replaces the cadence, and its gap.
            min_gap_ms = MIN_GAP_MS;
        }
        Plan {
            every_ms,
            cron,
            min_gap_ms,
            events: bundle["triggers"]["events"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|e| e.as_str().map(str::to_string))
                .collect(),
            backoff_ms: run["backoff_ms"].as_i64().unwrap_or(DEFAULT_BACKOFF_MS).max(200),
            timeout_ms: run["timeout_ms"].as_i64().unwrap_or(DEFAULT_TIMEOUT_MS).max(1000),
        }
    }

    /// The first scheduled run after a fresh start, if the agent has a schedule at all.
    pub fn first(&self, now: i64) -> Option<i64> {
        match (self.every_ms, &self.cron) {
            (Some(_), _) => Some(now),
            (None, Some(c)) => c.next_after(now),
            (None, None) => None,
        }
    }

    /// The next scheduled run after one that started at `started`.
    pub fn next(&self, started: i64, now: i64) -> Option<i64> {
        let floor = started + self.min_gap_ms;
        match (self.every_ms, &self.cron) {
            (Some(every), _) => Some((started + every).max(floor).max(now)),
            (None, Some(c)) => c.next_after(now.max(floor)),
            (None, None) => None,
        }
    }

    /// The delay before retry number `failures` (1, 2, ...): doubling, capped.
    pub fn backoff(&self, failures: u64) -> i64 {
        let shift = failures.saturating_sub(1).min(20) as u32;
        self.backoff_ms.saturating_mul(1i64 << shift).clamp(MIN_GAP_MS, BACKOFF_CAP_MS)
    }
}

// --- the supervisor --------------------------------------------------------------------------

struct Live {
    run: String,
    pgid: u32,
    instance: String,
    deadline_ms: i64,
    why: Arc<Mutex<Option<&'static str>>>,
}

pub struct Supervisor {
    engine: Arc<Engine>,
    /// Ends each run's session exactly once, with its summary (`sessions.rs`).
    tracker: Arc<Tracker>,
    live: Mutex<HashMap<String, Live>>,
    /// Held for every read-modify-write of an agent's state record.
    state_lock: Mutex<()>,
    wake: (Mutex<bool>, Condvar),
    /// The registry's modification time at the last tick that found nothing to do.
    idle_at: Mutex<Option<Option<std::time::SystemTime>>>,
}

/// SIGKILL a run's process group. `--` is required: without it some `kill` builds read the
/// negative group id as an option. Never group 0 or 1.
fn kill_group(pgid: u32) {
    if pgid <= 1 {
        return;
    }
    let _ = Command::new("kill")
        .args(["-KILL", "--", &format!("-{pgid}")])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status();
}

impl Supervisor {
    /// Start the supervisor thread. It runs for the life of the daemon.
    pub fn start(engine: Arc<Engine>, tracker: Arc<Tracker>) -> Arc<Supervisor> {
        let sup = Arc::new(Supervisor {
            engine,
            tracker,
            live: Mutex::new(HashMap::new()),
            state_lock: Mutex::new(()),
            wake: (Mutex::new(false), Condvar::new()),
            idle_at: Mutex::new(None),
        });
        let s = sup.clone();
        std::thread::spawn(move || loop {
            s.tick();
            let (lock, cv) = &s.wake;
            let mut woken = lock.lock().unwrap_or_else(|p| p.into_inner());
            if !*woken {
                woken = cv.wait_timeout(woken, TICK).map(|(g, _)| g).unwrap_or_else(|p| p.into_inner().0);
            }
            *woken = false;
        });
        sup
    }

    fn store(&self) -> &dyn Store {
        &*self.engine.store
    }

    fn poke(&self) {
        let (lock, cv) = &self.wake;
        *lock.lock().unwrap_or_else(|p| p.into_inner()) = true;
        cv.notify_all();
    }

    /// The daemon's `agent` op: `emit` an event, or `wake` the supervisor after a start or stop.
    pub fn handle(self: &Arc<Self>, req: &Value) -> Value {
        match req["cmd"].as_str().unwrap_or_default() {
            "wake" => {
                self.poke();
                json!({"ok": true})
            }
            "emit" => {
                let event = req["event"].as_str().unwrap_or_default();
                if event.is_empty() {
                    return json!({"ok": false, "error": "an event name is required"});
                }
                // An agent started a moment ago is adopted first: adopting it empties its queue,
                // so an event queued before that would be lost.
                self.tick();
                let mut queued = Vec::new();
                let _guard = self.state_lock.lock().unwrap_or_else(|p| p.into_inner());
                for (id, entry) in read_registry(&self.engine.home.state) {
                    if !Plan::of(&entry, &bundle_of(&entry)).events.iter().any(|e| e == event) {
                        continue;
                    }
                    let mut st = state_get(self.store(), &id);
                    let mut queue = st["queue"].as_array().cloned().unwrap_or_default();
                    if queue.len() >= MAX_QUEUE {
                        continue;
                    }
                    queue.push(json!({"kind": "event", "event": event, "payload": req["payload"], "at_ms": now_ms()}));
                    st["queue"] = json!(queue);
                    state_put(self.store(), &id, &st);
                    queued.push(id);
                }
                drop(_guard);
                self.poke();
                json!({"ok": true, "queued": queued})
            }
            other => json!({"ok": false, "error": format!("unknown agent command {other:?}")}),
        }
    }

    fn tick(self: &Arc<Self>) {
        let now = now_ms();
        let mtime = std::fs::metadata(registry_path(&self.engine.home.state)).and_then(|m| m.modified()).ok();
        let nothing_live = self.live.lock().unwrap_or_else(|p| p.into_inner()).is_empty();
        if nothing_live && *self.idle_at.lock().unwrap_or_else(|p| p.into_inner()) == Some(mtime) {
            // No agent registered and nothing changed since: an idle daemon does no store work.
            return;
        }
        let registry = read_registry(&self.engine.home.state);
        // Stop what was stopped (or restarted), and what ran out of time.
        for live in self.live.lock().unwrap_or_else(|p| p.into_inner()).iter() {
            let (id, l) = live;
            let current = registry.get(id).and_then(|e| e["instance"].as_str()).map(str::to_string);
            let why = if current.as_deref() != Some(l.instance.as_str()) {
                Some("stopped")
            } else if now > l.deadline_ms {
                Some("timeout")
            } else {
                None
            };
            if let Some(why) = why {
                l.why.lock().unwrap_or_else(|p| p.into_inner()).get_or_insert(why);
                kill_group(l.pgid);
            }
        }
        let _guard = self.state_lock.lock().unwrap_or_else(|p| p.into_inner());
        // Agents that were stopped stop being scheduled.
        for (id, st) in self.store().kv_list(NS_STATE, "").unwrap_or_default() {
            let mut st: Value = serde_json::from_str(&st).unwrap_or_else(|_| json!({}));
            if !registry.contains_key(&id) && st["instance"].is_string() && st["running"].is_null() {
                st["instance"] = Value::Null;
                st["next_due_ms"] = Value::Null;
                st["queue"] = json!([]);
                st["retry"] = Value::Null;
                state_put(self.store(), &id, &st);
            }
        }
        *self.idle_at.lock().unwrap_or_else(|p| p.into_inner()) =
            if registry.is_empty() && nothing_live { Some(mtime) } else { None };
        for (id, entry) in &registry {
            let instance = entry["instance"].as_str().unwrap_or_default().to_string();
            let bundle = bundle_of(entry);
            if bundle.is_null() {
                continue;
            }
            let plan = Plan::of(entry, &bundle);
            let mut st = state_get(self.store(), id);
            let is_live = self.live.lock().unwrap_or_else(|p| p.into_inner()).contains_key(id);
            if let (Some(run), false) = (st["running"].as_str().map(str::to_string), is_live) {
                // The daemon went away mid-run: the run is recorded as interrupted and run again.
                self.interrupted(id, &run, &plan, &mut st, now);
            }
            if st["instance"].as_str() != Some(instance.as_str()) {
                // A fresh start: a new schedule, an empty queue. Run numbers keep counting.
                st["instance"] = json!(instance);
                st["failures"] = json!(0);
                st["next_due_ms"] = json!(plan.first(now));
                st["queue"] = json!([]);
                st["retry"] = Value::Null;
            }
            if is_live {
                state_put(self.store(), id, &st);
                continue;
            }
            let gap_ok = st["last_start_ms"].as_i64().is_none_or(|t| now - t >= MIN_GAP_MS);
            let mut queue = st["queue"].as_array().cloned().unwrap_or_default();
            let due = st["next_due_ms"].as_i64().is_some_and(|t| t <= now);
            let trigger =
                if !gap_ok {
                    None
                } else if !queue.is_empty() && st["retry"].is_null() {
                    Some(queue.remove(0))
                } else if due {
                    st["next_due_ms"] = Value::Null;
                    Some(st["retry"].as_object().map(|r| Value::Object(r.clone())).unwrap_or_else(
                        || json!({"kind": if plan.every_ms.is_some() { "interval" } else { "schedule" }}),
                    ))
                } else {
                    None
                };
            st["queue"] = json!(queue);
            if let Some(trigger) = trigger {
                self.launch(id, entry, &bundle, &plan, trigger, &mut st, now);
            }
            state_put(self.store(), id, &st);
        }
    }

    fn interrupted(&self, id: &str, run: &str, plan: &Plan, st: &mut Value, now: i64) {
        if let Some(seq) = run.rsplit('-').next().and_then(|s| s.parse::<u64>().ok()) {
            let key = run_key(id, seq);
            if let Some(mut rec) =
                self.store().kv_get(NS_RUNS, &key).ok().flatten().and_then(|t| serde_json::from_str::<Value>(&t).ok())
            {
                rec["outcome"] = json!("interrupted");
                rec["reason"] = json!("the daemon stopped while this run was in flight");
                rec["ended_ms"] = json!(now);
                let _ = self.store().kv_put(NS_RUNS, &key, &rec.to_string(), now);
                // Not the agent's fault: it runs again now, as the same trigger, once more at most.
                let mut retry = rec["trigger"].clone();
                let attempt = retry["attempt"].as_u64().unwrap_or(0) + 1;
                retry["attempt"] = json!(attempt);
                if attempt <= MAX_RETRIES {
                    st["retry"] = retry;
                    st["next_due_ms"] = json!(now);
                } else {
                    self.after_failure(plan, st, rec["trigger"].clone(), now);
                }
            }
        }
        st["running"] = Value::Null;
    }

    fn after_failure(&self, plan: &Plan, st: &mut Value, trigger: Value, now: i64) {
        let failures = st["failures"].as_u64().unwrap_or(0) + 1;
        st["failures"] = json!(failures);
        let attempt = trigger["attempt"].as_u64().unwrap_or(0) + 1;
        let scheduled = trigger["kind"] != "event";
        let mut retry = trigger;
        retry["attempt"] = json!(attempt);
        if scheduled || attempt <= MAX_RETRIES {
            st["retry"] = retry;
            st["next_due_ms"] = json!(now + plan.backoff(failures));
        } else {
            // An event that keeps failing is given up, on the record; the schedule carries on.
            st["gave_up"] = json!({"trigger": retry, "at_ms": now});
            st["retry"] = Value::Null;
            st["next_due_ms"] = json!(plan.next(now, now));
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn launch(
        self: &Arc<Self>,
        id: &str,
        entry: &Value,
        bundle: &Value,
        plan: &Plan,
        trigger: Value,
        st: &mut Value,
        now: i64,
    ) {
        let seq = st["next_seq"].as_u64().unwrap_or(1);
        st["next_seq"] = json!(seq + 1);
        st["last_start_ms"] = json!(now);
        let run_id = format!("{id}-{seq}");
        let session = format!("agent-{id}-{seq}");
        let cfg = &entry["run"];
        let backend = cfg["backend"].as_str().unwrap_or("fake");
        let mut rec = json!({
            "run": run_id, "seq": seq, "agent": id, "session": session, "trigger": trigger, "backend": backend,
            "started_ms": now, "started_at": iso(now), "outcome": "running", "reason": "",
            "turns": 0, "usd": 0.0, "findings": [], "proposals": [], "pages": [], "executed": [],
            "asks": [], "denied": [], "tools": [],
        });
        let state = &self.engine.home.state;
        let logs = state.join("plugins/agents/runs").join(id);
        let _ = std::fs::create_dir_all(&logs);
        let log_path = logs.join(format!("{seq:06}.log"));
        let sandbox = crate::sandbox::for_run(&self.engine, cfg, &session, &format!("{id}-{seq}"));
        rec["sandbox"] = json!({"mode": sandbox.mode, "alerts": sandbox.alerts});
        for alert in &sandbox.alerts {
            eprintln!("rita agent {id}: {alert}");
        }
        // Names the operator passed with `rita agent start --env`.
        let extra: Vec<&str> = cfg["env"].as_array().into_iter().flatten().filter_map(Value::as_str).collect();
        // The definition names a model alias and the profile's [aliases] binds it; `--model` (the
        // operator's) wins and is itself bound when it is an alias. A model-backed run with no
        // binding does not start: it never falls back silently to the CLI's own default model.
        let profile = self.engine.loaded().profile.clone();
        let model = match cfg["model"].as_str() {
            Some(m) => Ok(crate::app::bind_model(profile.as_ref(), m).unwrap_or_else(|_| m.to_string())),
            None => crate::app::bind_model(profile.as_ref(), bundle["model"].as_str().unwrap_or_default()),
        };
        let spawned = match model.as_ref().err().filter(|_| backend == "claude") {
            Some(e) => Err(format!("{e} Or start the agent with --model <model id>.")),
            None => std::fs::File::create(&log_path)
                .and_then(|log| {
                    use std::os::unix::process::CommandExt;
                    Command::new("python3")
                        .args(["-m", "agentdef", "--agents-dir", cfg["agents_dir"].as_str().unwrap_or("."), "run"])
                        .current_dir(cfg["plugin_dir"].as_str().unwrap_or("."))
                        // The run host gets an allowlist of the daemon's environment, not all of it.
                        .env_clear()
                        .envs(std::env::vars().filter(|(k, _)| host_env(k) || extra.contains(&k.as_str())))
                        .env("PYTHONDONTWRITEBYTECODE", "1")
                        .env("RITA_AGENT_SESSION", &session)
                        .stdin(Stdio::piped())
                        .stdout(Stdio::piped())
                        .stderr(log)
                        .process_group(0)
                        .spawn()
                })
                .map_err(|e| format!("the run host could not start: {e}. Fix: install python3.")),
        };
        let child = match spawned {
            Ok(c) => c,
            Err(e) => {
                rec["outcome"] = json!("crashed");
                rec["reason"] = json!(e);
                rec["ended_ms"] = json!(now);
                let _ = self.store().kv_put(NS_RUNS, &run_key(id, seq), &rec.to_string(), now);
                self.after_failure(plan, st, trigger, now);
                st["last"] = json!({"run": run_id, "outcome": "crashed", "ended_ms": now});
                return;
            }
        };
        let _ = self.store().kv_put(NS_RUNS, &run_key(id, seq), &rec.to_string(), now);
        st["running"] = json!(run_id);
        let why = Arc::new(Mutex::new(None));
        self.live.lock().unwrap_or_else(|p| p.into_inner()).insert(
            id.to_string(),
            Live {
                run: run_id.clone(),
                pgid: child.id(),
                instance: entry["instance"].as_str().unwrap_or_default().into(),
                deadline_ms: now + plan.timeout_ms,
                why: why.clone(),
            },
        );
        let spec = json!({
            "agent": id, "run": run_id, "session": session, "trigger": rec["trigger"],
            "agents_dir": cfg["agents_dir"], "inputs": cfg["inputs"],
            "backend": {
                "kind": backend, "script": cfg["script"], "argv": cfg["argv"], "bin": cfg["bin"], "model": model.ok(),
                "plugin_dir": cfg["claude_plugin_dir"], "rita_bin": cfg["rita_bin"],
                "timeout_s": plan.timeout_ms / 1000, "workdir": cfg["workdir"], "env": cfg["env"],
                "sandbox": sandbox.prefix,
            },
        });
        let ctx = RunCtx {
            id: id.into(),
            seq,
            session,
            agent_session: format!("agent-{id}"),
            budget: bundle["budget"].clone(),
            model: bundle["model"].as_str().unwrap_or_default().into(),
            spent_day: if st["day"].as_str() == Some(day(now).as_str()) {
                st["spent_day"].as_f64().unwrap_or(0.0)
            } else {
                0.0
            },
            rec,
            plan: plan.clone(),
            log_path,
            why,
            engine_asked: false,
            done: None,
            tmp: sandbox.tmp,
        };
        let sup = self.clone();
        std::thread::spawn(move || sup.drive(ctx, child, spec));
    }
}

struct RunCtx {
    id: String,
    seq: u64,
    session: String,
    agent_session: String,
    budget: Value,
    model: String,
    spent_day: f64,
    rec: Value,
    plan: Plan,
    log_path: PathBuf,
    why: Arc<Mutex<Option<&'static str>>>,
    engine_asked: bool,
    done: Option<Value>,
    /// The sandbox's private tmp directory, removed when the run ends.
    tmp: Option<PathBuf>,
}

fn push(rec: &mut Value, key: &str, v: Value) {
    if let Some(a) = rec[key].as_array_mut() {
        if a.len() < MAX_OUTPUTS {
            a.push(v);
        }
    }
}

impl Supervisor {
    /// One run, from the spec to the record. Runs on its own thread.
    fn drive(&self, mut ctx: RunCtx, mut child: std::process::Child, spec: Value) {
        let start = Request::new(EventKind::SessionStart, &ctx.session, json!({"agent": ctx.id, "headless": true}));
        let _ = self.engine.handle(start);
        let (Some(mut stdin), Some(stdout)) = (child.stdin.take(), child.stdout.take()) else {
            kill_group(child.id());
            return;
        };
        let _ = writeln!(stdin, "{spec}").and_then(|_| stdin.flush());
        for line in BufReader::new(stdout).lines() {
            let Ok(line) = line else { break };
            let msg: Value = serde_json::from_str(&line).unwrap_or(Value::Null);
            let reply = match msg["op"].as_str().unwrap_or_default() {
                "turn" => self.turn(&mut ctx, &msg),
                "budget" => self.budget_left(&ctx),
                "tool" => self.tool(&mut ctx, &msg),
                "output" => {
                    let key = match msg["kind"].as_str().unwrap_or_default() {
                        "finding" => "findings",
                        "proposal" => "proposals",
                        "page" => "pages",
                        "executed" => "executed",
                        _ => "",
                    };
                    let body = &msg["body"];
                    if !key.is_empty() && body.to_string().len() <= 8192 {
                        push(&mut ctx.rec, key, body.clone());
                    }
                    json!({"ok": true})
                }
                "done" => {
                    ctx.done = Some(msg.clone());
                    break;
                }
                _ => json!({"error": "unknown op"}),
            };
            if writeln!(stdin, "{reply}").and_then(|_| stdin.flush()).is_err() {
                break;
            }
        }
        drop(stdin);
        let status = child.wait();
        // Anything the host started in its group goes with it.
        kill_group(child.id());
        self.finish(ctx, status.ok().and_then(|s| s.code()));
    }

    fn limits(&self, ctx: &RunCtx) -> (Option<f64>, Option<f64>, Option<u64>) {
        let b = &ctx.budget;
        (b["usd_per_run"].as_f64(), b["usd_per_day"].as_f64(), b["max_turns"].as_u64())
    }

    fn budget_left(&self, ctx: &RunCtx) -> Value {
        let (per_run, per_day, max_turns) = self.limits(ctx);
        let usd = ctx.rec["usd"].as_f64().unwrap_or(0.0);
        let run_left = per_run.map(|c| c - usd).unwrap_or(f64::MAX);
        let day_left = per_day.map(|c| c - ctx.spent_day - usd).unwrap_or(f64::MAX);
        let turns = ctx.rec["turns"].as_u64().unwrap_or(0);
        json!({"usd_left": run_left.min(day_left).max(0.0), "turns_left": max_turns.map(|m| m.saturating_sub(turns))})
    }

    /// Before a model turn (or after it, for a backend that reports spend afterwards).
    fn turn(&self, ctx: &mut RunCtx, msg: &Value) -> Value {
        let (per_run, per_day, max_turns) = self.limits(ctx);
        let usd = msg["usd"].as_f64().unwrap_or(0.0).max(0.0);
        let n = msg["turns"].as_u64().unwrap_or(1).max(1);
        let spent_already = msg["spent"] == true;
        let (run_usd, turns) = (ctx.rec["usd"].as_f64().unwrap_or(0.0), ctx.rec["turns"].as_u64().unwrap_or(0));
        let over = if max_turns.is_some_and(|m| turns + n > m) {
            Some(format!("max_turns {} reached", max_turns.unwrap_or(0)))
        } else if per_run.is_some_and(|c| run_usd + usd > c + 1e-9) {
            Some(format!("the budget of ${:.2} per run would be passed", per_run.unwrap_or(0.0)))
        } else if per_day.is_some_and(|c| ctx.spent_day + run_usd + usd > c + 1e-9) {
            Some(format!("the budget of ${:.2} per day would be passed", per_day.unwrap_or(0.0)))
        } else {
            None
        };
        if over.is_none() || spent_already {
            let row = MeterRow {
                id: 0,
                ts_ms: now_ms(),
                session: ctx.session.clone(),
                plugin: "agents".into(),
                model: msg["model"].as_str().filter(|m| !m.is_empty()).unwrap_or(&ctx.model).into(),
                purpose: format!("agent:{}", ctx.id),
                input_tokens: msg["input_tokens"].as_u64().unwrap_or(0),
                output_tokens: msg["output_tokens"].as_u64().unwrap_or(0),
                // The run host states what the turn cost, so the row is priced.
                usd: Some(usd),
                list_price: false,
            };
            if let Err(e) = self.store().meter_add(&row) {
                // A spend that cannot be recorded is not headroom.
                return json!({"stop": "budget_exhausted", "reason": format!("the meter cannot be written ({e})")});
            }
            ctx.rec["usd"] = json!(((run_usd + usd) * 1e6).round() / 1e6);
            ctx.rec["turns"] = json!(turns + n);
        }
        match over {
            Some(reason) => json!({"stop": "budget_exhausted", "reason": reason}),
            None => json!({"ok": true}),
        }
    }

    fn audit_agent(&self, ctx: &RunCtx, tool: &str, args: &Value, decision: &str, grant: &str, reason: &str) -> bool {
        let row = NewAudit {
            ts_ms: now_ms(),
            session: ctx.session.clone(),
            event: "pre_tool".into(),
            tool: tool.into(),
            decision: decision.into(),
            rule: format!("agent:{}", ctx.id),
            layer: "agent".into(),
            plugin: "agents".into(),
            grant: grant.into(),
            input_hash: sha256_hex(args.to_string().as_bytes()),
            reason: reason.into(),
            detail: json!({"via": "agent-runner", "run": ctx.rec["run"]}).to_string(),
        };
        self.store().audit_append(&row).is_ok()
    }

    /// One tool call: the bundle's answer and the engine's, the stricter wins; audited.
    fn tool(&self, ctx: &mut RunCtx, msg: &Value) -> Value {
        let tool = msg["tool"].as_str().unwrap_or_default().to_string();
        let args = msg["args"].clone();
        let target = msg["target"].as_str().map(str::to_string);
        let agent_decision = msg["agent_decision"].as_str().unwrap_or("deny");
        let agent_reason = msg["agent_reason"].as_str().unwrap_or_default();
        let req = || {
            Request::new(
                EventKind::PreTool,
                &ctx.session,
                json!({"tool_name": tool, "tool_input": args, "agent": ctx.id, "headless": true}),
            )
        };
        let now = now_ms();
        let name = match &target {
            Some(t) => format!("{tool}@{t}"),
            None => tool.clone(),
        };
        let (decision, reason, grant) = match agent_decision {
            "allow" => self.engine_says(ctx, req(), &tool),
            "ask" => {
                let held = [&ctx.agent_session, &ctx.session]
                    .iter()
                    .any(|s| grants::active(self.store(), &name, s, now).ok().flatten().is_some());
                if held {
                    let (d, r, g) = self.engine_says(ctx, req(), &tool);
                    (d, if r.is_empty() { format!("operator grant {name}") } else { r }, g)
                } else if self.engine.explain(req())["outcome"]["decision"] == "deny" {
                    // The core denies it outright: no grant could help, so none is asked for.
                    self.engine_says(ctx, req(), &tool)
                } else {
                    match grants::request(
                        self.store(),
                        &name,
                        &ctx.agent_session,
                        &format!("agent:{}", ctx.id),
                        agent_reason,
                        now,
                    ) {
                        Ok(g) => {
                            let reason = format!(
                                "[rita agent:{}] {agent_reason}. This needs the grant {name:?}, which only the operator can \
                                 issue: they run `rita grant approve {}` in their own terminal.",
                                ctx.id, g.id
                            );
                            if self.audit_agent(ctx, &tool, &args, "ask", &name, &reason) {
                                push(
                                    &mut ctx.rec,
                                    "asks",
                                    json!({"grant": g.id, "name": name, "tool": tool, "target": target}),
                                );
                                ("ask".to_string(), reason, g.id)
                            } else {
                                ("deny".to_string(), "the audit record cannot be written".to_string(), String::new())
                            }
                        }
                        Err(e) => {
                            ("deny".to_string(), format!("the grant store cannot be written ({e})"), String::new())
                        }
                    }
                }
            }
            _ => {
                let reason = format!("[rita agent:{}] {agent_reason}", ctx.id);
                let _ = self.audit_agent(ctx, &tool, &args, "deny", "", &reason);
                ("deny".to_string(), reason, String::new())
            }
        };
        if decision == "deny" {
            push(&mut ctx.rec, "denied", json!({"tool": tool, "target": target, "reason": reason}));
        }
        push(&mut ctx.rec, "tools", json!({"tool": tool, "target": target, "decision": decision}));
        json!({"decision": decision, "reason": reason, "grant": grant})
    }

    /// The engine's answer for one call (policy, plugins, preflight), recorded by the engine.
    fn engine_says(&self, ctx: &mut RunCtx, req: Request, tool: &str) -> (String, String, String) {
        let out = self.engine.handle(req);
        let mut grant = String::new();
        if out.decision == "ask" {
            ctx.engine_asked = true;
            grant = self
                .store()
                .grant_list(Some("pending"))
                .unwrap_or_default()
                .into_iter()
                .find(|g| g.name == out.grant && g.session.as_deref() == Some(ctx.session.as_str()))
                .map(|g| g.id)
                .unwrap_or_default();
            if !grant.is_empty() {
                push(&mut ctx.rec, "asks", json!({"grant": grant, "name": out.grant, "tool": tool}));
            }
        }
        (out.decision, out.reason, grant)
    }

    fn finish(&self, mut ctx: RunCtx, code: Option<i32>) {
        let now = now_ms();
        if let Some(tmp) = ctx.tmp.take() {
            let _ = std::fs::remove_dir_all(tmp);
        }
        let why = *ctx.why.lock().unwrap_or_else(|p| p.into_inner());
        let (outcome, reason) = match (why, &ctx.done) {
            (Some("stopped"), _) => ("stopped".to_string(), "the operator stopped the agent".to_string()),
            (Some(w), _) => (w.to_string(), format!("the run passed its time limit of {} ms", ctx.plan.timeout_ms)),
            (None, Some(done)) => (
                done["outcome"].as_str().unwrap_or("completed").to_string(),
                done["summary"].as_str().unwrap_or_default().to_string(),
            ),
            (None, None) => (
                "crashed".to_string(),
                format!("the run host exited ({code:?}) without finishing: {}", tail(&ctx.log_path)),
            ),
        };
        ctx.rec["outcome"] = json!(outcome);
        ctx.rec["reason"] = json!(reason);
        ctx.rec["ended_ms"] = json!(now);
        ctx.rec["exit"] = json!(code);
        let _ = self.store().kv_put(NS_RUNS, &run_key(&ctx.id, ctx.seq), &ctx.rec.to_string(), now);
        // Keep the newest runs only.
        let keys: Vec<String> = self
            .store()
            .kv_list(NS_RUNS, &format!("{}/", ctx.id))
            .unwrap_or_default()
            .into_iter()
            .map(|(k, _)| k)
            .collect();
        for k in keys.iter().take(keys.len().saturating_sub(KEEP_RUNS)) {
            let _ = self.store().kv_delete(NS_RUNS, k);
        }
        if !ctx.engine_asked {
            // An open request from the engine would close with the session; otherwise end it.
            // Through the tracker: a backend whose own hooks already closed the session (headless
            // Claude Code) does not end it twice, and the end carries the session summary.
            let end = Request::new(EventKind::SessionEnd, &ctx.session, json!({"reason": outcome}));
            let _ = self.tracker.handle(&self.engine, end);
        }
        {
            let _guard = self.state_lock.lock().unwrap_or_else(|p| p.into_inner());
            let mut st = state_get(self.store(), &ctx.id);
            let today = day(now);
            if st["day"].as_str() != Some(today.as_str()) {
                st["day"] = json!(today);
                st["spent_day"] = json!(0.0);
            }
            st["spent_day"] = json!(st["spent_day"].as_f64().unwrap_or(0.0) + ctx.rec["usd"].as_f64().unwrap_or(0.0));
            st["running"] = Value::Null;
            st["last"] = json!({"run": ctx.rec["run"], "outcome": outcome, "ended_ms": now});
            let started = ctx.rec["started_ms"].as_i64().unwrap_or(now);
            match outcome.as_str() {
                "crashed" | "timeout" => self.after_failure(&ctx.plan, &mut st, ctx.rec["trigger"].clone(), now),
                "stopped" => {}
                _ => {
                    st["failures"] = json!(0);
                    st["retry"] = Value::Null;
                    if st["next_due_ms"].is_null() {
                        st["next_due_ms"] = json!(ctx.plan.next(started, now));
                    }
                }
            }
            state_put(self.store(), &ctx.id, &st);
        }
        self.live
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .retain(|_, l| l.run != ctx.rec["run"].as_str().unwrap_or_default());
        self.poke();
    }
}

/// What of the daemon's environment the run host sees: rita's own settings, the locale, and what a
/// backend needs to find its program and log in. Everything else (cloud credentials, tokens the
/// operator happens to have exported) stays out of the agent's reach.
fn host_env(name: &str) -> bool {
    const KEEP: &[&str] = &["PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TERM", "TZ", "SHELL", "TMPDIR"];
    const PREFIXES: &[&str] = &["RITA_", "LC_", "CLAUDE_", "ANTHROPIC_"];
    KEEP.contains(&name) || PREFIXES.iter().any(|p| name.starts_with(p))
}

/// The last few hundred bytes of a run's log, for the record.
fn tail(path: &Path) -> String {
    let mut text = String::new();
    if let Ok(mut f) = std::fs::File::open(path) {
        let len = f.metadata().map(|m| m.len()).unwrap_or(0);
        let _ = f.seek(SeekFrom::Start(len.saturating_sub(400)));
        let _ = f.read_to_string(&mut text);
    }
    text.trim().replace('\n', " | ")
}

#[cfg(test)]
mod tests {
    use super::*;

    const MIN: i64 = 60_000;
    // 2026-01-05T10:00:00Z, a Monday.
    const MON_10: i64 = 1_767_607_200_000;

    #[test]
    fn cron_next_and_its_seeded_red() {
        assert_eq!(iso(MON_10), "2026-01-05T10:00:00Z");
        let every5 = Cron::parse("*/5 * * * *").unwrap();
        assert_eq!(every5.next_after(MON_10), Some(MON_10 + 5 * MIN));
        assert_eq!(every5.next_after(MON_10 + 1), Some(MON_10 + 5 * MIN));
        // The advisor's weekly schedule: Monday 06:17. From Monday 10:00 that is a week less 3h43m.
        let weekly = Cron::parse("17 6 * * 1").unwrap();
        assert_eq!(iso(weekly.next_after(MON_10).unwrap()), "2026-01-12T06:17:00Z");
        assert_eq!(iso(Cron::parse("0 0 1 * *").unwrap().next_after(MON_10).unwrap()), "2026-02-01T00:00:00Z");
        assert_eq!(iso(Cron::parse("30 9 * * 0,6").unwrap().next_after(MON_10).unwrap()), "2026-01-10T09:30:00Z");
        // Seeded red: what is not a cron line is refused, never read as "every minute".
        for bad in ["* * * *", "61 * * * *", "*/0 * * * *", "a b c d e", "5-1 * * * *"] {
            assert!(Cron::parse(bad).is_none(), "{bad}");
        }
    }

    fn plan(run: Value, bundle: Value) -> Plan {
        Plan::of(&json!({"run": run}), &bundle)
    }

    #[test]
    fn plans_from_interval_schedule_and_events() {
        let p = plan(json!({"every_ms": 2000}), json!({"triggers": {"events": ["alert.fired"]}}));
        assert_eq!(p.first(100), Some(100));
        assert_eq!(p.next(100, 150), Some(2100));
        assert_eq!(p.events, vec!["alert.fired"]);
        let p = plan(json!({}), json!({"triggers": {"schedule": "17 6 * * 1"}}));
        assert_eq!(p.first(MON_10).map(iso).as_deref(), Some("2026-01-12T06:17:00Z"));
        let p = plan(json!({}), json!({"triggers": {"events": ["feedback.received"]}}));
        assert_eq!((p.first(0), p.next(0, 0)), (None, None), "an event-only agent has no schedule");
        // An interval below the floor is raised to it: an agent never loops hot.
        assert_eq!(plan(json!({"every_ms": 1}), json!({})).every_ms, Some(MIN_GAP_MS));
    }

    #[test]
    fn the_loop_cadence_and_its_gap_come_from_the_loop_spec() {
        let dir = std::env::temp_dir().join(format!("rita-runner-{}", std::process::id()));
        std::fs::create_dir_all(dir.join("loops")).unwrap();
        std::fs::write(dir.join("loops/s.json"), r#"{"cadence": {"cron": "*/5 * * * *", "min_gap_s": 240}}"#).unwrap();
        let p = plan(json!({"agents_dir": dir}), json!({"triggers": {"loop": "loops/s.json"}}));
        assert_eq!(p.min_gap_ms, 240_000);
        assert_eq!(p.first(MON_10), Some(MON_10 + 5 * MIN));
        // A run that started at 10:04 next runs at 10:10: the gap pushes past 10:05.
        assert_eq!(p.next(MON_10 + 4 * MIN, MON_10 + 4 * MIN + 1000), Some(MON_10 + 10 * MIN));
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn backoff_doubles_and_is_capped_and_never_hot() {
        let p = plan(json!({"backoff_ms": 1000}), json!({}));
        assert_eq!((p.backoff(1), p.backoff(2), p.backoff(3)), (1000, 2000, 4000));
        assert_eq!(p.backoff(60), BACKOFF_CAP_MS);
        // Seeded red: a zero backoff is raised to the floor.
        let p = plan(json!({"backoff_ms": 0}), json!({}));
        assert!(p.backoff(1) >= MIN_GAP_MS);
    }
}
