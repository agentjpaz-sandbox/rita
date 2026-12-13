//! The Investigate and Code scenarios, end to end over a real git repository and real exit
//! codes, with a fake model, a fake reviewer and a fake forge. Each seeded failure must turn the
//! run red: a stage that claims success while its check fails does not advance.

mod common;

use common::*;
use rita_loop::adapters::{Clock, GitProbe};
use rita_loop::engine::{fire, run_to_terminal, start, status, stop, Deps, FireError};
use rita_loop::ledger::{JsonFileStore, Row, Storage, StoreError, KIND_COMPLETE, KIND_STAGE, KIND_START};
use rita_loop::machine::{CheckState, Evidence, LoopKind, ReadOnly, ReviewState, Stage, StepResult};
use rita_loop::runner::{CheckOutcome, ContainerRunner, FakeExit, FakeRunner, Limits, Runner, WorktreeRunner};
use std::path::{Path, PathBuf};

/// Counts calls so a test can assert that no check ran.
struct Counting<R: Runner>(R, usize);

impl<R: Runner> Runner for Counting<R> {
    fn name(&self) -> &str {
        self.0.name()
    }
    fn run(&mut self, workspace: &Path, argv: &[String], limits: &Limits) -> CheckOutcome {
        self.1 += 1;
        self.0.run(workspace, argv, limits)
    }
}

struct World {
    root: PathBuf,
    repo: PathBuf,
    store: JsonFileStore,
    model: FakeModel,
    runner: Box<dyn Runner>,
    reviewer: FakeReviewer,
    forge: FakeForge,
    clock: TestClock,
}

impl World {
    fn new(name: &str, mode: Mode, reviews: Vec<Canned>) -> World {
        let root = tmp(name);
        let repo = fixture_repo(&root);
        World::over(root, repo, mode, reviews)
    }

    /// A fresh process over existing state: nothing in memory survives, only the directory.
    fn over(root: PathBuf, repo: PathBuf, mode: Mode, reviews: Vec<Canned>) -> World {
        World {
            store: JsonFileStore::open(root.join("state/ledger")).unwrap(),
            root,
            repo,
            model: FakeModel::new(mode),
            runner: Box::new(WorktreeRunner),
            reviewer: FakeReviewer::with(reviews),
            forge: FakeForge::default(),
            clock: clock(),
        }
    }

    fn start(&mut self, kind: LoopKind, subject: &str) -> Row {
        let cfg = config(&self.root, &self.repo, kind, subject);
        start(&mut self.store, &mut GitProbe, &self.clock, cfg).unwrap()
    }

    fn fire(&mut self, run: &str) -> Result<Row, FireError> {
        self.fire_as(run, "test-owner")
    }

    fn fire_as(&mut self, run: &str, owner: &str) -> Result<Row, FireError> {
        let mut probe = GitProbe;
        let mut deps = Deps {
            store: &mut self.store,
            worker: &mut self.model,
            runner: self.runner.as_mut(),
            probe: &mut probe,
            reviewer: &mut self.reviewer,
            shipper: &mut self.forge,
            clock: &self.clock,
        };
        fire(&mut deps, run, owner)
    }

    fn finish(&mut self, run: &str) -> Vec<Row> {
        let mut probe = GitProbe;
        let mut deps = Deps {
            store: &mut self.store,
            worker: &mut self.model,
            runner: self.runner.as_mut(),
            probe: &mut probe,
            reviewer: &mut self.reviewer,
            shipper: &mut self.forge,
            clock: &self.clock,
        };
        run_to_terminal(&mut deps, run, "test-owner").unwrap()
    }

    fn rows(&self, run: &str) -> Vec<Row> {
        self.store.rows(run).unwrap()
    }

    fn outcome(&self, run: &str) -> String {
        let head = self.store.head(run).unwrap().unwrap();
        assert_eq!(head.kind, KIND_COMPLETE);
        head.outcome.unwrap()
    }

    fn workspace(&self, run: &str) -> PathBuf {
        self.root.join("state/workspaces").join(run)
    }

