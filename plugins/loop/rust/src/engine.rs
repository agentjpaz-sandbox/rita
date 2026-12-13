//! One fire = one stage. The engine briefs the stage's worker (if it has one), measures the
//! evidence itself, asks the machine what comes next, and appends exactly one stage row.

use crate::adapters::{
    artifact_present, iso8601, review_state, scope_evidence, spec_evidence, Clock, Probe, ReviewRequest, Reviewer,
    ShipRequest, Shipper, StageBrief, Worker,
};
use crate::claim::ClaimError;
use crate::ledger::{GroundTruth, Row, Storage, StoreError, WorkerInfo, KIND_COMPLETE, KIND_STAGE, KIND_START};
use crate::machine::{
    budget_precheck, step, Budgets, Counters, DiffState, Evidence, LoopKind, LoopState, ReadOnly, ShipState, Stage,
    StepResult, Transition,
};
use crate::runner::{run_check, Limits, Runner, VerifySpec};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::path::PathBuf;

fn default_ttl() -> u64 {
    3600
}
fn default_base() -> String {
    "HEAD".into()
}

#[derive(Serialize, Deserialize, Clone, PartialEq, Debug)]
pub struct RunConfig {
    pub kind: LoopKind,
    /// A task or ticket id. Used in the branch name and in paths: letters, digits, `.`, `_`, `-`.
    pub subject: String,
    pub task: String,
    /// The checkout the work is for. The loop never writes to it; it works in its own worktree.
    pub repo: PathBuf,
    #[serde(default = "default_base")]
    pub base: String,
    /// Where workspaces and artifacts live.
    pub state_dir: PathBuf,
    /// The operator's judgement that the change is trivial, which skips SPEC. Not the worker's.
    #[serde(default)]
    pub trivial: bool,
    #[serde(default)]
    pub verify: VerifySpec,
    #[serde(default)]
    pub budgets: Budgets,
    #[serde(default)]
    pub limits: Limits,
    /// Stage alias -> model, as the profile binds them. An unbound alias refuses the start.
    #[serde(default)]
    pub aliases: BTreeMap<String, String>,
    #[serde(default = "default_ttl")]
    pub claim_ttl_secs: u64,
    // Filled in by `start`.
    #[serde(default)]
    pub workspace: PathBuf,
    #[serde(default)]
    pub artifacts: PathBuf,
    #[serde(default)]
    pub branch: String,
    #[serde(default)]
    pub base_sha: String,
}

impl RunConfig {
    pub fn required_aliases(kind: LoopKind) -> &'static [&'static str] {
        match kind {
            LoopKind::DevLoop => &["plan", "test", "write", "review-1", "review-2"],
            LoopKind::Investigate => &["plan"],
        }
    }
}

#[derive(Debug, PartialEq)]
pub enum FireError {
    UnknownRun(String),
    /// The run has ended; the value is its outcome.
    Terminal(String),
    AlreadyRunning {
        owner: String,
        expires_at: u64,
    },
    UnboundAlias(String),
    BadConfig(String),
    Setup(String),
    Store(String),
}

impl FireError {
    pub fn code(&self) -> &'static str {
        match self {
            FireError::UnknownRun(_) => "unknown_run",
            FireError::Terminal(_) => "terminal",
            FireError::AlreadyRunning { .. } => "already_running",
            FireError::UnboundAlias(_) => "unbound_alias",
            FireError::BadConfig(_) => "bad_config",
            FireError::Setup(_) => "setup",
            FireError::Store(_) => "store",
        }
    }
}

impl std::fmt::Display for FireError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            FireError::UnknownRun(r) => write!(f, "no run named {r}"),
            FireError::Terminal(o) => write!(f, "the run has ended ({o})"),
            FireError::AlreadyRunning { owner, expires_at } => {
                write!(f, "the subject is claimed by {owner} until {}", iso8601(*expires_at))
            }
            FireError::UnboundAlias(a) => write!(f, "alias:{a} is not bound to a model in the profile"),
            FireError::BadConfig(m) => write!(f, "bad run configuration: {m}"),
            FireError::Setup(m) => write!(f, "setup failed: {m}"),
            FireError::Store(m) => write!(f, "{m}"),
        }
    }
}

