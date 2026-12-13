//! The plugin surface: the five actions, served by the SDK's stdio runner.
//!
//! Actions: `start`, `step`, `status`, `stop`, `render`.
//!
//! What a caller may pass (`args`) and what only the operator's profile may set (`[config.loop]`)
//! are kept apart on purpose. A caller names the work: `kind`, `subject`, `task`, `repo`, `base`,
//! `trivial`, `run`, `owner`. Everything that decides *what gets executed and how it is judged*
//! comes from config: `worker_command`, `review_command`, `forge_command`, `verify_command`,
//! `verify_skip_reason`, `runner`, `image`, `container_runtime`, `budgets`, `limits`, `aliases`,
//! `claim_ttl_secs`, `adapter_timeout_secs`, and the review's `review_plugin`,
//! `review_trusted_keys`, `review_allow_fake_engine` (tests only), `review_tier`, `rita_command`. A model that can invoke `step` cannot hand the
//! machine a verify command that always passes.
//!
//! State lives under the core's per-plugin state directory (`paths.get state`).

use crate::adapters::{CommandAdapters, GitProbe, Reviewer, SystemClock};
use crate::engine::{self, Deps, FireError, RunConfig};
use crate::ledger::{JsonFileStore, Row, Storage, KIND_STAGE};
use crate::review::{self, Checked, PluginReviewer};
use crate::runner::{ContainerRunner, Runner, WorktreeRunner};
use rita_sdk::{Api, ErrorBody, Handlers};
use serde_json::{json, Value};
use std::path::PathBuf;

pub const ACTIONS: [&str; 5] = ["start", "step", "status", "stop", "render"];

/// Keys a caller may set on `start`. Anything else in `args` is refused, not ignored.
const START_ARGS: [&str; 6] = ["kind", "subject", "task", "repo", "base", "trivial"];

fn fail(code: &str, message: impl Into<String>) -> ErrorBody {
    ErrorBody { code: code.into(), message: message.into() }
}

fn fire_error(e: FireError) -> ErrorBody {
    fail(e.code(), e.to_string())
}

fn strings(v: &Value) -> Vec<String> {
    v.as_array().map(|a| a.iter().filter_map(|s| s.as_str().map(str::to_string)).collect()).unwrap_or_default()
}

fn state_dir(api: &dyn Api) -> Result<PathBuf, ErrorBody> {
    if let Some(dir) = api.config("state_dir").as_str().filter(|s| !s.is_empty()) {
        return Ok(PathBuf::from(dir));
    }
    match api.path("state") {
        Ok(dir) if !dir.is_empty() => Ok(PathBuf::from(dir)),
        Ok(_) => {
            Err(fail("bad_config", "no state directory. Fix: run under the core, or set state_dir in [config.loop]."))
        }
        Err(e) => Err(fail("store", e.to_string())),
    }
}

fn run_config(args: &Value, api: &dyn Api, state: &std::path::Path) -> Result<RunConfig, ErrorBody> {
    let Some(given) = args.as_object() else {
        return Err(fail("bad_args", "args must be an object"));
    };
    if let Some(extra) = given.keys().find(|k| !START_ARGS.contains(&k.as_str())) {
        return Err(fail(
            "bad_args",
            format!("start does not take {extra:?}. Fix: pass only {START_ARGS:?}; commands, budgets and aliases are set in [config.loop]."),
        ));
    }
    let mut cfg = Value::Object(given.clone());
    cfg["state_dir"] = json!(state);
    cfg["verify"] =
        json!({"command": strings(&api.config("verify_command")), "skip_reason": api.config("verify_skip_reason")});
    for key in ["budgets", "limits", "aliases", "claim_ttl_secs"] {
        let v = api.config(key);
        if !v.is_null() {
            cfg[key] = v;
        }
    }
    serde_json::from_value(cfg).map_err(|e| fail("bad_args", e.to_string()))
}

/// The REVIEW stage's reviewer, from `[config.loop]`. `review_plugin` runs that plugin through
/// the core and verifies its receipt; `review_command` runs an adapter, whose answers must carry a
/// receipt that verifies when `review_trusted_keys` is set. Neither: REVIEW is incomplete.
fn reviewer(api: &dyn Api, state: &std::path::Path, timeout_secs: u64) -> Result<Box<dyn Reviewer>, ErrorBody> {
    let keys = review::keyring(&api.config("review_trusted_keys"), api.config("review_allow_fake_engine") == true)
        .map_err(|e| fail("bad_config", e))?;
    let command = strings(&api.config("review_command"));
    let plugin = api.config("review_plugin").as_str().unwrap_or_default().to_string();
    match (plugin.is_empty(), keys) {
        (false, _) if !command.is_empty() => Err(fail(
            "bad_config",
            "review_plugin and review_command are both set. Fix: keep one of them in [config.loop].",
        )),
        (false, None) => Err(fail(
            "bad_config",
            format!("review_plugin = {plugin:?} needs review_trusted_keys: a receipt is checked against the operator's keys, never its own. Fix: add the review signing key's public half to review_trusted_keys in [config.loop]."),
        )),
        (false, Some(keys)) => Ok(Box::new(PluginReviewer {
            via: rita_gate::invoke::via(&api.config("rita_command"), state).map_err(|e| fail("bad_config", e))?,
            plugin,
            keys,
            tier: api.config("review_tier").as_str().unwrap_or("full").to_string(),
            timeout_secs,
        })),
        (true, Some(keys)) => Ok(Box::new(Checked {
            inner: CommandAdapters { worker: vec![], reviewer: command, shipper: vec![], timeout_secs },
            keys,
        })),
        (true, None) => Ok(Box::new(CommandAdapters { worker: vec![], reviewer: command, shipper: vec![], timeout_secs })),
    }
}