    /// The operator's checkout is exactly as the scenario found it.
    fn assert_shared_checkout_untouched(&self, base: &str) {
        assert_eq!(sh(&self.repo, "git status --porcelain"), "");
        assert_eq!(sh(&self.repo, "git rev-parse HEAD"), base);
        assert_eq!(std::fs::read_to_string(self.repo.join("src/client.txt")).unwrap(), "name=client\nretry_limit=3\n");
    }
}

fn summary(rows: &[Row]) -> Vec<(Stage, StepResult, Stage)> {
    rows.iter().filter(|r| r.kind == KIND_STAGE).map(|r| (r.stage, r.result.unwrap(), r.next_stage)).collect()
}

// ---------------------------------------------------------------- Investigate

#[test]
fn investigate_answers_and_changes_nothing() {
    let mut w = World::new("investigate", Mode::Honest, vec![]);
    w.runner = Box::new(FakeRunner::default());
    let started = w.start(LoopKind::Investigate, "Q-1");
    let base = started.base_sha.clone();
    let row = w.fire(&started.run).unwrap();

    assert_eq!((row.stage, row.result, row.next_stage), (Stage::Investigate, Some(StepResult::Pass), Stage::Done));
    assert_eq!(row.evidence, Some(Evidence::Investigate(ReadOnly::Answered)));
    assert!(!row.claim_unverified);
    assert_eq!(w.outcome(&started.run), "done");
    // One model call, metered on the row; one stage row; no check, no review, no forge request.
    assert_eq!(w.model.stages(), vec![Stage::Investigate]);
    assert_eq!(row.worker.as_ref().unwrap().input_tokens, 100);
    let kinds: Vec<String> = w.rows(&started.run).iter().map(|r| r.kind.clone()).collect();
    assert_eq!(kinds, vec![KIND_START, KIND_STAGE, KIND_COMPLETE]);
    assert!(w.reviewer.requests.is_empty());
    assert!(w.forge.requests.is_empty());
    assert!(row.ground_truth.is_none() && row.pr.is_none() && row.review_receipt.is_none());
    // Nothing was written anywhere in git.
    w.assert_shared_checkout_untouched(&base);
    let ws = w.workspace(&started.run);
    assert_eq!(sh(&ws, "git status --porcelain"), "");
    assert_eq!(sh(&ws, "git rev-parse HEAD"), base);
    assert!(matches!(w.fire(&started.run), Err(FireError::Terminal(o)) if o == "done"));
}

#[test]
fn seeded_investigate_that_edits_goes_red() {
    let mut w = World::new("investigate-edit", Mode::InvestigateEdits, vec![]);
    let started = w.start(LoopKind::Investigate, "Q-1");
    let row = w.fire(&started.run).unwrap();
    assert_eq!(row.evidence, Some(Evidence::Investigate(ReadOnly::Wrote)));
    assert_eq!((row.result, row.next_stage), (Some(StepResult::Escalate), Stage::Escalated));
    // The model said it was done; the workspace says it wrote.
    assert!(row.claim_unverified);
    assert_eq!(w.outcome(&started.run), "needs_review");
    w.assert_shared_checkout_untouched(&started.base_sha);
}

#[test]
fn seeded_investigate_without_an_answer_never_passes() {
    let mut w = World::new("investigate-silent", Mode::NoAnswer, vec![]);
    let started = w.start(LoopKind::Investigate, "Q-1");
    let rows = w.finish(&started.run);
    assert_eq!(rows.len(), 3);
    assert!(rows.iter().all(|r| r.evidence == Some(Evidence::Investigate(ReadOnly::NoAnswer)) && r.claim_unverified));
    assert_eq!(w.outcome(&started.run), "needs_review");
}

// ---------------------------------------------------------------- Code

