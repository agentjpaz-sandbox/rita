//! An in-memory forge. Deterministic: ids count up from 1 and the clock advances one second per
//! write. Every call is logged. Faults can be scripted to fire on the n-th call of an operation.
//! The whole state serialises to JSON, so the `fake-forge` binary can keep it in a file.

use crate::types::*;
use crate::Forge;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::Mutex;

const EPOCH_MS: i64 = 1_800_000_000_000;

/// One recorded call.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Call {
    pub op: String,
    pub repo: String,
    pub args: Value,
    pub ok: bool,
}

/// A scripted event tied to an operation. It fires on calls of `op` after the first `after`
/// calls, at most `times` times (0 means every time).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Fault {
    pub op: String,
    #[serde(default)]
    pub after: u32,
    #[serde(default = "one")]
    pub times: u32,
    pub effect: Effect,
    #[serde(default)]
    fired: u32,
}

fn one() -> u32 {
    1
}

impl Fault {
    /// Fire once, on the next call of `op`.
    pub fn on(op: &str, effect: Effect) -> Fault {
        Fault { op: op.to_string(), after: 0, times: 1, effect, fired: 0 }
    }

    /// Let the first `n` calls of `op` through before firing.
    pub fn after(mut self, n: u32) -> Fault {
        self.after = n;
        self
    }

    /// Fire on every matching call.
    pub fn always(mut self) -> Fault {
        self.times = 0;
        self
    }
}

/// What a fault does. `Fail` makes the call answer with an error; the others change the forge
/// just before the call is answered, as a second writer would.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "do", rename_all = "snake_case")]
pub enum Effect {
    /// The call fails. `Denied` models a 403, `Http` a 500, `Partial` a listing that broke on a
    /// later page, `NotLanded` a merge the forge accepted without merging.
    Fail { kind: ErrorKind, message: String },
    /// Someone pushes: the branch (and every open pull request on it) now points at `sha`.
    MoveHead { repo: String, branch: String, sha: String },
    /// Someone else comments on the pull request.
    Comment { repo: String, pr: u64, author: String, body: String },
    /// Someone else publishes a status.
    Status { repo: String, sha: String, status: NewStatus },
    /// Someone else merges the pull request first.
    MarkMerged { repo: String, pr: u64 },
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
struct FakeBranch {
    sha: String,
    protected: bool,
    /// The diff and file list a pull request from this branch shows.
    diff: String,
    files: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
struct FakePr {
    pr: Pr,
    comments: Vec<Comment>,
    reviews: Vec<Review>,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
struct FakeRepo {
    branches: BTreeMap<String, FakeBranch>,
    prs: BTreeMap<u64, FakePr>,
    statuses: BTreeMap<String, Vec<Check>>,
    required: BTreeMap<String, Vec<String>>,
    ci_config: bool,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
struct State {
    repos: BTreeMap<String, FakeRepo>,
    next_id: u64,
    ticks: i64,
    log: Vec<Call>,
    faults: Vec<Fault>,
    counts: BTreeMap<String, u32>,
}

fn not_found<T>(what: impl Into<String>) -> Result<T> {
    Err(ForgeError::new(ErrorKind::NotFound, what))
}

impl State {
    fn id(&mut self) -> u64 {
        self.next_id += 1;
        self.next_id
    }

    fn tick(&mut self) -> i64 {
        self.ticks += 1;
        EPOCH_MS + self.ticks * 1000
    }

    fn repo(&mut self, repo: &str) -> Result<&mut FakeRepo> {
        match self.repos.get_mut(repo) {
            Some(r) => Ok(r),
            None => not_found(format!("no repository {repo}")),
        }
    }

    fn fpr(&mut self, repo: &str, n: u64) -> Result<&mut FakePr> {
        match self.repo(repo)?.prs.get_mut(&n) {
            Some(p) => Ok(p),
            None => not_found(format!("no pull request {n} in {repo}")),
        }
    }

    /// The pull request as a reader sees it now: an open one follows its head branch.
    fn view(&mut self, repo: &str, n: u64) -> Result<Pr> {
        let r = self.repo(repo)?;
        let Some(p) = r.prs.get(&n) else { return not_found(format!("no pull request {n} in {repo}")) };
        let mut pr = p.pr.clone();
        if pr.state == PrState::Open {
            if let Some(b) = r.branches.get(&pr.head_ref) {
                pr.head_sha = b.sha.clone();
                pr.changed_files = Some(b.files.len() as u64);
            }
            pr.base_sha = r.branches.get(&pr.base_ref).map(|b| b.sha.clone());
        }
        Ok(pr)
    }