impl From<StoreError> for FireError {
    fn from(e: StoreError) -> Self {
        FireError::Store(e.to_string())
    }
}

pub struct Deps<'a> {
    pub store: &'a mut dyn Storage,
    pub worker: &'a mut dyn Worker,
    pub runner: &'a mut dyn Runner,
    pub probe: &'a mut dyn Probe,
    pub reviewer: &'a mut dyn Reviewer,
    pub shipper: &'a mut dyn Shipper,
    pub clock: &'a dyn Clock,
}

fn subject_ok(s: &str) -> bool {
    !s.is_empty()
        && !s.starts_with(['-', '.'])
        && s.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
}

fn config_of(rows: &[Row]) -> Result<RunConfig, FireError> {
    let start = rows
        .first()
        .filter(|r| r.kind == KIND_START)
        .ok_or_else(|| FireError::Store("the run has no start row".into()))?;
    let cfg = start.config.clone().ok_or_else(|| FireError::Store("the start row has no configuration".into()))?;
    serde_json::from_value(cfg)
        .map_err(|e| FireError::Store(format!("the start row's configuration does not parse: {e}")))
}

/// Start a run, or return the head of the run already open for this subject.
pub fn start(
    store: &mut dyn Storage,
    probe: &mut dyn Probe,
    clock: &dyn Clock,
    mut cfg: RunConfig,
) -> Result<Row, FireError> {
    if !subject_ok(&cfg.subject) {
        return Err(FireError::BadConfig("the subject must be letters, digits, '.', '_' or '-'".into()));
    }
    for alias in RunConfig::required_aliases(cfg.kind) {
        if cfg.aliases.get(*alias).is_none_or(|m| m.trim().is_empty()) {
            return Err(FireError::UnboundAlias(alias.to_string()));
        }
    }
    let name = cfg.kind.as_str();
    let all = store.all()?;
    let mine: Vec<&Row> = all.iter().filter(|r| r.loop_name == name && r.subject == cfg.subject).collect();
    let mut runs: Vec<&str> = mine.iter().map(|r| r.run.as_str()).collect();
    runs.dedup();
    if let Some(last_run) = runs.last() {
        let head = mine.iter().rev().find(|r| r.run == *last_run).expect("a run has rows");
        if head.kind != KIND_COMPLETE {
            // A duplicate start returns the existing run handle.
            return Ok((*head).clone());
        }
    }
    let run = format!("{name}-{}-{}", cfg.subject, runs.len() + 1);
    cfg.workspace = cfg.state_dir.join("workspaces").join(&run);
    cfg.artifacts = cfg.state_dir.join("artifacts").join(&run);
    cfg.branch = match cfg.kind {
        LoopKind::DevLoop => format!("{name}/{}-{}", cfg.subject, runs.len() + 1),
        LoopKind::Investigate => String::new(),
    };
    std::fs::create_dir_all(&cfg.artifacts).map_err(|e| FireError::Setup(e.to_string()))?;
    cfg.base_sha = probe.prepare(&cfg.repo, &cfg.workspace, &cfg.branch, &cfg.base).map_err(FireError::Setup)?;
    let tree = probe.tree_sha(&cfg.workspace).map_err(FireError::Setup)?;
    let first = cfg.kind.first_stage();
    let row = Row {
        v: 1,
        kind: KIND_START.into(),
        loop_name: name.into(),
        run,
        subject: cfg.subject.clone(),
        seq: 0,
        fire: 0,
        stage: first,
        attempt: 0,
        result: None,
        reason: String::new(),
        evidence: None,
        ground_truth: None,
        claim_unverified: false,
        worker: None,
        tree_sha: tree,
        head_sha: cfg.base_sha.clone(),
        base_sha: cfg.base_sha.clone(),
        next_stage: first,
        counters: Counters::default(),
        outcome: None,
        pr: None,
        review_receipt: None,
        config: Some(serde_json::to_value(&cfg).map_err(|e| FireError::BadConfig(e.to_string()))?),
        ts: iso8601(clock.now()),
    };
    store.append(&row)?;
    Ok(row)
}

/// The head row and the state it implies.
pub fn status(store: &dyn Storage, run: &str) -> Result<(Row, LoopState), FireError> {
    let head = store.head(run)?.ok_or_else(|| FireError::UnknownRun(run.to_string()))?;
    let state = head.state();
    Ok((head, state))
}

