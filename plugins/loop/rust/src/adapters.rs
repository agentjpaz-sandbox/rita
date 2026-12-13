//! The seams between the machine and the world: the worker (a model), the reviewer (the `review`
//! plugin), the forge (a draft pull request), git, and the clock. Each is a trait with a real
//! implementation that shells out and, in the tests, a fake.

use crate::machine::{ReviewState, Scope, SpecCheck, Stage};
use crate::runner::{run_bounded, Bounded};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::path::{Path, PathBuf};

pub trait Clock {
    /// Unix seconds.
    fn now(&self) -> u64;
}

pub struct SystemClock;

impl Clock for SystemClock {
    fn now(&self) -> u64 {
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0)
    }
}

/// `YYYY-MM-DDTHH:MM:SSZ` for a Unix time.
pub fn iso8601(secs: u64) -> String {
    let days = (secs / 86_400) as i64;
    let rem = secs % 86_400;
    // Civil date from days since 1970-01-01 (proleptic Gregorian).
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = yoe + era * 400 + i64::from(m <= 2);
    format!("{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}Z", rem / 3600, (rem % 3600) / 60, rem % 60)
}

/// Everything a worker is told. It gets one stage's brief and nothing about what comes next.
#[derive(Serialize, Deserialize, Clone, PartialEq, Debug)]
pub struct StageBrief {
    pub run: String,
    pub subject: String,
    pub stage: Stage,
    pub attempt: u32,
    pub alias: String,
    pub model: String,
    pub prompt: String,
    pub task: String,
    pub workspace: PathBuf,
    pub artifacts: PathBuf,
    /// The tail of the failing check or the blocking review, after a back-edge.
    pub feedback: String,
}

/// What a worker says about its own work. Recorded, compared with the evidence, trusted for nothing.
#[derive(Serialize, Deserialize, Clone, PartialEq, Debug, Default)]
#[serde(default)]
pub struct WorkerReport {
    pub claimed_done: bool,
    pub claimed_check_passes: bool,
    pub summary: String,
    pub input_tokens: u64,
    pub output_tokens: u64,
}

pub trait Worker {
    fn run(&mut self, brief: &StageBrief) -> Result<WorkerReport, String>;
}

#[derive(Serialize, Deserialize, Clone, PartialEq, Debug)]
pub struct ReviewRequest {
    pub run: String,
    pub workspace: PathBuf,
    pub tree_sha: String,
    pub base_sha: String,
    /// 1 for the first review, 2 for the second opinion after a back-edge.
    pub round: u32,
    pub alias: String,
    pub model: String,
    /// The run's artifacts directory: scratch space outside the workspace (the diff file).
    #[serde(default)]
    pub artifacts: PathBuf,
}

/// What the loop needs to know about a review verdict. With a trust store configured
/// (`review_trusted_keys`), a verdict counts only when `receipt` holds a `receipt/v1` whose
/// signature, tree and diff verify (`review.rs`); without one, only the plugin path checks.
#[derive(Serialize, Deserialize, Clone, PartialEq, Debug)]
pub struct ReviewReceipt {
    pub digest: String,
    /// The tree the review looked at.
    pub subject_tree: String,
    /// `clean` or `blocking`.
    pub verdict: String,
    #[serde(default)]
    pub same_family_as_writer: bool,
    /// The blocking findings, for the next IMPLEMENT brief.
    #[serde(default)]
    pub summary: String,
    /// The signed `receipt/v1` itself, when the reviewer returns one.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub receipt: Option<Value>,
}

pub trait Reviewer {
    /// `Ok(None)`: the review produced no receipt (incomplete).
    fn review(&mut self, req: &ReviewRequest) -> Result<Option<ReviewReceipt>, String>;
}

/// Turn a reviewer's answer into evidence. A receipt for any other tree is not a review of this one.
pub fn review_state(answer: &Result<Option<ReviewReceipt>, String>, tree_sha: &str) -> ReviewState {
    match answer {
        Err(_) => ReviewState::Errored,
        Ok(None) => ReviewState::Incomplete,
        Ok(Some(r)) if r.subject_tree != tree_sha || r.digest.is_empty() => ReviewState::Incomplete,
        Ok(Some(r)) => match r.verdict.as_str() {
            "clean" => ReviewState::Clean,
            "blocking" => ReviewState::Blocking,
            _ => ReviewState::Errored,
        },
    }
}

