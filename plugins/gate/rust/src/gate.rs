//! The merge gate: the steps in order, each with the exit code it fails with.
//!
//! | Step | Does | Fails with |
//! | --- | --- | --- |
//! | arguments | repository and pull request (or head branch) are well formed | 5 |
//! | resolve-pr | the pull request exists and is open | 3 |
//! | empty-diff | a pull request that changes no file is closed | 7 |
//! | lock | one run per pull request (merge only) | 11 |
//! | review | diff, comments and receipts are read; reuse or re-review; the verdict is published as a commit status | 6, 8, 10, 12 |
//! | no-merge | reviewed clean and asked to stop: left open | 0 |
//! | ci | required contexts or the advisory rule; poll until the deadline (merge only) | 1, 2, 3 |
//! | head-stability | the head is still the reviewed commit | 9 |
//! | final-review-evidence | receipts are read again: blocking wins, and some verdict must name this head | 6, 8, 10 |
//! | merge-payload | squash message with `Reviewed-SHA` and `Merged-By` trailers | |
//! | merge-api | merge pinned to the reviewed head | 4, 9 |
//! | merge-verification | the pull request is merged at source | 4 |
//!
//! Every non-zero exit means nothing was merged.

use crate::decide::{
    ci_state, reuse_decision, review_action, review_state, CiInput, CiState, Reuse, ReviewAction, ReviewState,
};
use crate::lock::{LockError, PrLock};
use crate::receipt::{authenticate, sha256_hex, Keyring, Verdict, Verified};
use crate::status;
use rita_forge::{Comment, ErrorKind, Forge, Merge, MergeMethod, Pr, PrPatch, PrState, Repo};
use serde::Serialize;
use serde_json::Value;
use std::path::PathBuf;

/// The gate's exit codes. Callers program against the numbers.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum Exit {
    /// Allowed: merged, or checked and found mergeable, or reviewed clean and left open.
    Ok = 0,
    CiFailed = 1,
    /// CI did not finish before the deadline (or, when only checking, has not finished).
    CiTimeout = 2,
    /// No usable pull request, or its CI evidence could not be read.
    NoPr = 3,
    /// The merge was refused or did not land.
    MergeFailed = 4,
    BadArguments = 5,
    /// A blocking review verdict stands for the head.
    Blocking = 6,
    /// The pull request changes nothing. It is closed (merge only).
    EmptyDiff = 7,
    /// No valid review verdict for the head, or the review evidence could not be read. Fail closed.
    ReviewIncomplete = 8,
    /// The head moved while the gate was running.
    HeadMoved = 9,
    /// The review status could not be published.
    CannotPublish = 10,
    /// Another run holds the pull request's lock, or locking is unavailable.
    Locked = 11,
    /// No review slot in time. Nothing ran.
    ReviewDeferred = 12,
}

impl Exit {
    pub const ALL: [Exit; 13] = [
        Exit::Ok,
        Exit::CiFailed,
        Exit::CiTimeout,
        Exit::NoPr,
        Exit::MergeFailed,
        Exit::BadArguments,
        Exit::Blocking,
        Exit::EmptyDiff,
        Exit::ReviewIncomplete,
        Exit::HeadMoved,
        Exit::CannotPublish,
        Exit::Locked,
        Exit::ReviewDeferred,
    ];