fn complete_row(prev: &Row, outcome: &str, clock: &dyn Clock) -> Row {
    Row {
        kind: KIND_COMPLETE.into(),
        seq: prev.seq + 1,
        stage: prev.next_stage,
        attempt: 0,
        result: None,
        reason: String::new(),
        evidence: None,
        ground_truth: None,
        claim_unverified: false,
        worker: None,
        outcome: Some(outcome.into()),
        config: None,
        ts: iso8601(clock.now()),
        ..prev.clone()
    }
}

fn outcome_for(stage: Stage) -> &'static str {
    if stage == Stage::Done {
        "done"
    } else {
        "needs_review"
    }
}

/// The operator's stop. Ends the run with outcome `stopped`.
pub fn stop(store: &mut dyn Storage, clock: &dyn Clock, run: &str) -> Result<Row, FireError> {
    let head = store.head(run)?.ok_or_else(|| FireError::UnknownRun(run.to_string()))?;
    if head.kind == KIND_COMPLETE {
        return Err(FireError::Terminal(head.outcome.unwrap_or_default()));
    }
    let mut row = complete_row(&head, "stopped", clock);
    row.next_stage = Stage::Escalated;
    store.append(&row)?;
    Ok(row)
}

/// Run exactly one stage of `run` and append its row. `owner` identifies this process for the claim.
pub fn fire(deps: &mut Deps, run: &str, owner: &str) -> Result<Row, FireError> {
    let rows = deps.store.rows(run)?;
    let head = rows.last().cloned().ok_or_else(|| FireError::UnknownRun(run.to_string()))?;
    if head.kind == KIND_COMPLETE {
        return Err(FireError::Terminal(head.outcome.unwrap_or_default()));
    }
    let cfg = config_of(&rows)?;
    let key = format!("{}/{}", head.loop_name, head.subject);
    match deps.store.claim(&key, owner, deps.clock.now(), cfg.claim_ttl_secs) {
        Ok(_) => {}
        Err(ClaimError::AlreadyRunning { owner, expires_at }) => {
            return Err(FireError::AlreadyRunning { owner, expires_at })
        }
        Err(e) => return Err(FireError::Store(e.to_string())),
    }
    // Re-read under the claim: another fire may have finished between the read and the claim.
    let result = match deps.store.rows(run) {
        Ok(rows) => fire_claimed(deps, &cfg, &rows),
        Err(e) => Err(e.into()),
    };
    let _ = deps.store.release(&key, owner);
    result
}