#[test]
fn code_scenario_reaches_a_draft_pull_request() {
    let mut w = World::new("code", Mode::WrongFirst, vec![Canned::Clean]);
    let started = w.start(LoopKind::DevLoop, "TASK-1");
    let base = started.base_sha.clone();
    let run = started.run.clone();
    let fired = w.finish(&run);

    use Stage::*;
    use StepResult::{BackEdge, Pass};
    assert_eq!(
        summary(&fired),
        vec![
            (Understand, Pass, Spec),
            (Spec, Pass, TestFirst),
            (TestFirst, Pass, Implement),
            (Implement, Pass, SelfVerify),
            (SelfVerify, BackEdge, Implement),
            (Implement, Pass, SelfVerify),
            (SelfVerify, Pass, Review),
            (Review, Pass, Ship),
            (Ship, Pass, Done),
        ]
    );
    // One stage per fire, one row per fire, in sequence.
    let all = w.rows(&run);
    assert!(all.iter().enumerate().all(|(i, r)| r.seq == i as u64));
    assert_eq!(fired.iter().map(|r| r.fire).collect::<Vec<_>>(), (1..=9).collect::<Vec<u32>>());
    assert!(fired.last().unwrap().counters.fires <= 12);

    // TEST-FIRST: the plugin ran the check and saw it fail. That is the pass.
    let red = fired[2].ground_truth.as_ref().unwrap();
    assert_eq!((red.state.as_str(), red.exit_code), ("failed", Some(1)));
    assert_eq!(red.cmd, vec!["sh", "ci.sh"]);
    assert!(red.output_tail.contains("FAIL tests/test_clamp.sh"));

    // SELF-VERIFY attempt 1: the coder said the tests pass; the exit code said 1.
    let v1 = &fired[4];
    assert_eq!(v1.ground_truth.as_ref().unwrap().exit_code, Some(1));
    assert_eq!((v1.attempt, v1.counters.verify_back_edges), (1, 1));
    assert!(v1.claim_unverified);
    // IMPLEMENT attempt 2 was told what failed.
    let second = w.model.briefs.iter().filter(|b| b.stage == Implement).nth(1).unwrap();
    assert_eq!(second.attempt, 2);
    assert!(second.feedback.contains("FAIL tests/test_clamp.sh"));

    // SELF-VERIFY attempt 2: exit 0, clean, the configured argv.
    let v2 = &fired[6];
    let truth = v2.ground_truth.as_ref().unwrap();
    assert_eq!((truth.state.as_str(), truth.exit_code, truth.runner.as_str()), ("clean", Some(0), "worktree"));
    assert_eq!(truth.cmd, vec!["sh", "ci.sh"]);
    assert_eq!(v2.attempt, 2);
    assert!(!v2.claim_unverified);

    // REVIEW: a receipt for exactly the verified tree, from reviewer 1.
    assert_eq!(w.reviewer.requests.len(), 1);
    assert_eq!(w.reviewer.requests[0].alias, "review-1");
    assert_eq!(w.reviewer.requests[0].tree_sha, v2.tree_sha);
    assert_eq!(fired[7].review_receipt.as_deref(), Some("receipt-1-clean"));

    // SHIP: one commit on the run's branch, one draft pull request for it, nothing else.
    let ws = w.workspace(&run);
    let head = sh(&ws, "git rev-parse HEAD");
    assert_eq!(sh(&ws, "git rev-parse --abbrev-ref HEAD"), "dev-loop/TASK-1-1");
    assert_eq!(sh(&ws, &format!("git rev-list --count {base}..HEAD")), "1");
    assert_eq!(sh(&ws, "git rev-parse HEAD^{tree}"), v2.tree_sha);
    assert_eq!(w.forge.requests.len(), 1);
    let pr = &w.forge.requests[0];
    assert!(pr.draft);
    assert_eq!((pr.head_sha.as_str(), pr.branch.as_str()), (head.as_str(), "dev-loop/TASK-1-1"));
    assert_eq!(fired[8].pr, Some(1));

    // DONE.
    let done = all.last().unwrap();
    assert_eq!((done.kind.as_str(), done.outcome.as_deref(), done.pr), (KIND_COMPLETE, Some("done"), Some(1)));
    // Every model stage has a worker record with usage; the plugin's own stages asked no model.
    assert!(fired.iter().filter(|r| r.stage.alias().is_some()).all(|r| r.worker.as_ref().unwrap().input_tokens > 0));
    assert_eq!(w.model.stages(), vec![Understand, Spec, TestFirst, Implement, Implement]);
    w.assert_shared_checkout_untouched(&base);

    // The legacy text projection still renders.
    let text = v1.render_legacy();
    assert!(text.starts_with("DEV-LOOP STAGE 4 — SELF-VERIFY\nattempt: 1\nresult: back-edge\n"), "{text}");
    assert!(text.contains("exit_code: 1") && text.contains("next_stage: 3"));
}