    pub fn code(self) -> u8 {
        self as u8
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    /// The gate acts: it publishes the status, closes an empty pull request, merges.
    Enforce,
    /// The gate decides and reports, and changes nothing on the forge.
    Shadow,
}

#[derive(Debug, Clone)]
pub struct Config {
    /// The commit status context. Branch protection requires it by this exact string.
    pub status_context: String,
    pub ci_timeout_s: u64,
    pub ci_poll_s: u64,
    /// How many times a transient reviewer failure is tried in all.
    pub review_attempts: u32,
    pub mode: Mode,
    /// Where pull request locks live. `None` means merges are refused.
    pub lock_dir: Option<PathBuf>,
    pub merge_method: MergeMethod,
    /// The least review tier whose clean verdict counts: `quick` or `full`.
    pub min_review_tier: String,
    /// Tiers outside the quick < full order (`hotfix`) whose clean verdict counts. Empty by default.
    pub extra_review_tiers: Vec<String>,
}

/// The order of the ranked review tiers. A tier that is not here has no rank.
pub fn tier_rank(tier: &str) -> Option<u8> {
    match tier {
        "quick" => Some(0),
        "full" => Some(1),
        _ => None,
    }
}

impl Config {
    /// Why a clean verdict of this tier does not count, or `None` when it does.
    pub fn tier_refusal(&self, tier: &str) -> Option<String> {
        if self.extra_review_tiers.iter().any(|t| t == tier) {
            return None;
        }
        let min = &self.min_review_tier;
        match (tier_rank(tier), tier_rank(min)) {
            (Some(have), Some(need)) if have >= need => None,
            (Some(_), _) => Some(format!(
                "the review tier is {tier:?}, below the minimum {min:?} this profile requires (min_review_tier). Run the review at tier {min:?}"
            )),
            (None, _) => Some(format!(
                "the review tier {tier:?} is not accepted: the profile does not list it in extra_review_tiers. Run the review at tier {min:?}"
            )),
        }
    }
}

impl Default for Config {
    fn default() -> Config {
        Config {
            status_context: "rita/review".to_string(),
            ci_timeout_s: 900,
            ci_poll_s: 10,
            review_attempts: 2,
            mode: Mode::Enforce,
            lock_dir: None,
            merge_method: MergeMethod::Squash,
            min_review_tier: "full".to_string(),
            extra_review_tiers: Vec::new(),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Action {
    /// Decide only. Reads the forge, writes nothing.
    Check,
    /// Decide and publish the review verdict as a commit status.
    Status,
    /// Run the whole gate. With `no_merge`, stop after a clean review and leave the pull request open.
    Merge { no_merge: bool },
}

#[derive(Debug, Clone)]
pub struct Request {
    pub repo: String,
    /// The pull request number. Preferred over a branch name.
    pub pr: Option<u64>,
    /// The head branch, when no number is given. The gate never creates a branch or a pull request.
    pub head: Option<String>,
    pub action: Action,
    /// Who is merging, for the `Merged-By` trailer. Supplied by the core, not by the agent.
    pub actor: String,
    pub session: String,
}

/// Where receipts come from. Read at the review step and again just before the merge, so a
/// verdict recorded while the gate was waiting is seen.
pub trait ReceiptSource {
    fn receipts(&self, repo: &Repo, pr: u64) -> Result<Vec<Value>, String>;
}

impl ReceiptSource for Vec<Value> {
    fn receipts(&self, _repo: &Repo, _pr: u64) -> Result<Vec<Value>, String> {
        Ok(self.clone())
    }
}

/// What a reviewer run returned: its exit code and, when it reached a verdict, the receipt.
#[derive(Default)]
pub struct ReviewRun {
    pub rc: i32,
    pub receipt: Option<Value>,
    /// Why the reviewer could not run or finish, with the fix, when it says.
    pub note: String,
}

/// The seam to the review plugin. The gate calls it only when no recorded verdict can be reused.
pub trait Reviewer {
    fn review(&self, repo: &Repo, pr: &Pr, attempt: u32) -> ReviewRun;
}

pub trait Clock {
    fn now_ms(&self) -> i64;
    fn sleep_ms(&self, ms: u64);
}

pub struct SystemClock;

impl Clock for SystemClock {
    fn now_ms(&self) -> i64 {
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_millis() as i64)
    }

    fn sleep_ms(&self, ms: u64) {
        std::thread::sleep(std::time::Duration::from_millis(ms));
    }
}

#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct Evidence {
    pub pr: Option<u64>,
    /// The head commit the decision is about.
    pub head: Option<String>,
    pub diff_sha256: Option<String>,
    /// Digest of the receipt that decided the review step.
    pub receipt: Option<String>,
    pub verdict: Option<String>,
    pub ci: Option<String>,
    /// Receipts that were offered and not counted, with the reason for each.
    pub rejected_receipts: Vec<String>,
    /// The status the gate published, as `state: description`.
    pub status_published: Option<String>,
    pub merged: bool,
    pub merge_sha: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Outcome {
    /// `allow` or `deny`.
    pub decision: &'static str,
    pub exit: u8,
    /// The step that decided.
    pub step: &'static str,
    pub reasons: Vec<String>,
    pub evidence: Evidence,
    /// The steps that ran, in order.
    pub steps: Vec<&'static str>,
    /// True when the gate ran in shadow mode and changed nothing.
    pub shadow: bool,
}

impl Outcome {
    pub fn exit(&self) -> Exit {
        Exit::ALL[self.exit as usize]
    }
}

pub struct Gate<'a> {
    pub forge: &'a dyn Forge,
    pub keys: &'a Keyring,
    pub receipts: &'a dyn ReceiptSource,
    pub clock: &'a dyn Clock,
    pub reviewer: Option<&'a dyn Reviewer>,
    pub cfg: Config,
}

/// A step's failure: the exit code and why.
type Stop = (Exit, String);

struct Run<'g, 'a> {
    gate: &'g Gate<'a>,
    steps: Vec<&'static str>,
    evidence: Evidence,
    /// Receipts the reviewer handed over during this run. Kept so the final look still sees them
    /// if the receipt source has not caught up.
    fresh: Vec<Verified>,
}

impl Gate<'_> {
    pub fn run(&self, req: &Request) -> Outcome {
        let mut run = Run { gate: self, steps: Vec::new(), evidence: Evidence::default(), fresh: Vec::new() };
        let (exit, reasons) = match run.steps(req) {
            Ok(reason) => (Exit::Ok, vec![reason]),
            Err((exit, reason)) => (exit, vec![reason]),
        };
        Outcome {
            decision: if exit == Exit::Ok { "allow" } else { "deny" },
            exit: exit.code(),
            step: run.steps.last().copied().unwrap_or("arguments"),
            reasons,
            evidence: run.evidence,
            steps: run.steps,
            shadow: self.cfg.mode == Mode::Shadow,
        }
    }
}

impl Run<'_, '_> {
    fn enter(&mut self, step: &'static str) {
        self.steps.push(step);
    }