    fn move_head(&mut self, repo: &str, branch: &str, sha: &str) -> Result<()> {
        check_sha(sha)?;
        match self.repo(repo)?.branches.get_mut(branch) {
            Some(b) => {
                b.sha = sha.to_string();
                Ok(())
            }
            None => not_found(format!("no branch {branch} in {repo}")),
        }
    }

    fn add_comment(&mut self, repo: &str, n: u64, author: &str, body: &str) -> Result<Comment> {
        self.fpr(repo, n)?;
        let c = Comment { id: self.id(), body: body.to_string(), author: author.to_string(), created_ms: self.tick() };
        self.fpr(repo, n)?.comments.push(c.clone());
        Ok(c)
    }

    fn add_status(&mut self, repo: &str, sha: &str, s: &NewStatus) -> Result<()> {
        check_sha(sha)?;
        if s.context.trim().is_empty() {
            return invalid("a status needs a context");
        }
        let at = self.tick();
        let check = Check {
            context: s.context.clone(),
            state: s.state.check(),
            description: s.description.clone(),
            target_url: s.target_url.clone(),
            at_ms: Some(at),
            source: CheckSource::Status,
        };
        self.repo(repo)?.statuses.entry(sha.to_string()).or_default().push(check);
        Ok(())
    }

    fn mark_merged(&mut self, repo: &str, n: u64) -> Result<String> {
        let pr = self.view(repo, n)?;
        let sha = format!("{:040x}", 0xfa4e_0000_0000u64 + self.id());
        let p = self.fpr(repo, n)?;
        p.pr = Pr { state: PrState::Closed, merged: true, ..pr.clone() };
        if let Some(b) = self.repo(repo)?.branches.get_mut(&pr.base_ref) {
            b.sha = sha.clone();
        }
        Ok(sha)
    }

    /// Apply the faults due on this call. `Err` when one of them makes the call fail.
    fn faults(&mut self, op: &str) -> Result<()> {
        let count = self.counts.entry(op.to_string()).or_insert(0);
        *count += 1;
        let count = *count;
        let mut due = Vec::new();
        for f in self.faults.iter_mut().filter(|f| f.op == op) {
            if count > f.after && (f.times == 0 || f.fired < f.times) {
                f.fired += 1;
                due.push(f.effect.clone());
            }
        }
        let mut failure = None;
        for effect in due {
            match effect {
                Effect::Fail { kind, message } => failure = failure.or(Some(ForgeError::new(kind, message))),
                Effect::MoveHead { repo, branch, sha } => self.move_head(&repo, &branch, &sha)?,
                Effect::Comment { repo, pr, author, body } => {
                    self.add_comment(&repo, pr, &author, &body).map(|_| ())?
                }
                Effect::Status { repo, sha, status } => self.add_status(&repo, &sha, &status)?,
                Effect::MarkMerged { repo, pr } => self.mark_merged(&repo, pr).map(|_| ())?,
            }
        }
        failure.map_or(Ok(()), Err)
    }
}

/// What a seeded pull request looks like.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SeedPr {
    pub head: String,
    pub head_sha: String,
    #[serde(default = "main")]
    pub base: String,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub body: String,
    #[serde(default)]
    pub draft: bool,
    #[serde(default)]
    pub diff: String,
    #[serde(default)]
    pub files: Vec<String>,
}

fn main() -> String {
    "main".to_string()
}

impl SeedPr {
    pub fn new(head: &str, head_sha: &str) -> SeedPr {
        SeedPr {
            head: head.into(),
            head_sha: head_sha.into(),
            base: main(),
            title: format!("Change on {head}"),
            body: String::new(),
            draft: false,
            diff: format!("diff --git a/src/a.txt b/src/a.txt\n--- a/src/a.txt\n+++ b/src/a.txt\n@@ -1 +1 @@\n-old\n+new {head_sha}\n"),
            files: vec!["src/a.txt".into()],
        }
    }

    pub fn draft(mut self) -> SeedPr {
        self.draft = true;
        self
    }