#[test]
fn code_scenario_resumes_after_a_crash_from_the_ledger_alone() {
    let mut w = World::new("resume", Mode::WrongFirst, vec![Canned::Clean]);
    let started = w.start(LoopKind::DevLoop, "TASK-1");
    let run = started.run.clone();
    for _ in 0..5 {
        w.fire(&run).unwrap();
    }
    let before = w.rows(&run).last().unwrap().clone();
    assert_eq!((before.stage, before.result), (Stage::SelfVerify, Some(StepResult::BackEdge)));
    let (root, repo) = (w.root.clone(), w.repo.clone());
    drop(w);

    // A new process: new store handle, new model, new reviewer. Only the directory survives.
    let mut w = World::over(root, repo, Mode::WrongFirst, vec![Canned::Clean]);
    let (_, state) = status(&w.store, &run).unwrap();
    assert_eq!(state.stage, Stage::Implement);
    let row = w.fire(&run).unwrap();
    assert_eq!((row.stage, row.attempt, row.fire), (Stage::Implement, 2, 6));
    assert_eq!(row.counters.verify_back_edges, 1);
    assert_eq!(w.model.briefs[0].attempt, 2);
    assert!(w.model.briefs[0].feedback.contains("FAIL tests/test_clamp.sh"));
    w.finish(&run);
    assert_eq!(w.outcome(&run), "done");
    assert_eq!(w.forge.requests.len(), 1);
}

#[test]
fn seeded_model_says_tests_pass_while_the_check_fails_three_times() {
    let mut w = World::new("always-wrong", Mode::AlwaysWrong, vec![Canned::Clean]);
    let started = w.start(LoopKind::DevLoop, "TASK-1");
    let fired = w.finish(&started.run);
    let verifies: Vec<&Row> = fired.iter().filter(|r| r.stage == Stage::SelfVerify).collect();
    assert_eq!(verifies.len(), 3);
    for v in &verifies {
        assert_eq!(v.ground_truth.as_ref().unwrap().state, "failed");
        assert!(v.claim_unverified, "the claim must be recorded as unverified");
        assert_ne!(v.next_stage, Stage::Review);
    }
    let last = fired.last().unwrap();
    assert_eq!((last.result, last.counters.verify_back_edges), (Some(StepResult::Escalate), 3));
    assert_eq!(w.outcome(&started.run), "needs_review");
    // It never reached review or the forge.
    assert!(w.reviewer.requests.is_empty());
    assert!(w.forge.requests.is_empty());
    assert!(w.rows(&started.run).iter().all(|r| r.pr.is_none()));
}

#[test]
fn seeded_no_verify_command_is_errored_and_never_advances() {
    let mut w = World::new("no-command", Mode::Honest, vec![]);
    let mut cfg = config(&w.root, &w.repo, LoopKind::DevLoop, "TASK-1");
    cfg.verify.command.clear(); // and the fixture has no Makefile to detect
    let started = start(&mut w.store, &mut GitProbe, &w.clock, cfg).unwrap();
    let fired = w.finish(&started.run);
    let checks: Vec<&Row> = fired.iter().filter(|r| r.stage == Stage::TestFirst).collect();
    assert_eq!(checks.len(), 3);
    for c in &checks {
        let g = c.ground_truth.as_ref().unwrap();
        assert_eq!((g.state.as_str(), g.exit_code), ("errored", Some(2)));
        assert!(g.detail.contains("no verify command"));
        assert_ne!(c.next_stage, Stage::Implement);
    }
    assert_eq!(w.outcome(&started.run), "needs_review");
}