/// One metering record per model stage. The worker's own token counts, priced by the core.
fn meter(api: &dyn Api, row: &Row) {
    if let Some(w) = row.worker.as_ref().filter(|w| !w.model.is_empty() && w.input_tokens + w.output_tokens > 0) {
        let purpose = format!(
            "loop.{}",
            serde_json::to_value(row.stage).ok().and_then(|v| v.as_str().map(str::to_lowercase)).unwrap_or_default()
        );
        let _ = api.meter(&w.model, w.input_tokens, w.output_tokens, &purpose);
    }
}

fn invoke(action: &str, args: &Value, api: &dyn Api) -> Result<Value, ErrorBody> {
    let state = state_dir(api)?;
    let mut store = JsonFileStore::open(state.join("ledger")).map_err(|e| fail("store", e.to_string()))?;
    let clock = SystemClock;
    let run = args["run"].as_str().unwrap_or("");
    if action != "start" && run.is_empty() {
        return Err(fail("bad_args", format!("{action} needs args.run. Fix: pass the run id that start returned.")));
    }
    let result = match action {
        "start" => {
            let cfg = run_config(args, api, &state)?;
            engine::start(&mut store, &mut GitProbe, &clock, cfg).map(|row| json!({"row": row}))
        }
        "status" => engine::status(&store, run).map(|(row, state)| json!({"row": row, "state": state})),
        "stop" => engine::stop(&mut store, &clock, run).map(|row| json!({"row": row})),
        "render" => store.rows(run).map_err(FireError::from).and_then(|rows| {
            if rows.is_empty() {
                return Err(FireError::UnknownRun(run.to_string()));
            }
            let text: Vec<String> = rows.iter().filter(|r| r.kind == KIND_STAGE).map(Row::render_legacy).collect();
            Ok(json!({"text": text.join("\n")}))
        }),
        "step" => {
            let timeout_secs = api.config("adapter_timeout_secs").as_u64().unwrap_or(3600);
            let command = |key: &str| strings(&api.config(key));
            // Three seams, one type: each holds only its own command.
            let mut worker =
                CommandAdapters { worker: command("worker_command"), reviewer: vec![], shipper: vec![], timeout_secs };
            let mut reviewer = reviewer(api, &state, timeout_secs)?;
            let mut shipper =
                CommandAdapters { worker: vec![], reviewer: vec![], shipper: command("forge_command"), timeout_secs };
            let mut worktree = WorktreeRunner;
            let mut container;
            let kind = api.config("runner");
            let runner: &mut dyn Runner = match kind.as_str().unwrap_or("worktree") {
                "worktree" => &mut worktree,
                "container" => {
                    container = ContainerRunner {
                        runtime: api.config("container_runtime").as_str().unwrap_or("podman").to_string(),
                        image: api.config("image").as_str().unwrap_or("").to_string(),
                    };
                    &mut container
                }
                other => {
                    return Err(fail(
                        "bad_config",
                        format!("unknown runner {other:?}. Fix: set runner to worktree or container in [config.loop]."),
                    ))
                }
            };
            let owner =
                args["owner"].as_str().map(str::to_string).unwrap_or_else(|| format!("pid-{}", std::process::id()));
            let mut deps = Deps {
                store: &mut store,
                worker: &mut worker,
                runner,
                probe: &mut GitProbe,
                reviewer: reviewer.as_mut(),
                shipper: &mut shipper,
                clock: &clock,
            };
            engine::fire(&mut deps, run, &owner).map(|row| {
                meter(api, &row);
                json!({"row": row})
            })
        }
        other => return Err(fail("unknown_action", format!("no action named {other}"))),
    };
    result.map_err(fire_error)
}

/// The plugin: one handler per action.
pub fn plugin() -> Handlers {
    let mut p = Handlers::new("loop");
    for action in ACTIONS {
        p.action(action, move |args, api| invoke(action, args, api));
    }
    p
}