    pub fn with_diff(mut self, diff: &str, files: &[&str]) -> SeedPr {
        self.diff = diff.to_string();
        self.files = files.iter().map(|f| f.to_string()).collect();
        self
    }
}

#[derive(Default)]
pub struct FakeForge {
    state: Mutex<State>,
    /// When set, the state is written here after every call.
    file: Option<PathBuf>,
}

impl FakeForge {
    pub fn new() -> FakeForge {
        FakeForge::default()
    }

    /// A fake whose state lives in `path`: read now if the file exists, written after every call.
    pub fn at(path: &Path) -> Result<FakeForge> {
        let state = match std::fs::read(path) {
            Ok(bytes) => serde_json::from_slice(&bytes)
                .map_err(|e| ForgeError::new(ErrorKind::Decode, format!("{}: {e}", path.display())))?,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => State::default(),
            Err(e) => return Err(ForgeError::new(ErrorKind::Transport, format!("{}: {e}", path.display()))),
        };
        Ok(FakeForge { state: Mutex::new(state), file: Some(path.to_path_buf()) })
    }

    /// A fake that starts from the state in `path` and never writes it back. For fixtures.
    pub fn from_seed(path: &Path) -> Result<FakeForge> {
        let bytes = std::fs::read(path)
            .map_err(|e| ForgeError::new(ErrorKind::Transport, format!("{}: {e}", path.display())))?;
        let state = serde_json::from_slice(&bytes)
            .map_err(|e| ForgeError::new(ErrorKind::Decode, format!("{}: {e}", path.display())))?;
        Ok(FakeForge { state: Mutex::new(state), file: None })
    }

    fn with<T>(&self, f: impl FnOnce(&mut State) -> Result<T>) -> Result<T> {
        let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        // File-backed: the file is the forge. Another process may have written it since the last
        // call, so it is read again first. (No lock is taken: tests call it one at a time.)
        if let Some(bytes) = self.file.as_ref().and_then(|p| std::fs::read(p).ok()) {
            *state = serde_json::from_slice(&bytes)
                .map_err(|e| ForgeError::new(ErrorKind::Decode, format!("the fake forge's state file: {e}")))?;
        }
        let out = f(&mut state);
        if let Some(path) = &self.file {
            let tmp = path.with_extension("tmp");
            let text = serde_json::to_vec(&*state).map_err(|e| ForgeError::new(ErrorKind::Decode, e.to_string()))?;
            std::fs::write(&tmp, text)
                .and_then(|_| std::fs::rename(&tmp, path))
                .map_err(|e| ForgeError::new(ErrorKind::Transport, format!("{}: {e}", path.display())))?;
        }
        out
    }

    /// Run one logged, fault-aware operation.
    fn op<T>(&self, op: &str, repo: &Repo, args: Value, f: impl FnOnce(&mut State, &str) -> Result<T>) -> Result<T> {
        let key = repo.to_string();
        self.with(|s| {
            let out = s.faults(op).and_then(|_| f(s, &key));
            s.log.push(Call { op: op.to_string(), repo: key.clone(), args, ok: out.is_ok() });
            out
        })
    }

    // Seeding and scripting. None of these are logged.

    /// Add a repository with a `main` branch.
    pub fn add_repo(&self, repo: &str) -> &FakeForge {
        let _ = self.with(|s| {
            let r = s.repos.entry(repo.to_string()).or_default();
            r.branches.entry(main()).or_insert(FakeBranch { sha: "0".repeat(40), ..FakeBranch::default() });
            Ok(())
        });
        self
    }

    /// Create or move a branch, with the diff and file list a pull request from it would show.
    pub fn push(&self, repo: &str, branch: &str, sha: &str, diff: &str, files: &[&str]) -> Result<()> {
        check_sha(sha)?;
        self.with(|s| {
            let b = s.repo(repo)?.branches.entry(branch.to_string()).or_default();
            b.sha = sha.to_string();
            b.diff = diff.to_string();
            b.files = files.iter().map(|f| f.to_string()).collect();
            Ok(())
        })
    }