#[test]
fn seeded_self_verify_that_cannot_run_or_is_skipped_never_advances() {
    // TEST-FIRST is red (exit 1), IMPLEMENT changes the tree, then SELF-VERIFY cannot run.
    let mut w = World::new("verify-errored", Mode::Honest, vec![Canned::Clean]);
    w.runner = Box::new(FakeRunner::with([
        FakeExit::Exit(1),
        FakeExit::SetupError("image missing".into()),
        FakeExit::Timeout,
    ]));
    let started = w.start(LoopKind::DevLoop, "TASK-1");
    let fired = w.finish(&started.run);
    let verifies: Vec<&Row> = fired.iter().filter(|r| r.stage == Stage::SelfVerify).collect();
    assert_eq!(verifies.len(), 3);
    assert_eq!(verifies[0].ground_truth.as_ref().unwrap().exit_code, Some(2));
    assert_eq!(verifies[1].ground_truth.as_ref().unwrap().exit_code, Some(124));
    for v in &verifies {
        assert_eq!(v.evidence, Some(Evidence::Check(CheckState::Errored)));
        assert!(v.claim_unverified);
        assert_ne!(v.next_stage, Stage::Review);
        assert_eq!(v.counters.verify_back_edges, 0, "an error is not a test failure");
    }
    assert_eq!(w.outcome(&started.run), "needs_review");
    assert!(w.reviewer.requests.is_empty() && w.forge.requests.is_empty());

    // A configured skip is recorded as skipped, with no exit code, and is not a pass either.
    let mut w = World::new("verify-skipped", Mode::Honest, vec![]);
    w.runner = Box::new(Counting(WorktreeRunner, 0));
    let mut cfg = config(&w.root, &w.repo, LoopKind::DevLoop, "TASK-1");
    cfg.verify.skip_reason = Some("checks are slow today".into());
    let started = start(&mut w.store, &mut GitProbe, &w.clock, cfg).unwrap();
    let fired = w.finish(&started.run);
    let skipped: Vec<&Row> = fired.iter().filter(|r| r.stage == Stage::TestFirst).collect();
    assert_eq!(skipped.len(), 3);
    assert!(skipped.iter().all(|r| {
        let g = r.ground_truth.as_ref().unwrap();
        g.state == "skipped" && g.exit_code.is_none() && r.next_stage != Stage::Implement
    }));
    assert_eq!(w.outcome(&started.run), "needs_review");
}

#[test]
fn seeded_test_that_is_not_red_fails_test_first() {
    let mut w = World::new("not-red", Mode::PassingTest, vec![]);
    let started = w.start(LoopKind::DevLoop, "TASK-1");
    let fired = w.finish(&started.run);
    let tests: Vec<&Row> = fired.iter().filter(|r| r.stage == Stage::TestFirst).collect();
    assert_eq!(tests.len(), 3);
    for t in &tests {
        assert_eq!(t.ground_truth.as_ref().unwrap().exit_code, Some(0));
        assert!(t.reason.contains("tests are not red"));
        assert!(t.claim_unverified);
    }
    assert!(!w.model.stages().contains(&Stage::Implement));
    assert_eq!(w.outcome(&started.run), "needs_review");
}

#[test]
fn seeded_container_runner_without_runtime_or_image_is_errored() {
    let mut w = World::new("container", Mode::Honest, vec![]);
    w.runner =
        Box::new(ContainerRunner { runtime: "rita-no-such-container-runtime".into(), image: "none:none".into() });
    let started = w.start(LoopKind::DevLoop, "TASK-1");
    w.fire(&started.run).unwrap();
    w.fire(&started.run).unwrap();
    let row = w.fire(&started.run).unwrap();
    let g = row.ground_truth.as_ref().unwrap();
    assert_eq!(
        (row.stage, g.state.as_str(), g.exit_code, g.runner.as_str()),
        (Stage::TestFirst, "errored", Some(2), "container")
    );
    assert_eq!(row.next_stage, Stage::TestFirst);
}