    fn acts(&self) -> bool {
        self.gate.cfg.mode == Mode::Enforce
    }

    fn steps(&mut self, req: &Request) -> Result<String, Stop> {
        let (forge, cfg) = (self.gate.forge, &self.gate.cfg);
        let merging = matches!(req.action, Action::Merge { .. });

        self.enter("arguments");
        let repo = Repo::parse(&req.repo).map_err(|e| (Exit::BadArguments, e.message))?;
        match (req.pr, req.head.as_deref()) {
            (Some(0), _) => return Err((Exit::BadArguments, "the pull request number must be at least 1".into())),
            (None, None) => return Err((Exit::BadArguments, "name a pull request number or a head branch".into())),
            (None, Some(h)) if h.is_empty() || h.starts_with('-') => {
                return Err((Exit::BadArguments, format!("{h:?} is not a branch name")));
            }
            _ => {}
        }
        if cfg.status_context.trim().is_empty() {
            return Err((Exit::BadArguments, "the status context is empty".into()));
        }

        self.enter("resolve-pr");
        let pr = match (req.pr, req.head.as_deref()) {
            (Some(n), _) => forge.pr(&repo, n).map_err(|e| (Exit::NoPr, format!("pull request {n}: {e}")))?,
            (None, head) => {
                let head = head.unwrap_or_default();
                forge
                    .find_pr(&repo, head)
                    .map_err(|e| (Exit::NoPr, format!("looking for a pull request on {head}: {e}")))?
                    .ok_or_else(|| (Exit::NoPr, format!("no open pull request has the head branch {head}")))?
            }
        };
        let n = pr.number;
        self.evidence.pr = Some(n);
        self.evidence.head = Some(pr.head_sha.clone());
        if pr.merged {
            self.evidence.merged = true;
            return Ok(format!("pull request {n} is already merged"));
        }
        if pr.state != PrState::Open {
            return Err((Exit::NoPr, format!("pull request {n} is closed")));
        }
        if req.action == (Action::Merge { no_merge: false }) && pr.draft {
            return Err((Exit::NoPr, format!("pull request {n} is a draft; mark it ready before merging")));
        }

        self.enter("empty-diff");
        if pr.changed_files == Some(0) {
            if merging && self.acts() {
                let close = PrPatch { state: Some(PrState::Closed), ..PrPatch::default() };
                forge.edit_pr(&repo, n, &close).map_err(|e| {
                    (Exit::EmptyDiff, format!("pull request {n} changes nothing and could not be closed: {e}"))
                })?;
                return Err((Exit::EmptyDiff, format!("pull request {n} changes nothing; closed")));
            }
            return Err((Exit::EmptyDiff, format!("pull request {n} changes nothing")));
        }

        let _lock = if merging {
            self.enter("lock");
            let dir = cfg.lock_dir.as_deref().ok_or_else(|| {
                (
                    Exit::Locked,
                    "no lock directory is configured; a run that cannot prove it is alone does not merge".to_string(),
                )
            })?;
            Some(PrLock::acquire(dir, &req.repo, n).map_err(|e| match e {
                LockError::Held => (Exit::Locked, format!("another gate run holds the lock for {}#{n}", req.repo)),
                LockError::Unavailable(why) => (Exit::Locked, format!("the lock is unavailable: {why}")),
            })?)
        } else {
            None
        };

        self.enter("review");
        let head = pr.head_sha.clone();
        let publish = req.action != Action::Check;
        let diff =
            forge.diff(&repo, n).map_err(|e| (Exit::ReviewIncomplete, format!("the diff could not be read: {e}")))?;
        let diff_sha = sha256_hex(&diff);
        self.evidence.diff_sha256 = Some(diff_sha.clone());
        let (mut receipts, comments) = self.read_evidence(&repo, n)?;
        if let Some(reviewer) = self.gate.reviewer {
            let files = forge
                .files(&repo, n)
                .map_err(|e| (Exit::ReviewIncomplete, format!("the file list could not be read: {e}")))?;
            if let Reuse::Review { reason } = reuse_decision(&receipts, &head, &diff_sha, &files, &comments) {
                let fresh = self.review(reviewer, &repo, &pr, &reason)?;
                if !receipts.iter().any(|r| r.digest == fresh.digest) {
                    receipts.push(fresh.clone());
                }
                self.fresh.push(fresh);
            }
        }
        self.judge(&repo, &head, &diff_sha, &receipts, &comments, publish)?;

        if req.action == (Action::Merge { no_merge: true }) {
            self.enter("no-merge");
            return Ok(format!("pull request {n} is reviewed clean at {head}; left open"));
        }

        self.enter("ci");
        let deadline = self.gate.clock.now_ms() + (cfg.ci_timeout_s as i64) * 1000;
        loop {
            let state = self.ci(&repo, &pr)?;
            self.evidence.ci = Some(format!("{state:?}"));
            match state {
                CiState::Green | CiState::NoCi => break,
                CiState::Failed(contexts) => {
                    return Err((Exit::CiFailed, format!("CI failed: {}", contexts.join(", "))))
                }
                CiState::Pending(contexts) => {
                    let waiting = contexts.join(", ");
                    if !merging {
                        return Err((Exit::CiTimeout, format!("CI has not finished on {head}: {waiting}")));
                    }
                    if self.gate.clock.now_ms() >= deadline {
                        return Err((
                            Exit::CiTimeout,
                            format!("CI did not finish on {head} within {} s: {waiting}", cfg.ci_timeout_s),
                        ));
                    }
                    self.gate.clock.sleep_ms(cfg.ci_poll_s.max(1) * 1000);
                }
            }
        }

        self.enter("head-stability");
        let now =
            forge.pr(&repo, n).map_err(|e| (Exit::NoPr, format!("pull request {n} could not be read again: {e}")))?;
        if now.merged {
            self.evidence.merged = true;
            return Ok(format!("pull request {n} was merged while the gate ran"));
        }
        if now.head_sha != head {
            return Err((
                Exit::HeadMoved,
                format!("the head moved from {head} to {} while the gate ran; nothing merged", now.head_sha),
            ));
        }
        if now.state != PrState::Open {
            return Err((Exit::NoPr, format!("pull request {n} was closed while the gate ran")));
        }

        self.enter("final-review-evidence");
        let (receipts, comments) = self.read_evidence(&repo, n)?;
        self.judge(&repo, &head, &diff_sha, &receipts, &comments, publish)?;
        if !merging {
            return Ok(format!("pull request {n} may merge at {head}"));
        }

        self.enter("merge-payload");
        let mut merge = Merge::pinned(&head).map_err(|e| (Exit::MergeFailed, e.message))?;
        merge.method = cfg.merge_method;
        merge.title = format!("{} (#{n})", now.title);
        merge.message = merge_message(&now.body, &head, &req.actor, &req.session);
        if !self.acts() {
            return Ok(format!("shadow: pull request {n} would merge at {head}"));
        }

        self.enter("merge-api");
        let merged = forge.merge(&repo, n, &merge).map_err(|e| match e.kind {
            ErrorKind::HeadMismatch => (Exit::HeadMoved, format!("the head moved before the merge: {}", e.message)),
            _ => (Exit::MergeFailed, format!("the merge failed: {e}")),
        })?;

        self.enter("merge-verification");
        let after =
            forge.pr(&repo, n).map_err(|e| (Exit::MergeFailed, format!("the merge could not be confirmed: {e}")))?;
        if !after.merged {
            return Err((
                Exit::MergeFailed,
                format!("the forge accepted the merge of {n} but it is not merged at source"),
            ));
        }
        self.evidence.merged = true;
        self.evidence.merge_sha = merged.sha;
        Ok(format!("pull request {n} merged at {head}"))
    }