fn fire_claimed(deps: &mut Deps, cfg: &RunConfig, rows: &[Row]) -> Result<Row, FireError> {
    let head = rows.last().expect("checked by the caller");
    if head.kind == KIND_COMPLETE {
        return Err(FireError::Terminal(head.outcome.clone().unwrap_or_default()));
    }
    let state = head.state();
    let stage = state.stage;

    // A crash between a terminal stage row and its completion row: finish the bookkeeping only.
    if stage.terminal() {
        let done = complete_row(head, outcome_for(stage), deps.clock);
        deps.store.append(&done)?;
        return Ok(done);
    }

    let mut row = Row {
        kind: KIND_STAGE.into(),
        seq: head.seq + 1,
        stage,
        result: None,
        reason: String::new(),
        evidence: None,
        ground_truth: None,
        claim_unverified: false,
        worker: None,
        outcome: None,
        config: None,
        review_receipt: None,
        ..head.clone()
    };

    let transition: Transition = if let Some(t) = budget_precheck(&state, &cfg.budgets) {
        t
    } else {
        let attempt = state.counters.attempts.get(&stage).copied().unwrap_or(0) + 1;
        let mut claimed = false;
        let mut worker_error = String::new();

        if let Some(alias) = stage.alias() {
            let model = cfg.aliases.get(alias).cloned().ok_or_else(|| FireError::UnboundAlias(alias.to_string()))?;
            let brief = StageBrief {
                run: head.run.clone(),
                subject: head.subject.clone(),
                stage,
                attempt,
                alias: alias.to_string(),
                model: model.clone(),
                prompt: prompt_for(stage).to_string(),
                task: cfg.task.clone(),
                workspace: cfg.workspace.clone(),
                artifacts: cfg.artifacts.clone(),
                feedback: feedback_for(head),
            };
            let mut info = WorkerInfo {
                agent: format!("loop-{}", stage.as_str().to_lowercase()),
                alias: alias.into(),
                model,
                ..WorkerInfo::default()
            };
            match deps.worker.run(&brief) {
                Ok(report) => {
                    claimed = report.claimed_done;
                    info.claimed_done = report.claimed_done;
                    info.claimed_check_passes = report.claimed_check_passes;
                    info.input_tokens = report.input_tokens;
                    info.output_tokens = report.output_tokens;
                }
                Err(e) => worker_error = e,
            }
            row.worker = Some(info);
        }

        // The evidence is measured here, after the worker has finished, by this process.
        let tree = deps.probe.tree_sha(&cfg.workspace);
        if let Ok(t) = &tree {
            row.tree_sha = t.clone();
        }
        let evidence = match stage {
            Stage::Investigate => Evidence::Investigate(match (&tree, deps.probe.head_sha(&cfg.workspace)) {
                (Ok(t), Ok(h)) if *t != head.tree_sha || h != cfg.base_sha => ReadOnly::Wrote,
                (Ok(_), Ok(_)) => match artifact_present(&cfg.artifacts, "answer.md") {
                    Some(true) => ReadOnly::Answered,
                    Some(false) => ReadOnly::NoAnswer,
                    None => ReadOnly::Errored,
                },
                _ => ReadOnly::Errored,
            }),
            Stage::Understand => Evidence::Understand(scope_evidence(&cfg.artifacts, cfg.trivial)),
            Stage::Spec => Evidence::Spec(spec_evidence(&cfg.artifacts)),
            Stage::TestFirst | Stage::SelfVerify => {
                let outcome = run_check(deps.runner, &cfg.workspace, &cfg.verify, &cfg.limits);
                row.ground_truth = Some(GroundTruth::from(&outcome));
                // The check may itself write files; fingerprint the workspace after it.
                if let Ok(t) = deps.probe.tree_sha(&cfg.workspace) {
                    row.tree_sha = t;
                }
                if stage == Stage::SelfVerify {
                    // What the coder said about the check, to compare with what the check did.
                    claimed = rows
                        .iter()
                        .rev()
                        .find(|r| r.kind == KIND_STAGE && r.stage == Stage::Implement)
                        .and_then(|r| r.worker.as_ref())
                        .is_some_and(|w| w.claimed_check_passes);
                }
                Evidence::Check(outcome.state)
            }
            Stage::Implement => Evidence::Implement(match &tree {
                Ok(t) if *t != head.tree_sha => DiffState::Changed,
                Ok(_) => DiffState::Empty,
                Err(_) => DiffState::Errored,
            }),
            Stage::Review => {
                let round = state.counters.review_back_edges + 1;
                let alias = if round <= 1 { "review-1" } else { "review-2" };
                let model =
                    cfg.aliases.get(alias).cloned().ok_or_else(|| FireError::UnboundAlias(alias.to_string()))?;
                match &tree {
                    Err(_) => Evidence::Review(crate::machine::ReviewState::Errored),
                    Ok(t) => {
                        let answer = deps.reviewer.review(&ReviewRequest {
                            run: head.run.clone(),
                            workspace: cfg.workspace.clone(),
                            tree_sha: t.clone(),
                            base_sha: cfg.base_sha.clone(),
                            round,
                            alias: alias.into(),
                            model: model.clone(),
                            artifacts: cfg.artifacts.clone(),
                        });
                        let mut info =
                            WorkerInfo { agent: "review".into(), alias: alias.into(), model, ..WorkerInfo::default() };
                        if let Ok(Some(r)) = &answer {
                            row.review_receipt = Some(r.digest.clone());
                            info.same_family_as_writer = r.same_family_as_writer;
                            if !r.summary.is_empty() {
                                row.reason = r.summary.clone();
                            }
                        }
                        if let Err(e) = &answer {
                            worker_error = e.clone();
                        }
                        row.worker = Some(info);
                        Evidence::Review(review_state(&answer, t))
                    }
                }
            }
            Stage::Ship => Evidence::Ship(ship(deps, cfg, head, &tree, &mut row, &mut worker_error)),
            Stage::Done | Stage::Escalated => unreachable!("terminal stages return above"),
        };
        row.evidence = Some(evidence.clone());
        let mut t = step(&state, &evidence, claimed, &cfg.budgets);
        if !worker_error.is_empty() {
            t.reason = format!("{}; {worker_error}", t.reason);
        }
        if !row.reason.is_empty() {
            // The reviewer's summary of blocking findings rides along for the next brief.
            t.reason = format!("{}; {}", t.reason, row.reason);
        }
        t
    };

    row.fire = transition.counters.fires;
    row.attempt = transition.attempt;
    row.result = Some(transition.result);
    row.reason = transition.reason;
    row.claim_unverified = transition.claim_unverified;
    row.next_stage = transition.next;
    row.counters = transition.counters;
    row.ts = iso8601(deps.clock.now());
    deps.store.append(&row)?;
    if row.next_stage.terminal() {
        deps.store.append(&complete_row(&row, outcome_for(row.next_stage), deps.clock))?;
    }
    Ok(row)
}