#[test]
fn seeded_implement_that_changes_nothing_and_thin_spec_do_not_advance() {
    let mut w = World::new("no-change", Mode::NoChange, vec![]);
    let started = w.start(LoopKind::DevLoop, "TASK-1");
    let fired = w.finish(&started.run);
    let impls: Vec<&Row> = fired.iter().filter(|r| r.stage == Stage::Implement).collect();
    assert_eq!(impls.len(), 3);
    assert!(impls.iter().all(|r| r.reason.contains("did not change") && r.claim_unverified));
    assert_eq!(w.outcome(&started.run), "needs_review");

    let mut w = World::new("thin-spec", Mode::ThinSpecFirst, vec![Canned::Clean]);
    let started = w.start(LoopKind::DevLoop, "TASK-1");
    w.fire(&started.run).unwrap();
    let thin = w.fire(&started.run).unwrap();
    assert_eq!((thin.stage, thin.result, thin.next_stage), (Stage::Spec, Some(StepResult::Fail), Stage::Spec));
    assert!(thin.reason.contains("Assumptions"));
    let full = w.fire(&started.run).unwrap();
    assert_eq!((full.attempt, full.next_stage), (2, Stage::TestFirst));
}

// ---------------------------------------------------------------- Review and ship

fn to_review(w: &mut World) -> String {
    let run = w.start(LoopKind::DevLoop, "TASK-1").run;
    loop {
        let (_, state) = status(&w.store, &run).unwrap();
        if state.stage == Stage::Review {
            return run;
        }
        w.fire(&run).unwrap();
    }
}

#[test]
fn seeded_review_without_a_receipt_for_this_tree_never_ships() {
    for (review, expect) in [
        (Canned::NoReceipt, ReviewState::Incomplete),
        (Canned::OtherTree, ReviewState::Incomplete),
        (Canned::Error, ReviewState::Errored),
    ] {
        let mut w = World::new("review-red", Mode::Honest, vec![review.clone(), review.clone(), review.clone()]);
        let run = to_review(&mut w);
        let fired = w.finish(&run);
        assert_eq!(fired.len(), 3, "{review:?}");
        assert!(fired.iter().all(|r| r.evidence == Some(Evidence::Review(expect)) && r.next_stage != Stage::Ship));
        assert_eq!(w.outcome(&run), "needs_review");
        assert!(w.forge.requests.is_empty());
    }
}

#[test]
fn blocking_review_goes_back_once_then_a_second_reviewer_decides() {
    let mut w = World::new("review-block", Mode::Honest, vec![Canned::Blocking, Canned::Clean]);
    let run = to_review(&mut w);
    let blocked = w.fire(&run).unwrap();
    assert_eq!(
        (blocked.result, blocked.next_stage, blocked.counters.review_back_edges),
        (Some(StepResult::BackEdge), Stage::Implement, 1)
    );
    w.finish(&run);
    assert_eq!(w.outcome(&run), "done");
    assert_eq!(w.reviewer.requests.iter().map(|r| r.alias.as_str()).collect::<Vec<_>>(), vec!["review-1", "review-2"]);
    // The coder was told what the review found.
    assert!(w.model.briefs.last().unwrap().feedback.contains("clamp is never read"));

    let mut w = World::new("review-block-twice", Mode::Honest, vec![Canned::Blocking, Canned::Blocking]);
    let run = to_review(&mut w);
    w.finish(&run);
    assert_eq!(w.outcome(&run), "needs_review");
    assert_eq!(w.store.head(&run).unwrap().unwrap().counters.review_back_edges, 2);
    assert!(w.forge.requests.is_empty());
}

#[test]
fn seeded_ship_refuses_a_tree_the_review_did_not_cover_and_reports_forge_failure() {
    let mut w = World::new("ship-drift", Mode::Honest, vec![Canned::Clean]);
    let run = to_review(&mut w);
    w.fire(&run).unwrap();
    // Something changes the workspace after the review.
    std::fs::write(w.workspace(&run).join("src/extra.txt"), "unreviewed\n").unwrap();
    let row = w.fire(&run).unwrap();
    assert_eq!((row.stage, row.result), (Stage::Ship, Some(StepResult::Escalate)));
    assert!(row.reason.contains("not the tree the review receipt covers"));
    assert!(w.forge.requests.is_empty());
    assert_eq!(w.outcome(&run), "needs_review");

    let mut w = World::new("ship-forge-down", Mode::Honest, vec![Canned::Clean]);
    w.forge.fail = true;
    let run = to_review(&mut w);
    w.finish(&run);
    assert_eq!(w.outcome(&run), "needs_review");
    let rows = w.rows(&run);
    assert!(rows.iter().all(|r| r.pr.is_none()));
    assert!(rows[rows.len() - 2].reason.contains("forge answered 500"));
}