#[derive(Serialize, Deserialize, Clone, PartialEq, Debug)]
pub struct ShipRequest {
    pub run: String,
    pub repo: PathBuf,
    pub branch: String,
    pub head_sha: String,
    pub base: String,
    pub title: String,
    /// Always true. The loop stops at a draft; it has no way to ask for anything else.
    pub draft: bool,
}

pub trait Shipper {
    /// Open a draft pull request for the head and return its number.
    fn open_draft(&mut self, req: &ShipRequest) -> Result<u64, String>;
}

/// The git operations the loop needs on its own workspace.
pub trait Probe {
    /// Create the run's workspace as a new worktree of `repo` at `base`; return the base commit.
    /// An empty `branch` means a detached worktree.
    fn prepare(&mut self, repo: &Path, workspace: &Path, branch: &str, base: &str) -> Result<String, String>;
    /// Stage everything and return the tree id: the fingerprint of the workspace's content.
    fn tree_sha(&mut self, workspace: &Path) -> Result<String, String>;
    fn head_sha(&mut self, workspace: &Path) -> Result<String, String>;
    /// Commit the staged tree and return the new head.
    fn commit(&mut self, workspace: &Path, message: &str) -> Result<String, String>;
}

#[derive(Default)]
pub struct GitProbe;

fn git(cwd: &Path, args: &[&str]) -> Result<String, String> {
    let mut argv = vec![
        "git".to_string(),
        "-c".into(),
        "user.name=rita-loop".into(),
        "-c".into(),
        "user.email=loop@localhost".into(),
    ];
    argv.extend(args.iter().map(|s| s.to_string()));
    match run_bounded(cwd, &argv, &[], 120) {
        Bounded::Exited(0, out) => Ok(String::from_utf8_lossy(&out).trim().to_string()),
        Bounded::Exited(code, out) => {
            Err(format!("git {} exited {code}: {}", args.join(" "), String::from_utf8_lossy(&out).trim()))
        }
        Bounded::TimedOut(_) => Err(format!("git {} timed out", args.join(" "))),
        Bounded::NotStarted(e) => Err(format!("git could not start: {e}")),
    }
}

impl Probe for GitProbe {
    fn prepare(&mut self, repo: &Path, workspace: &Path, branch: &str, base: &str) -> Result<String, String> {
        if base.starts_with('-') || branch.starts_with('-') {
            return Err("base and branch may not start with '-'".into());
        }
        let base_sha = git(repo, &["rev-parse", "--verify", &format!("{base}^{{commit}}")])?;
        let ws = workspace.to_string_lossy().to_string();
        if let Some(parent) = workspace.parent() {
            std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
        }
        if branch.is_empty() {
            git(repo, &["worktree", "add", "--detach", &ws, &base_sha])?;
        } else {
            git(repo, &["worktree", "add", "-b", branch, &ws, &base_sha])?;
        }
        Ok(base_sha)
    }

    fn tree_sha(&mut self, workspace: &Path) -> Result<String, String> {
        git(workspace, &["add", "-A"])?;
        git(workspace, &["write-tree"])
    }

    fn head_sha(&mut self, workspace: &Path) -> Result<String, String> {
        git(workspace, &["rev-parse", "HEAD"])
    }

    fn commit(&mut self, workspace: &Path, message: &str) -> Result<String, String> {
        git(workspace, &["commit", "--no-verify", "-m", message])?;
        self.head_sha(workspace)
    }
}

/// The headers a spec must carry.
pub const SPEC_HEADERS: [&str; 6] =
    ["Problem", "Success criteria", "Out of scope", "Assumptions", "Components affected", "Tasks"];

/// `Some(None)`: absent or empty. `None`: it exists and cannot be read.
fn read_artifact(path: &Path) -> Option<Option<String>> {
    match std::fs::read_to_string(path) {
        Ok(text) if text.trim().is_empty() => Some(None),
        Ok(text) => Some(Some(text)),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Some(None),
        Err(_) => None,
    }
}