    /// Read comments and receipts; keep the authentic receipts for this pull request.
    fn read_evidence(&mut self, repo: &Repo, n: u64) -> Result<(Vec<Verified>, Vec<Comment>), Stop> {
        let comments = self
            .gate
            .forge
            .comments(repo, n)
            .map_err(|e| (Exit::ReviewIncomplete, format!("the comments could not be read: {e}")))?;
        let offered = self
            .gate
            .receipts
            .receipts(repo, n)
            .map_err(|e| (Exit::ReviewIncomplete, format!("the receipts could not be read: {e}")))?;
        let mut kept = Vec::new();
        self.evidence.rejected_receipts.clear();
        for value in &offered {
            match self.admit(value, repo, n) {
                Ok(v) => kept.push(v),
                Err(why) => self.evidence.rejected_receipts.push(why),
            }
        }
        for fresh in &self.fresh {
            if !kept.iter().any(|r| r.digest == fresh.digest) {
                kept.push(fresh.clone());
            }
        }
        Ok((kept, comments))
    }

    fn admit(&self, value: &Value, repo: &Repo, n: u64) -> Result<Verified, String> {
        let v = authenticate(value, self.gate.keys).map_err(|e| e.to_string())?;
        let s = &v.body.subject;
        if s.repo != repo.to_string() || s.pr != Some(n) {
            let pr = s.pr.map_or("no pull request".to_string(), |p| format!("#{p}"));
            return Err(format!("the receipt is about {} {pr}, not {repo} #{n}", s.repo));
        }
        // A pass must come from a review of the required depth. A blocking verdict of any tier
        // still blocks: refusing it would let a shallow review's finding be ignored.
        if v.body.verdict == Verdict::Clean {
            if let Some(why) = self.gate.cfg.tier_refusal(&v.body.tier) {
                return Err(why);
            }
        }
        Ok(v)
    }