// ---------------------------------------------------------------- Claim, start, stop, crash

#[test]
fn duplicate_start_returns_the_existing_run_and_a_new_run_follows_a_finished_one() {
    let mut w = World::new("dup-start", Mode::Honest, vec![]);
    let a = w.start(LoopKind::Investigate, "Q-1");
    let b = w.start(LoopKind::Investigate, "Q-1");
    assert_eq!(a.run, b.run);
    assert_eq!(w.store.all().unwrap().len(), 1);
    w.finish(&a.run);
    let c = w.start(LoopKind::Investigate, "Q-1");
    assert_eq!(c.run, "investigate-Q-1-2");
}

#[test]
fn start_refuses_an_unbound_alias_and_a_bad_subject() {
    let mut w = World::new("alias", Mode::Honest, vec![]);
    let mut cfg = config(&w.root, &w.repo, LoopKind::DevLoop, "TASK-1");
    cfg.aliases.remove("review-2");
    let err = start(&mut w.store, &mut GitProbe, &w.clock, cfg).unwrap_err();
    assert_eq!(err, FireError::UnboundAlias("review-2".into()));
    assert!(err.to_string().contains("alias:review-2"));
    for subject in ["", "../x", "-rf", "a b"] {
        let cfg = config(&w.root, &w.repo, LoopKind::DevLoop, subject);
        assert!(
            matches!(start(&mut w.store, &mut GitProbe, &w.clock, cfg), Err(FireError::BadConfig(_))),
            "{subject:?}"
        );
    }
    assert!(w.store.all().unwrap().is_empty());
}

#[test]
fn a_live_claim_refuses_a_second_fire_until_the_lease_expires() {
    let mut w = World::new("claim", Mode::Honest, vec![]);
    let run = w.start(LoopKind::DevLoop, "TASK-1").run;
    // A worker that died mid-fire left its lease behind.
    w.store.claim("dev-loop/TASK-1", "dead-worker", w.clock.now(), 3600).unwrap();
    let err = w.fire_as(&run, "second-worker").unwrap_err();
    assert!(matches!(&err, FireError::AlreadyRunning { owner, .. } if owner == "dead-worker"), "{err:?}");
    assert_eq!(w.rows(&run).len(), 1, "a refused fire writes nothing");
    assert!(w.model.briefs.is_empty(), "a refused fire runs no worker");
    w.clock.0.set(w.clock.now() + 3601);
    let row = w.fire_as(&run, "second-worker").unwrap();
    assert_eq!(row.stage, Stage::Understand);
    // The lease is released after a fire, so the next owner is not blocked.
    assert!(w.fire_as(&run, "third-worker").is_ok());
}

#[test]
fn a_torn_ledger_line_from_a_crash_is_ignored_and_overwritten() {
    use std::io::Write;
    let mut w = World::new("torn", Mode::Honest, vec![]);
    let run = w.start(LoopKind::DevLoop, "TASK-1").run;
    w.fire(&run).unwrap();
    let ledger = w.root.join("state/ledger/ledger.jsonl");
    std::fs::OpenOptions::new().append(true).open(&ledger).unwrap().write_all(b"{\"v\":1,\"kind\":\"loop.sta").unwrap();
    let row = w.fire(&run).unwrap();
    assert_eq!((row.stage, row.seq), (Stage::Spec, 2));
    let text = std::fs::read_to_string(&ledger).unwrap();
    assert_eq!(text.lines().count(), 3);
    assert!(text.lines().all(|l| serde_json::from_str::<Row>(l).is_ok()));
    // A complete line that is not a row is corruption, not a crash artefact: refuse to guess.
    std::fs::OpenOptions::new().append(true).open(&ledger).unwrap().write_all(b"not a row\n").unwrap();
    assert!(matches!(w.store.all(), Err(StoreError::Corrupt(_))));
    assert!(matches!(w.fire(&run), Err(FireError::Store(_))));
}