    /// Add a pull request (and its head branch). Returns its number.
    pub fn seed_pr(&self, repo: &str, seed: SeedPr) -> Result<u64> {
        let files: Vec<&str> = seed.files.iter().map(String::as_str).collect();
        self.add_repo(repo).push(repo, &seed.head, &seed.head_sha, &seed.diff, &files)?;
        self.with(|s| {
            let r = s.repo(repo)?;
            let n = r.prs.keys().next_back().map_or(1, |n| n + 1);
            let pr = Pr {
                number: n,
                title: seed.title.clone(),
                body: seed.body.clone(),
                state: PrState::Open,
                draft: seed.draft,
                merged: false,
                head_ref: seed.head.clone(),
                head_sha: seed.head_sha.clone(),
                base_ref: seed.base.clone(),
                base_sha: None,
                changed_files: Some(seed.files.len() as u64),
            };
            r.prs.insert(n, FakePr { pr, comments: Vec::new(), reviews: Vec::new() });
            Ok(n)
        })
    }

    /// Branch protection: the contexts `branch` requires.
    pub fn require(&self, repo: &str, branch: &str, contexts: &[&str]) -> Result<()> {
        self.with(|s| {
            s.repo(repo)?.required.insert(branch.to_string(), contexts.iter().map(|c| c.to_string()).collect());
            Ok(())
        })
    }

    /// Say whether the repository has CI workflow files.
    pub fn set_ci_config(&self, repo: &str, present: bool) -> Result<()> {
        self.with(|s| {
            s.repo(repo)?.ci_config = present;
            Ok(())
        })
    }

    /// Record a status as some other writer (a CI system) would. Not logged.
    pub fn seed_status(&self, repo: &str, sha: &str, context: &str, state: StatusState) -> Result<()> {
        let status =
            NewStatus { context: context.into(), state, description: String::new(), target_url: String::new() };
        self.with(|s| s.add_status(repo, sha, &status))
    }

    /// Record a comment as some other writer would. Not logged.
    pub fn seed_comment(&self, repo: &str, n: u64, author: &str, body: &str) -> Result<Comment> {
        self.with(|s| s.add_comment(repo, n, author, body))
    }

    pub fn script(&self, fault: Fault) -> &FakeForge {
        let _ = self.with(|s| {
            s.faults.push(fault);
            Ok(())
        });
        self
    }

    /// Every call so far, oldest first.
    pub fn log(&self) -> Vec<Call> {
        self.with(|s| Ok(s.log.clone())).unwrap_or_default()
    }

    /// The logged calls of one operation.
    pub fn calls(&self, op: &str) -> Vec<Call> {
        self.log().into_iter().filter(|c| c.op == op).collect()
    }

    /// Handle a seeding or scripting request from the `fake-forge` binary. `None` when `op` is not one.
    pub fn control(&self, op: &str, args: &Value) -> Option<Result<Value>> {
        fn get<T: serde::de::DeserializeOwned>(v: &Value) -> Result<T> {
            serde_json::from_value(v.clone()).map_err(|e| ForgeError::new(ErrorKind::Invalid, e.to_string()))
        }
        let text = |k: &str| args[k].as_str().unwrap_or_default().to_string();
        let repo = text("repo");
        Some(match op {
            "add_repo" => Repo::parse(&repo).map(|_| {
                self.add_repo(&repo);
                Value::Null
            }),
            "seed_pr" => get::<SeedPr>(&args["pr"]).and_then(|p| self.seed_pr(&repo, p)).map(|n| json!({"number": n})),
            "push" => {
                let files: Vec<String> = get(&args["files"]).unwrap_or_default();
                let files: Vec<&str> = files.iter().map(String::as_str).collect();
                self.push(&repo, &text("branch"), &text("sha"), &text("diff"), &files).map(|_| Value::Null)
            }
            "require" => get::<Vec<String>>(&args["contexts"]).and_then(|c| {
                let c: Vec<&str> = c.iter().map(String::as_str).collect();
                self.require(&repo, &text("branch"), &c).map(|_| Value::Null)
            }),
            "set_ci_config" => {
                self.set_ci_config(&repo, args["present"].as_bool().unwrap_or(false)).map(|_| Value::Null)
            }
            "seed_status" => get::<StatusState>(&args["state"])
                .and_then(|st| self.seed_status(&repo, &text("sha"), &text("context"), st))
                .map(|_| Value::Null),
            "seed_comment" => self
                .seed_comment(&repo, args["n"].as_u64().unwrap_or(0), &text("author"), &text("body"))
                .and_then(|c| serde_json::to_value(c).map_err(|e| ForgeError::new(ErrorKind::Decode, e.to_string()))),
            "script" => get::<Fault>(&args["fault"]).map(|f| {
                self.script(f);
                Value::Null
            }),
            "log" => Ok(json!(self.log())),
            _ => return None,
        })
    }
}

impl Forge for FakeForge {
    fn id(&self) -> &str {
        "fake"
    }