    /// Run the reviewer until it reaches a verdict or cannot. A verdict without a valid receipt
    /// for this pull request is a claim, not evidence.
    fn review(&mut self, reviewer: &dyn Reviewer, repo: &Repo, pr: &Pr, why: &str) -> Result<Verified, Stop> {
        let max = self.gate.cfg.review_attempts.max(1);
        for attempt in 1..=max {
            let run = reviewer.review(repo, pr, attempt);
            match review_action(run.rc, attempt, max) {
                ReviewAction::Retry => continue,
                ReviewAction::Deferred => {
                    return Err((
                        Exit::ReviewDeferred,
                        "no review slot became free in time; nothing was reviewed".into(),
                    ))
                }
                ReviewAction::Cannot => {
                    let note = if run.note.is_empty() { String::new() } else { format!(": {}", run.note) };
                    return Err((Exit::ReviewIncomplete, format!("the review could not complete (reviewer exit {}, attempt {attempt}{note}); re-review was needed because {why}", run.rc)));
                }
                ReviewAction::Proceed | ReviewAction::Block => {
                    let receipt = run.receipt.ok_or_else(|| {
                        (Exit::ReviewIncomplete, format!("the reviewer exited {} with no receipt", run.rc))
                    })?;
                    return self.admit(&receipt, repo, pr.number).map_err(|e| {
                        (Exit::ReviewIncomplete, format!("the reviewer's receipt was not accepted: {e}"))
                    });
                }
            }
        }
        Err((Exit::ReviewIncomplete, "the review could not complete".into()))
    }