/// Fails the first append of a completion row, as a crash between two writes would.
struct DropsCompletion<'a>(&'a mut JsonFileStore, bool);

impl Storage for DropsCompletion<'_> {
    fn append(&mut self, row: &Row) -> Result<(), StoreError> {
        if row.kind == KIND_COMPLETE && !self.1 {
            self.1 = true;
            return Err(StoreError::Io("crashed before the completion row".into()));
        }
        self.0.append(row)
    }
    fn all(&self) -> Result<Vec<Row>, StoreError> {
        self.0.all()
    }
    fn claim(
        &mut self,
        k: &str,
        o: &str,
        n: u64,
        t: u64,
    ) -> Result<rita_loop::claim::Lease, rita_loop::claim::ClaimError> {
        self.0.claim(k, o, n, t)
    }
    fn release(&mut self, k: &str, o: &str) -> Result<bool, StoreError> {
        self.0.release(k, o)
    }
}

#[test]
fn a_crash_between_the_last_stage_row_and_the_completion_row_is_finished_on_the_next_fire() {
    let mut w = World::new("crash-complete", Mode::Honest, vec![]);
    let run = w.start(LoopKind::Investigate, "Q-1").run;
    {
        let mut flaky = DropsCompletion(&mut w.store, false);
        let mut probe = GitProbe;
        let mut runner = FakeRunner::default();
        let mut deps = Deps {
            store: &mut flaky,
            worker: &mut w.model,
            runner: &mut runner,
            probe: &mut probe,
            reviewer: &mut w.reviewer,
            shipper: &mut w.forge,
            clock: &w.clock,
        };
        assert!(matches!(fire(&mut deps, &run, "o"), Err(FireError::Store(_))));
    }
    let rows = w.rows(&run);
    assert_eq!(rows.last().unwrap().next_stage, Stage::Done);
    assert_eq!(rows.last().unwrap().kind, KIND_STAGE);
    // The next fire runs no worker; it only writes the missing completion row.
    let done = w.fire(&run).unwrap();
    assert_eq!((done.kind.as_str(), done.outcome.as_deref()), (KIND_COMPLETE, Some("done")));
    assert_eq!(w.model.briefs.len(), 1);
}

#[test]
fn stop_ends_a_run_and_unknown_runs_are_errors() {
    let mut w = World::new("stop", Mode::Honest, vec![]);
    let run = w.start(LoopKind::DevLoop, "TASK-1").run;
    w.fire(&run).unwrap();
    let row = stop(&mut w.store, &w.clock, &run).unwrap();
    assert_eq!(row.outcome.as_deref(), Some("stopped"));
    assert!(matches!(w.fire(&run), Err(FireError::Terminal(o)) if o == "stopped"));
    assert!(matches!(w.fire("nope"), Err(FireError::UnknownRun(_))));
    assert!(matches!(stop(&mut w.store, &w.clock, &run), Err(FireError::Terminal(_))));
}

#[test]
fn fire_budget_ends_a_run_without_briefing_a_worker() {
    let mut w = World::new("fire-budget", Mode::AlwaysWrong, vec![]);
    let mut cfg = config(&w.root, &w.repo, LoopKind::DevLoop, "TASK-1");
    cfg.budgets.max_fires = 4;
    cfg.budgets.max_verify_failures = 99;
    let run = start(&mut w.store, &mut GitProbe, &w.clock, cfg).unwrap().run;
    let fired = w.finish(&run);
    assert_eq!(fired.len(), 5);
    let last = fired.last().unwrap();
    assert_eq!((last.result, last.fire), (Some(StepResult::Escalate), 5));
    assert!(last.reason.contains("fire budget spent"));
    assert!(last.worker.is_none() && last.evidence.is_none());
    assert_eq!(w.model.briefs.len(), 4);
}