    fn pr(&self, repo: &Repo, n: u64) -> Result<Pr> {
        self.op("pr", repo, json!({"n": n}), |s, r| s.view(r, n))
    }

    fn list_prs(&self, repo: &Repo, filter: PrFilter) -> Result<Vec<Pr>> {
        self.op("list_prs", repo, json!({"filter": filter}), |s, r| {
            let numbers: Vec<u64> = s.repo(r)?.prs.keys().copied().collect();
            let mut out = Vec::new();
            for n in numbers {
                let pr = s.view(r, n)?;
                let keep = match filter {
                    PrFilter::All => true,
                    PrFilter::Open => pr.state == PrState::Open,
                    PrFilter::Closed => pr.state == PrState::Closed,
                };
                if keep {
                    out.push(pr);
                }
            }
            Ok(out)
        })
    }

    fn open_pr(&self, repo: &Repo, new: &NewPr) -> Result<Pr> {
        self.op("open_pr", repo, json!(new), |s, r| {
            if new.title.trim().is_empty() {
                return invalid("a pull request needs a title");
            }
            let fr = s.repo(r)?;
            for b in [&new.head, &new.base] {
                if !fr.branches.contains_key(b) {
                    return not_found(format!("no branch {b} in {r}"));
                }
            }
            if fr.prs.values().any(|p| p.pr.state == PrState::Open && p.pr.head_ref == new.head) {
                return Err(ForgeError::new(
                    ErrorKind::Refused,
                    format!("an open pull request already has the head {}", new.head),
                ));
            }
            let n = fr.prs.keys().next_back().map_or(1, |n| n + 1);
            let pr = Pr {
                number: n,
                title: new.title.clone(),
                body: new.body.clone(),
                state: PrState::Open,
                draft: new.draft,
                merged: false,
                head_ref: new.head.clone(),
                head_sha: String::new(),
                base_ref: new.base.clone(),
                base_sha: None,
                changed_files: None,
            };
            fr.prs.insert(n, FakePr { pr, comments: Vec::new(), reviews: Vec::new() });
            s.view(r, n)
        })
    }

    fn edit_pr(&self, repo: &Repo, n: u64, patch: &PrPatch) -> Result<Pr> {
        self.op("edit_pr", repo, json!({"n": n, "patch": patch}), |s, r| {
            let current = s.view(r, n)?;
            if current.merged && patch.state == Some(PrState::Open) {
                return Err(ForgeError::new(ErrorKind::Refused, "a merged pull request cannot be reopened"));
            }
            let p = s.fpr(r, n)?;
            p.pr = current;
            if let Some(t) = &patch.title {
                p.pr.title = t.clone();
            }
            if let Some(b) = &patch.body {
                p.pr.body = b.clone();
            }
            if let Some(st) = patch.state {
                p.pr.state = st;
            }
            s.view(r, n)
        })
    }

    fn set_draft(&self, repo: &Repo, n: u64, draft: bool) -> Result<()> {
        self.op("set_draft", repo, json!({"n": n, "draft": draft}), |s, r| {
            s.fpr(r, n)?.pr.draft = draft;
            Ok(())
        })
    }

    fn diff(&self, repo: &Repo, n: u64) -> Result<Vec<u8>> {
        self.op("diff", repo, json!({"n": n}), |s, r| {
            let pr = s.view(r, n)?;
            Ok(s.repo(r)?.branches.get(&pr.head_ref).map(|b| b.diff.clone().into_bytes()).unwrap_or_default())
        })
    }

    fn files(&self, repo: &Repo, n: u64) -> Result<Vec<String>> {
        self.op("files", repo, json!({"n": n}), |s, r| {
            let pr = s.view(r, n)?;
            Ok(s.repo(r)?.branches.get(&pr.head_ref).map(|b| b.files.clone()).unwrap_or_default())
        })
    }

    fn comments(&self, repo: &Repo, n: u64) -> Result<Vec<Comment>> {
        self.op("comments", repo, json!({"n": n}), |s, r| Ok(s.fpr(r, n)?.comments.clone()))
    }