    /// Apply the review rule to the head and, when asked, publish the verdict as a commit status.
    fn judge(
        &mut self,
        repo: &Repo,
        head: &str,
        diff_sha: &str,
        receipts: &[Verified],
        comments: &[Comment],
        publish: bool,
    ) -> Result<(), Stop> {
        let state = review_state(receipts, head, diff_sha, comments);
        let (digest, stop) = match &state {
            ReviewState::Missing { reason } => {
                let rejected = match self.evidence.rejected_receipts.len() {
                    0 => String::new(),
                    k => format!(
                        " ({k} offered receipt(s) were not accepted: {})",
                        self.evidence.rejected_receipts.join("; ")
                    ),
                };
                return Err((
                    Exit::ReviewIncomplete,
                    format!("{reason}{rejected}. Run the review for this head; the gate does not merge without one"),
                ));
            }
            ReviewState::Clean { receipt } => (receipt, None),
            ReviewState::Blocking { receipt, findings, .. } => (
                receipt,
                Some((Exit::Blocking, format!("{findings} blocking finding(s) stand for {head} (receipt {receipt})"))),
            ),
        };
        self.evidence.receipt = Some(digest.clone());
        self.evidence.verdict = Some(if stop.is_some() { "blocking" } else { "clean" }.to_string());
        if publish && self.acts() {
            let receipt = receipts
                .iter()
                .find(|r| &r.digest == digest)
                .ok_or_else(|| (Exit::ReviewIncomplete, "the deciding receipt is gone".to_string()))?;
            // Not publishable means not mergeable, whatever the verdict: the status is the public record.
            let status =
                status::publish(self.gate.forge, repo, head, receipt, &self.gate.cfg.status_context).map_err(|e| {
                    (Exit::CannotPublish, format!("the review status could not be published on {head}: {e}"))
                })?;
            self.evidence.status_published = Some(format!("{}: {}", status.state.as_str(), status.description));
        }
        stop.map_or(Ok(()), Err)
    }

    fn ci(&mut self, repo: &Repo, pr: &Pr) -> Result<CiState, Stop> {
        let forge = self.gate.forge;
        let unreadable = |what: &str, e: rita_forge::ForgeError| (Exit::NoPr, format!("{what} could not be read: {e}"));
        let required = forge.required_contexts(repo, &pr.base_ref).map_err(|e| unreadable("branch protection", e))?;
        let checks = forge.statuses(repo, &pr.head_sha).map_err(|e| unreadable("commit statuses", e))?;
        let own = self.gate.cfg.status_context.as_str();
        // The no-CI census is only needed when nobody else has posted and nothing is required.
        let has_ci_config = if required.is_none() && checks.iter().all(|c| c.context == own) {
            forge.has_ci_config(repo, &pr.head_sha).map_err(|e| unreadable("CI configuration", e))?
        } else {
            true
        };
        Ok(ci_state(&CiInput { checks: &checks, required: required.as_deref(), has_ci_config, own_context: own }))
    }
}

/// The squash message: the pull request body, then the trailers that say what was reviewed and
/// who merged.
pub fn merge_message(body: &str, reviewed_sha: &str, actor: &str, session: &str) -> String {
    let clean = |s: &str| s.chars().filter(|c| !c.is_control()).collect::<String>();
    let mut out = body.trim_end().to_string();
    if !out.is_empty() {
        out.push_str("\n\n");
    }
    out.push_str(&format!("Reviewed-SHA: {reviewed_sha}\n"));
    let actor = if actor.trim().is_empty() { "unknown".to_string() } else { clean(actor) };
    out.push_str(&format!("Merged-By: {actor}"));
    if !session.trim().is_empty() {
        out.push_str(&format!(" session={}", clean(session)));
    }
    out.push('\n');
    out
}