/// SHIP: commit the reviewed tree on the run's branch and open a draft pull request. Nothing
/// here can merge or mark a pull request ready.
fn ship(
    deps: &mut Deps,
    cfg: &RunConfig,
    head: &Row,
    tree: &Result<String, String>,
    row: &mut Row,
    error: &mut String,
) -> ShipState {
    let tree = match tree {
        Ok(t) => t,
        Err(e) => {
            *error = e.clone();
            return ShipState::Errored;
        }
    };
    // `head` is the REVIEW row that passed. Only the tree it reviewed may ship.
    if head.stage != Stage::Review || head.review_receipt.is_none() || *tree != head.tree_sha {
        *error = "the workspace is not the tree the review receipt covers".into();
        return ShipState::Errored;
    }
    row.review_receipt = head.review_receipt.clone();
    let title = cfg.task.lines().next().unwrap_or("").trim();
    let title = if title.is_empty() { cfg.subject.clone() } else { title.chars().take(72).collect() };
    let message = format!(
        "{title}\n\nSubject: {}\nLoop-Run: {}\nReview-Receipt: {}",
        cfg.subject,
        head.run,
        head.review_receipt.clone().unwrap_or_default()
    );
    let head_sha = match deps.probe.commit(&cfg.workspace, &message) {
        Ok(h) => h,
        Err(e) => {
            *error = e;
            return ShipState::Errored;
        }
    };
    row.head_sha = head_sha.clone();
    let req = ShipRequest {
        run: head.run.clone(),
        repo: cfg.repo.clone(),
        branch: cfg.branch.clone(),
        head_sha,
        base: cfg.base.clone(),
        title,
        draft: true,
    };
    match deps.shipper.open_draft(&req) {
        Ok(pr) => {
            row.pr = Some(pr);
            ShipState::Opened { pr }
        }
        Err(e) => {
            *error = e;
            ShipState::Errored
        }
    }
}

fn prompt_for(stage: Stage) -> &'static str {
    match stage {
        Stage::Investigate => include_str!("../../prompts/investigate.md"),
        Stage::Understand => include_str!("../../prompts/understand.md"),
        Stage::Spec => include_str!("../../prompts/spec.md"),
        Stage::TestFirst => include_str!("../../prompts/tester.md"),
        Stage::Implement => include_str!("../../prompts/coder.md"),
        _ => "",
    }
}

fn feedback_for(head: &Row) -> String {
    if head.result != Some(StepResult::BackEdge) {
        return String::new();
    }
    match &head.ground_truth {
        Some(g) => format!("The check `{}` exited {:?}:\n{}", g.cmd.join(" "), g.exit_code, g.output_tail),
        None => head.reason.clone(),
    }
}

/// Fire until the run ends. Each stage is still its own fire and its own row; this is a
/// convenience for the CLI and the tests, bounded so a defect cannot spin.
pub fn run_to_terminal(deps: &mut Deps, run: &str, owner: &str) -> Result<Vec<Row>, FireError> {
    let mut rows = Vec::new();
    for _ in 0..64 {
        match fire(deps, run, owner) {
            Ok(row) => rows.push(row),
            Err(FireError::Terminal(_)) => return Ok(rows),
            Err(e) => return Err(e),
        }
    }
    Err(FireError::Store("the run did not end within 64 fires".into()))
}