    fn comment(&self, repo: &Repo, n: u64, body: &str) -> Result<Comment> {
        self.op("comment", repo, json!({"n": n, "body": body}), |s, r| {
            if body.trim().is_empty() {
                return invalid("a comment needs a body");
            }
            s.add_comment(r, n, "rita", body)
        })
    }

    fn statuses(&self, repo: &Repo, sha: &str) -> Result<Vec<Check>> {
        self.op("statuses", repo, json!({"sha": sha}), |s, r| {
            check_sha(sha)?;
            Ok(s.repo(r)?.statuses.get(sha).cloned().unwrap_or_default())
        })
    }

    fn set_status(&self, repo: &Repo, sha: &str, status: &NewStatus) -> Result<()> {
        self.op("set_status", repo, json!({"sha": sha, "status": status}), |s, r| s.add_status(r, sha, status))
    }

    fn required_contexts(&self, repo: &Repo, branch: &str) -> Result<Option<Vec<String>>> {
        self.op("required_contexts", repo, json!({"branch": branch}), |s, r| {
            Ok(s.repo(r)?.required.get(branch).filter(|c| !c.is_empty()).cloned())
        })
    }

    fn has_ci_config(&self, repo: &Repo, reference: &str) -> Result<bool> {
        self.op("has_ci_config", repo, json!({"reference": reference}), |s, r| Ok(s.repo(r)?.ci_config))
    }

    fn branch(&self, repo: &Repo, name: &str) -> Result<Option<Branch>> {
        self.op("branch", repo, json!({"name": name}), |s, r| {
            Ok(s.repo(r)?.branches.get(name).map(|b| Branch {
                name: name.to_string(),
                sha: b.sha.clone(),
                protected: b.protected,
            }))
        })
    }

    fn branches(&self, repo: &Repo) -> Result<Vec<Branch>> {
        self.op("branches", repo, json!({}), |s, r| {
            Ok(s.repo(r)?
                .branches
                .iter()
                .map(|(name, b)| Branch { name: name.clone(), sha: b.sha.clone(), protected: b.protected })
                .collect())
        })
    }

    fn reviews(&self, repo: &Repo, n: u64) -> Result<Vec<Review>> {
        self.op("reviews", repo, json!({"n": n}), |s, r| Ok(s.fpr(r, n)?.reviews.clone()))
    }

    fn submit_review(&self, repo: &Repo, n: u64, review: &NewReview) -> Result<Review> {
        self.op("submit_review", repo, json!({"n": n, "review": review}), |s, r| {
            check_sha(&review.commit_sha)?;
            s.fpr(r, n)?;
            let out = Review {
                id: s.id(),
                author: "rita".into(),
                state: match review.event {
                    ReviewEvent::Approve => ReviewState::Approved,
                    ReviewEvent::RequestChanges => ReviewState::ChangesRequested,
                    ReviewEvent::Comment => ReviewState::Commented,
                },
                body: review.body.clone(),
                commit_sha: review.commit_sha.clone(),
                submitted_ms: Some(s.tick()),
            };
            s.fpr(r, n)?.reviews.push(out.clone());
            Ok(out)
        })
    }

    fn merge(&self, repo: &Repo, n: u64, merge: &Merge) -> Result<Merged> {
        self.op("merge", repo, json!({"n": n, "merge": merge}), |s, r| {
            let pr = s.view(r, n)?;
            if pr.merged {
                return Ok(Merged { sha: None, already_merged: true, branch_deleted: false });
            }
            if pr.state != PrState::Open {
                return Err(ForgeError::new(ErrorKind::Refused, format!("pull request {n} is closed")));
            }
            if pr.draft {
                return Err(ForgeError::new(ErrorKind::Refused, format!("pull request {n} is a draft")));
            }
            if pr.head_sha != merge.expected_head() {
                return Err(ForgeError::new(
                    ErrorKind::HeadMismatch,
                    format!("the head is {}, not the expected {}", pr.head_sha, merge.expected_head()),
                ));
            }
            let sha = s.mark_merged(r, n)?;
            if merge.delete_branch {
                s.repo(r)?.branches.remove(&pr.head_ref);
            }
            Ok(Merged { sha: Some(sha), already_merged: false, branch_deleted: merge.delete_branch })
        })
    }
}