/// Whether a non-empty artifact exists. `None` when it cannot be read at all.
pub fn artifact_present(artifacts: &Path, name: &str) -> Option<bool> {
    read_artifact(&artifacts.join(name)).map(|t| t.is_some())
}

pub fn scope_evidence(artifacts: &Path, trivial: bool) -> Scope {
    match artifact_present(artifacts, "scope.md") {
        Some(true) => Scope::Present { trivial },
        Some(false) => Scope::Missing,
        None => Scope::Errored,
    }
}

pub fn spec_evidence(artifacts: &Path) -> SpecCheck {
    let text = match read_artifact(&artifacts.join("spec.md")) {
        Some(Some(t)) => t,
        Some(None) => return SpecCheck::Missing,
        None => return SpecCheck::Errored,
    };
    let headings: Vec<String> =
        text.lines().filter(|l| l.starts_with('#')).map(|l| l.trim_start_matches('#').trim().to_lowercase()).collect();
    let missing: Vec<String> = SPEC_HEADERS
        .iter()
        .filter(|h| !headings.iter().any(|line| line.starts_with(&h.to_lowercase())))
        .map(|h| h.to_string())
        .collect();
    if missing.is_empty() {
        SpecCheck::Complete
    } else {
        SpecCheck::MissingHeaders { headers: missing }
    }
}

/// Run an adapter command: the request as one JSON line on stdin, the answer as the last
/// non-empty line of its output. This is how the plugin reaches a model, the review plugin and
/// the forge until the core offers those as `api` verbs.
pub fn json_command(argv: &[String], cwd: &Path, input: &Value, timeout_secs: u64) -> Result<Value, String> {
    if argv.is_empty() {
        return Err("no adapter command configured".into());
    }
    let mut line = input.to_string();
    line.push('\n');
    match run_bounded(cwd, argv, line.as_bytes(), timeout_secs) {
        Bounded::Exited(0, out) => {
            let text = String::from_utf8_lossy(&out);
            let last = text.lines().rev().find(|l| !l.trim().is_empty()).unwrap_or("");
            serde_json::from_str(last).map_err(|e| format!("adapter answer is not JSON: {e}"))
        }
        Bounded::Exited(code, out) => Err(format!("adapter exited {code}: {}", String::from_utf8_lossy(&out).trim())),
        Bounded::TimedOut(_) => Err("adapter timed out".into()),
        Bounded::NotStarted(e) => Err(format!("adapter could not start: {e}")),
    }
}

/// Worker, reviewer and shipper behind one configured command each.
pub struct CommandAdapters {
    pub worker: Vec<String>,
    pub reviewer: Vec<String>,
    pub shipper: Vec<String>,
    pub timeout_secs: u64,
}

impl Worker for CommandAdapters {
    fn run(&mut self, brief: &StageBrief) -> Result<WorkerReport, String> {
        let v = json_command(
            &self.worker,
            &brief.workspace,
            &serde_json::to_value(brief).map_err(|e| e.to_string())?,
            self.timeout_secs,
        )?;
        serde_json::from_value(v).map_err(|e| e.to_string())
    }
}

impl Reviewer for CommandAdapters {
    fn review(&mut self, req: &ReviewRequest) -> Result<Option<ReviewReceipt>, String> {
        if self.reviewer.is_empty() {
            // Not wired: the review did not happen. That is "incomplete", never "clean".
            return Ok(None);
        }
        let v = json_command(
            &self.reviewer,
            &req.workspace,
            &serde_json::to_value(req).map_err(|e| e.to_string())?,
            self.timeout_secs,
        )?;
        if v.is_null() || v.get("digest").is_none() {
            return Ok(None);
        }
        serde_json::from_value(v).map(Some).map_err(|e| e.to_string())
    }
}

impl Shipper for CommandAdapters {
    fn open_draft(&mut self, req: &ShipRequest) -> Result<u64, String> {
        let v = json_command(
            &self.shipper,
            &req.repo,
            &serde_json::to_value(req).map_err(|e| e.to_string())?,
            self.timeout_secs,
        )?;
        v.get("pr")
            .and_then(Value::as_u64)
            .ok_or_else(|| "the forge adapter returned no pull request number".to_string())
    }
}
