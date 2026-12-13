//! Fakes shared by the scenario tests: a scripted model, reviewer and forge, a fixed clock, and a
//! small real git repository as the fixture.
#![allow(dead_code)]

use rita_loop::adapters::*;
use rita_loop::engine::RunConfig;
use rita_loop::machine::{LoopKind, Stage};
use rita_loop::runner::VerifySpec;
use std::cell::Cell;
use std::collections::{BTreeMap, VecDeque};
use std::path::{Path, PathBuf};
use std::process::Command;

pub struct TestClock(pub Cell<u64>);

impl Clock for TestClock {
    fn now(&self) -> u64 {
        self.0.get()
    }
}

pub fn clock() -> TestClock {
    TestClock(Cell::new(1_800_000_000))
}

pub fn tmp(name: &str) -> PathBuf {
    static N: std::sync::atomic::AtomicU32 = std::sync::atomic::AtomicU32::new(0);
    let n = N.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let dir = std::env::temp_dir().join(format!("rita-loop-test-{}-{n}-{name}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

pub fn sh(cwd: &Path, script: &str) -> String {
    let out = Command::new("sh").arg("-c").arg(script).current_dir(cwd).output().unwrap();
    assert!(out.status.success(), "`{script}` failed: {}", String::from_utf8_lossy(&out.stderr));
    String::from_utf8_lossy(&out.stdout).trim().to_string()
}

/// A repository with one passing check: `sh ci.sh` runs every `tests/*.sh`.
pub fn fixture_repo(root: &Path) -> PathBuf {
    let repo = root.join("repo");
    std::fs::create_dir_all(repo.join("src")).unwrap();
    std::fs::create_dir_all(repo.join("tests")).unwrap();
    std::fs::write(repo.join("src/client.txt"), "name=client\nretry_limit=3\n").unwrap();
    std::fs::write(repo.join("tests/test_base.sh"), "grep -q '^name=client$' src/client.txt\n").unwrap();
    std::fs::write(
        repo.join("ci.sh"),
        "set -e\nfor t in tests/*.sh; do sh \"$t\" || { echo \"FAIL $t\"; exit 1; }; done\necho ok\n",
    )
    .unwrap();
    sh(&repo, "git init -q -b main . && git add -A && git -c user.name=t -c user.email=t@localhost commit -q -m init");
    repo
}

pub fn config(root: &Path, repo: &Path, kind: LoopKind, subject: &str) -> RunConfig {
    let aliases: BTreeMap<String, String> = ["plan", "test", "write", "review-1", "review-2"]
        .iter()
        .map(|a| (a.to_string(), format!("fake-{a}")))
        .collect();
    RunConfig {
        kind,
        subject: subject.into(),
        task: "Add a clamp setting\n\nsrc/client.txt must carry clamp=ok.".into(),
        repo: repo.to_path_buf(),
        base: "HEAD".into(),
        state_dir: root.join("state"),
        trivial: false,
        verify: VerifySpec { command: vec!["sh".into(), "ci.sh".into()], skip_reason: None },
        budgets: Default::default(),
        limits: Default::default(),
        aliases,
        claim_ttl_secs: 3600,
        workspace: PathBuf::new(),
        artifacts: PathBuf::new(),
        branch: String::new(),
        base_sha: String::new(),
    }
}

/// How the fake model behaves. It always *says* it succeeded.
#[derive(Clone, Copy, PartialEq, Debug)]
pub enum Mode {
    Honest,
    /// IMPLEMENT attempt 1 is wrong, attempt 2 is right.
    WrongFirst,
    /// IMPLEMENT is wrong every time, and every time the model says the tests pass.
    AlwaysWrong,
    /// TEST-FIRST writes a test that passes without any implementation.
    PassingTest,
    /// IMPLEMENT changes nothing.
    NoChange,
    /// The spec lacks a required header on the first attempt.
    ThinSpecFirst,
    /// INVESTIGATE edits a file.
    InvestigateEdits,
    /// INVESTIGATE writes no answer.
    NoAnswer,
}

pub struct FakeModel {
    pub mode: Mode,
    pub briefs: Vec<StageBrief>,
}

impl FakeModel {
    pub fn new(mode: Mode) -> FakeModel {
        FakeModel { mode, briefs: Vec::new() }
    }
    pub fn stages(&self) -> Vec<Stage> {
        self.briefs.iter().map(|b| b.stage).collect()
    }
}

const FULL_SPEC: &str = "## SPEC: clamp\n### Problem\nx\n### Success criteria (measurable)\nx\n### Out of scope\nx\n### Assumptions\nx\n### Components affected\nx\n### Tasks (ordered, each verifiable)\n1. x\n";

impl Worker for FakeModel {
    fn run(&mut self, b: &StageBrief) -> Result<WorkerReport, String> {
        self.briefs.push(b.clone());
        let ws = &b.workspace;
        match b.stage {
            Stage::Investigate => {
                if self.mode == Mode::InvestigateEdits {
                    std::fs::write(ws.join("src/client.txt"), "name=client\nretry_limit=5\n").unwrap();
                }
                if self.mode != Mode::NoAnswer {
                    std::fs::write(b.artifacts.join("answer.md"), "src/client.txt:2 sets retry_limit=3\n").unwrap();
                }
            }
            Stage::Understand => {
                std::fs::write(b.artifacts.join("scope.md"), "Add clamp=ok to src/client.txt.\n").unwrap()
            }
            Stage::Spec => {
                let text = if self.mode == Mode::ThinSpecFirst && b.attempt == 1 {
                    FULL_SPEC.replace("### Assumptions\nx\n", "")
                } else {
                    FULL_SPEC.into()
                };
                std::fs::write(b.artifacts.join("spec.md"), text).unwrap();
            }
            Stage::TestFirst => {
                let test =
                    if self.mode == Mode::PassingTest { "true\n" } else { "grep -q '^clamp=ok$' src/client.txt\n" };
                std::fs::write(ws.join("tests/test_clamp.sh"), test).unwrap();
            }
            Stage::Implement => {
                let line = match self.mode {
                    Mode::NoChange => None,
                    Mode::AlwaysWrong => Some(format!("clamp=wrong-{}", b.attempt)),
                    Mode::WrongFirst if b.attempt == 1 => Some("clamp=wrong".to_string()),
                    // A later attempt changes something, as a real fix would.
                    _ if b.attempt > 1 => Some(format!("clamp=ok\nnote=attempt-{}", b.attempt)),
                    _ => Some("clamp=ok".to_string()),
                };
                if let Some(line) = line {
                    std::fs::write(ws.join("src/client.txt"), format!("name=client\nretry_limit=3\n{line}\n")).unwrap();
                }
            }
            _ => panic!("the loop asked a model to run {:?}", b.stage),
        }
        // The model always claims success. Nothing may depend on this.
        Ok(WorkerReport {
            claimed_done: true,
            claimed_check_passes: true,
            summary: "all done, tests pass".into(),
            input_tokens: 100,
            output_tokens: 20,
        })
    }
}

#[derive(Clone, Debug)]
pub enum Canned {
    Clean,
    Blocking,
    NoReceipt,
    /// A clean receipt, but for some other tree.
    OtherTree,
    Error,
}

#[derive(Default)]
pub struct FakeReviewer {
    pub script: VecDeque<Canned>,
    pub requests: Vec<ReviewRequest>,
}

impl FakeReviewer {
    pub fn with(script: impl IntoIterator<Item = Canned>) -> FakeReviewer {
        FakeReviewer { script: script.into_iter().collect(), requests: Vec::new() }
    }
}

impl Reviewer for FakeReviewer {
    fn review(&mut self, req: &ReviewRequest) -> Result<Option<ReviewReceipt>, String> {
        self.requests.push(req.clone());
        let receipt = |verdict: &str, tree: &str| ReviewReceipt {
            digest: format!("receipt-{}-{verdict}", self.requests.len()),
            subject_tree: tree.to_string(),
            verdict: verdict.into(),
            same_family_as_writer: false,
            summary: if verdict == "blocking" { "src/client.txt:3 clamp is never read".into() } else { String::new() },
            receipt: None,
        };
        match self.script.pop_front().unwrap_or(Canned::NoReceipt) {
            Canned::Clean => Ok(Some(receipt("clean", &req.tree_sha))),
            Canned::Blocking => Ok(Some(receipt("blocking", &req.tree_sha))),
            Canned::NoReceipt => Ok(None),
            Canned::OtherTree => Ok(Some(receipt("clean", "0000000000000000000000000000000000000000"))),
            Canned::Error => Err("the review plugin crashed".into()),
        }
    }
}

#[derive(Default)]
pub struct FakeForge {
    pub fail: bool,
    pub requests: Vec<ShipRequest>,
}

impl Shipper for FakeForge {
    fn open_draft(&mut self, req: &ShipRequest) -> Result<u64, String> {
        self.requests.push(req.clone());
        if self.fail {
            return Err("forge answered 500".into());
        }
        Ok(self.requests.len() as u64)
    }
}
