//! The gate end to end on the fake forge: every step is seen allowing and refusing, with the
//! exit code callers program against, and the commit status is checked where it lands.

mod common;

use common::*;
use rita_forge::fake::SeedPr;
use rita_forge::{CheckState, Effect, ErrorKind, FakeForge, Fault, Forge, Pr, PrState, Repo, StatusState};
use rita_gate::gate::{Action, Config, Exit, Gate, Mode, Outcome, Request, ReviewRun, Reviewer};
use rita_gate::receipt::{canonical, sha256_hex, Body, Outcome as FindingOutcome, Subject};
use serde_json::{json, Value};
use std::cell::RefCell;
use std::path::PathBuf;
use std::rc::Rc;

const MERGE: Action = Action::Merge { no_merge: false };

struct Fx {
    forge: Rc<FakeForge>,
    receipts: Shared,
    clock: FakeClock,
    cfg: Config,
    lock_dir: PathBuf,
}

impl Fx {
    /// One open pull request at `HEAD`, the given receipts, no CI in the repository.
    fn new(receipts: Vec<Value>) -> Fx {
        static N: std::sync::atomic::AtomicU32 = std::sync::atomic::AtomicU32::new(0);
        let n = N.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        let lock_dir = std::env::temp_dir().join(format!("rita-gate-test-{}-{n}", std::process::id()));
        std::fs::create_dir_all(&lock_dir).unwrap();
        let cfg = Config { lock_dir: Some(lock_dir.clone()), ..Config::default() };
        Fx { forge: Rc::new(forge()), receipts: Shared::of(receipts), clock: FakeClock::default(), cfg, lock_dir }
    }

    fn clean() -> Fx {
        Fx::new(vec![seal(&clean(HEAD))])
    }

    fn request(&self, action: Action) -> Request {
        Request { repo: REPO.into(), pr: Some(1), head: None, action, actor: "operator".into(), session: "s-1".into() }
    }

    fn run(&self, action: Action) -> Outcome {
        self.run_with(&self.request(action), None)
    }

    fn run_with(&self, request: &Request, reviewer: Option<&dyn Reviewer>) -> Outcome {
        let keys = keys();
        Gate {
            forge: &*self.forge,
            keys: &keys,
            receipts: &self.receipts,
            clock: &self.clock,
            reviewer,
            cfg: self.cfg.clone(),
        }
        .run(request)
    }

    fn statuses(&self, sha: &str) -> Vec<(String, CheckState, String)> {
        self.forge.statuses(&repo(), sha).unwrap().into_iter().map(|c| (c.context, c.state, c.description)).collect()
    }

    fn count(&self, op: &str) -> usize {
        self.forge.calls(op).len()
    }

    fn pr(&self) -> Pr {
        self.forge.pr(&repo(), 1).unwrap()
    }
}

impl Drop for Fx {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.lock_dir);
    }
}

fn assert_exit(o: &Outcome, exit: Exit, step: &str) {
    assert_eq!((o.exit(), o.step), (exit, step), "{o:#?}");
    assert_eq!(o.decision, if exit == Exit::Ok { "allow" } else { "deny" });
    assert!(!o.reasons.is_empty() && !o.reasons[0].is_empty());
}

// ---- the whole path ----

#[test]
fn a_clean_reviewed_pull_request_merges_pinned_to_the_reviewed_head() {
    let fx = Fx::clean();
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::Ok, "merge-verification");
    assert_eq!(
        o.steps,
        [
            "arguments",
            "resolve-pr",
            "empty-diff",
            "lock",
            "review",
            "ci",
            "head-stability",
            "final-review-evidence",
            "merge-payload",
            "merge-api",
            "merge-verification"
        ]
    );
    assert!(fx.pr().merged);
    let merge = &fx.forge.calls("merge")[0];
    assert_eq!(merge.args["merge"]["expected_head"], HEAD);
    let message = merge.args["merge"]["message"].as_str().unwrap();
    assert!(message.contains(&format!("Reviewed-SHA: {HEAD}\n")), "{message}");
    assert!(message.contains("Merged-By: operator session=s-1"), "{message}");
    assert_eq!(o.evidence.head.as_deref(), Some(HEAD));
    assert!(o.evidence.merged && o.evidence.merge_sha.is_some());
    assert_eq!(o.evidence.receipt.as_ref().unwrap().len(), 64);
    // The verdict is on the head commit as a status.
    assert_eq!(
        fx.statuses(HEAD)[0],
        ("rita/review".into(), CheckState::Success, "no blocking findings (1 advisory)".into())
    );
}

#[test]
fn check_decides_without_writing_anything() {
    let fx = Fx::clean();
    let o = fx.run(Action::Check);
    assert_exit(&o, Exit::Ok, "final-review-evidence");
    assert!(!o.steps.contains(&"lock"));
    for write in ["set_status", "merge", "edit_pr", "comment", "set_draft", "open_pr"] {
        assert_eq!(fx.count(write), 0, "{write}");
    }
    assert!(!fx.pr().merged);
}

// ---- arguments: 5 ----

#[test]
fn bad_arguments_are_refused_before_any_forge_call() {
    let fx = Fx::clean();
    let bad = [
        Request { repo: "not-a-repo".into(), ..fx.request(Action::Check) },
        Request { repo: "acme/app/../x".into(), ..fx.request(Action::Check) },
        Request { pr: Some(0), ..fx.request(Action::Check) },
        Request { pr: None, head: None, ..fx.request(Action::Check) },
        Request { pr: None, head: Some("--title".into()), ..fx.request(Action::Check) },
    ];
    for request in bad {
        assert_exit(&fx.run_with(&request, None), Exit::BadArguments, "arguments");
    }
    assert!(fx.forge.log().is_empty());
}

// ---- resolve-pr: 3 ----

#[test]
fn no_usable_pull_request() {
    let fx = Fx::clean();
    assert_exit(&fx.run_with(&Request { pr: Some(99), ..fx.request(Action::Check) }, None), Exit::NoPr, "resolve-pr");
    assert_exit(
        &fx.run_with(&Request { pr: None, head: Some("ghost".into()), ..fx.request(Action::Check) }, None),
        Exit::NoPr,
        "resolve-pr",
    );
    // Passing by head branch: the open pull request is found.
    assert_exit(
        &fx.run_with(&Request { pr: None, head: Some("feature".into()), ..fx.request(Action::Check) }, None),
        Exit::Ok,
        "final-review-evidence",
    );
    // Closed without merging.
    fx.forge.edit_pr(&repo(), 1, &rita_forge::PrPatch { state: Some(PrState::Closed), ..Default::default() }).unwrap();
    assert_exit(&fx.run(Action::Check), Exit::NoPr, "resolve-pr");
}

#[test]
fn an_already_merged_pull_request_is_a_success_and_is_not_merged_again() {
    let fx = Fx::clean();
    assert_exit(&fx.run(MERGE), Exit::Ok, "merge-verification");
    let again = fx.run(MERGE);
    assert_exit(&again, Exit::Ok, "resolve-pr");
    assert!(again.reasons[0].contains("already merged"));
    assert_eq!(fx.count("merge"), 1);
}

#[test]
fn a_draft_can_be_checked_but_not_merged() {
    let fx = Fx::clean();
    fx.forge.set_draft(&repo(), 1, true).unwrap();
    assert_exit(&fx.run(Action::Check), Exit::Ok, "final-review-evidence");
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::NoPr, "resolve-pr");
    assert!(o.reasons[0].contains("draft"));
    assert_eq!(fx.count("merge"), 0);
}

// ---- empty-diff: 7 ----

#[test]
fn an_empty_pull_request_is_closed_by_a_merge_run_and_only_reported_by_a_check() {
    let fx = Fx::clean();
    fx.forge.push(REPO, "feature", HEAD, "", &[]).unwrap();
    assert_exit(&fx.run(Action::Check), Exit::EmptyDiff, "empty-diff");
    assert_eq!(fx.pr().state, PrState::Open);
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::EmptyDiff, "empty-diff");
    assert_eq!(fx.pr().state, PrState::Closed);
    assert_eq!(fx.count("merge"), 0);
}

// ---- lock: 11 ----

#[test]
fn one_merge_run_per_pull_request() {
    let fx = Fx::clean();
    let held = rita_gate::lock::PrLock::acquire(&fx.lock_dir, REPO, 1).unwrap();
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::Locked, "lock");
    assert_eq!((fx.count("merge"), fx.count("set_status")), (0, 0));
    // A check takes no lock and is not refused.
    assert_exit(&fx.run(Action::Check), Exit::Ok, "final-review-evidence");
    drop(held);
    assert_exit(&fx.run(MERGE), Exit::Ok, "merge-verification");
}

#[test]
fn without_a_lock_directory_nothing_merges() {
    let mut fx = Fx::clean();
    fx.cfg.lock_dir = None;
    assert_exit(&fx.run(MERGE), Exit::Locked, "lock");
    fx.cfg.lock_dir = Some(fx.lock_dir.join("does-not-exist"));
    assert_exit(&fx.run(MERGE), Exit::Locked, "lock");
    assert_eq!(fx.count("merge"), 0);
}

// ---- review: 6, 8, 10, 12 ----

#[test]
fn a_blocking_verdict_denies_and_is_published_as_a_failure() {
    let fx = Fx::new(vec![seal(&blocking(HEAD, &["h1", "h2"]))]);
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::Blocking, "review");
    assert_eq!(o.evidence.verdict.as_deref(), Some("blocking"));
    assert_eq!(
        fx.statuses(HEAD),
        [("rita/review".into(), CheckState::Failure, "2 blocking finding(s); merge gated".into())]
    );
    assert_eq!(fx.count("merge"), 0);
    // A check also denies, and publishes nothing.
    let fx = Fx::new(vec![seal(&blocking(HEAD, &["h1"]))]);
    assert_exit(&fx.run(Action::Check), Exit::Blocking, "review");
    assert_eq!(fx.count("set_status"), 0);
}

#[test]
fn the_status_action_publishes_the_verdict_on_the_head_commit() {
    let mut fx = Fx::clean();
    fx.cfg.status_context = "review/custom".into();
    let o = fx.run(Action::Status);
    assert_exit(&o, Exit::Ok, "final-review-evidence");
    assert_eq!(o.evidence.status_published.as_deref(), Some("success: no blocking findings (1 advisory)"));
    let call = &fx.forge.calls("set_status")[0];
    assert_eq!(call.args["sha"], HEAD);
    assert_eq!(call.args["status"]["context"], "review/custom");
    assert_eq!(call.args["status"]["state"], "success");
    assert!(fx.statuses(HEAD2).is_empty(), "no other commit gets a status");
    assert_eq!(fx.count("merge"), 0);

    let mut no_advisory = clean(HEAD);
    no_advisory.findings.counts.insert("advisory".into(), 0);
    let fx = Fx::new(vec![seal(&no_advisory)]);
    fx.run(Action::Status);
    assert_eq!(fx.statuses(HEAD)[0].2, "no blocking findings");
}

/// Seeded red: no verdict for the head is not a pass, and no status of any kind is published
/// for a review that did not happen. Absence is the signal.
#[test]
fn no_verdict_for_the_head_fails_closed_and_publishes_nothing() {
    let fx = Fx::new(vec![]);
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::ReviewIncomplete, "review");
    assert_eq!((fx.count("set_status"), fx.count("merge")), (0, 0));

    // The only receipt is for another head: the push after the review is not covered by it.
    let fx = Fx::new(vec![seal(&clean(HEAD2))]);
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::ReviewIncomplete, "review");
    assert!(o.reasons[0].contains("another head"), "{}", o.reasons[0]);
    assert_eq!((fx.count("set_status"), fx.count("merge")), (0, 0));

    // The head was reviewed, then the diff the forge serves changed.
    let fx = Fx::clean();
    fx.forge.push(REPO, "feature", HEAD, "a different diff\n", &["src/pay.py"]).unwrap();
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::ReviewIncomplete, "review");
    assert!(o.reasons[0].contains("another diff"), "{}", o.reasons[0]);
}

/// Seeded red: a tampered receipt, a receipt from an untrusted signer and a receipt for another
/// pull request are each rejected, reported, and count for nothing.
#[test]
fn receipts_that_do_not_verify_count_for_nothing() {
    // A blocking receipt rewritten as clean, with its digest recomputed to match.
    let mut tampered = seal(&blocking(HEAD, &["h1"]));
    tampered["body"]["verdict"] = json!("clean");
    tampered["body"]["findings"] = json!({"counts": {"blocking": 0}, "items": []});
    tampered["digest"] = json!(sha256_hex(canonical(&tampered["body"]).unwrap().as_bytes()));
    let stranger = rita_gate::Signer::from_seed([9; 32]).seal(&clean(HEAD)).unwrap();
    let other_pr = seal(&Body { subject: Subject { pr: Some(2), ..clean(HEAD).subject }, ..clean(HEAD) });
    let fx = Fx::new(vec![tampered, stranger, other_pr, json!({"v": 1})]);
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::ReviewIncomplete, "review");
    assert_eq!(o.evidence.rejected_receipts.len(), 4, "{:?}", o.evidence.rejected_receipts);
    assert!(o.evidence.rejected_receipts[0].contains("signature"));
    assert!(o.evidence.rejected_receipts[1].contains("not trusted"));
    assert!(o.evidence.rejected_receipts[2].contains("acme/app #2"));
    assert_eq!((fx.count("set_status"), fx.count("merge")), (0, 0));

    // With a valid clean receipt beside them the gate proceeds, and still reports the rejects.
    fx.receipts.push(seal(&clean(HEAD)));
    let o = fx.run(Action::Check);
    assert_exit(&o, Exit::Ok, "final-review-evidence");
    assert_eq!(o.evidence.rejected_receipts.len(), 4);
}

#[test]
fn blocking_wins_over_clean_until_it_is_refuted() {
    let b = seal_at(&blocking(HEAD, &["h1"]), T0);
    let fx = Fx::new(vec![seal_at(&clean(HEAD), T0 + 20_000), b.clone(), seal_at(&clean(HEAD), T0 + 30_000)]);
    assert_exit(&fx.run(Action::Check), Exit::Blocking, "review");

    // The author posts a rebuttal; a re-review that follows the blocking verdict refutes the finding.
    let rebuttal = fx
        .forge
        .seed_comment(REPO, 1, "author", "Review finding refuted: src/pay.py -- clamped by the caller")
        .unwrap();
    let parent = rita_gate::authenticate(&b, &keys()).unwrap().digest;
    let mut answer = clean(HEAD);
    answer.findings.items = vec![item("h1", FindingOutcome::Refuted)];
    answer.parent = Some(parent.clone());
    fx.receipts.push(seal_at(&answer, rebuttal.created_ms + 60_000));
    assert_exit(&fx.run(Action::Check), Exit::Ok, "final-review-evidence");

    // Seeded red: the same re-review with no rebuttal comment on the pull request does not clear it.
    let fx = Fx::new(vec![b]);
    fx.receipts.push(seal_at(&answer, T0 + 60_000));
    assert_exit(&fx.run(Action::Check), Exit::Blocking, "review");
}

/// Seeded red: a receipt from the review plugin's fake model is refused by the gate, however
/// good its signature. Only the test-only setting lets it count.
#[test]
fn a_fake_engine_receipt_does_not_open_the_gate() {
    let mut fake = clean(HEAD);
    fake.reviewer.engine = "fake".into();
    let fx = Fx::new(vec![seal(&fake)]);
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::ReviewIncomplete, "review");
    assert!(o.evidence.rejected_receipts[0].contains("fake test model"), "{:?}", o.evidence.rejected_receipts);
    assert_eq!((fx.count("set_status"), fx.count("merge")), (0, 0));

    let allowing = keys().allowing_fake_engine();
    let gate = Gate {
        forge: &*fx.forge,
        keys: &allowing,
        receipts: &fx.receipts,
        clock: &fx.clock,
        reviewer: None,
        cfg: fx.cfg.clone(),
    };
    assert_eq!(gate.run(&fx.request(Action::Check)).exit(), Exit::Ok);
}

/// Seeded red: a clean verdict from a review below the profile's minimum tier is not a pass.
/// `hotfix` counts only when the profile lists it. A blocking verdict of any tier still blocks.
#[test]
fn a_review_below_the_minimum_tier_does_not_open_the_gate() {
    let tiered = |tier: &str| seal(&Body { tier: tier.into(), ..clean(HEAD) });
    let run = |receipt: Value, edit: &dyn Fn(&mut Config)| {
        let mut fx = Fx::new(vec![receipt]);
        edit(&mut fx.cfg);
        let o = fx.run(MERGE);
        (o.exit(), o.evidence.rejected_receipts.clone(), fx.count("set_status") + fx.count("merge"))
    };
    let (exit, rejected, writes) = run(tiered("quick"), &|_| {});
    assert_eq!((exit, writes), (Exit::ReviewIncomplete, 0));
    assert!(rejected[0].contains("below the minimum \"full\""), "{rejected:?}");
    assert_eq!(run(tiered("full"), &|_| {}).0, Exit::Ok);
    assert_eq!(run(tiered("quick"), &|c| c.min_review_tier = "quick".into()).0, Exit::Ok);

    let (exit, rejected, _) = run(tiered("hotfix"), &|c| c.min_review_tier = "quick".into());
    assert_eq!(exit, Exit::ReviewIncomplete);
    assert!(rejected[0].contains("extra_review_tiers"), "{rejected:?}");
    assert_eq!(run(tiered("hotfix"), &|c| c.extra_review_tiers = vec!["hotfix".into()]).0, Exit::Ok);

    let quick_blocking = seal(&Body { tier: "quick".into(), ..blocking(HEAD, &["f1"]) });
    assert_eq!(run(quick_blocking, &|_| {}).0, Exit::Blocking);
}

/// Seeded red: the comment listing breaks on a later page. The gate cannot see rebuttals, so it
/// cannot decide.
#[test]
fn unreadable_review_evidence_fails_closed() {
    let fx = Fx::clean();
    fx.forge.script(Fault::on("comments", Effect::Fail { kind: ErrorKind::Partial, message: "page 2 failed".into() }));
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::ReviewIncomplete, "review");
    assert_eq!(fx.count("merge"), 0);

    let fx = Fx::clean();
    fx.forge.script(Fault::on("diff", Effect::Fail { kind: ErrorKind::Http, message: "500".into() }));
    assert_exit(&fx.run(MERGE), Exit::ReviewIncomplete, "review");
}

/// Seeded red: the forge answers 403, then 500, to the status POST. A clean verdict that cannot
/// be published does not merge.
#[test]
fn a_status_that_cannot_be_published_stops_the_gate() {
    for (kind, verdict) in
        [(ErrorKind::Denied, clean(HEAD)), (ErrorKind::Http, clean(HEAD)), (ErrorKind::Denied, blocking(HEAD, &["h1"]))]
    {
        let fx = Fx::new(vec![seal(&verdict)]);
        fx.forge.script(Fault::on("set_status", Effect::Fail { kind, message: "refused".into() }));
        let o = fx.run(MERGE);
        assert_exit(&o, Exit::CannotPublish, "review");
        assert!(o.evidence.status_published.is_none());
        assert_eq!(fx.count("merge"), 0);
        assert!(fx.statuses(HEAD).is_empty());
    }
}

struct Scripted {
    runs: RefCell<Vec<ReviewRun>>,
    calls: RefCell<Vec<u32>>,
}

impl Scripted {
    fn new(runs: Vec<(i32, Option<Value>)>) -> Scripted {
        Scripted {
            runs: RefCell::new(
                runs.into_iter().map(|(rc, receipt)| ReviewRun { rc, receipt, note: String::new() }).collect(),
            ),
            calls: RefCell::default(),
        }
    }
}

impl Reviewer for Scripted {
    fn review(&self, _repo: &Repo, pr: &Pr, attempt: u32) -> ReviewRun {
        assert_eq!(pr.head_sha, HEAD);
        self.calls.borrow_mut().push(attempt);
        self.runs.borrow_mut().remove(0)
    }
}

#[test]
fn the_reviewer_is_run_only_when_no_verdict_can_be_reused() {
    // Reuse: a verdict for this head and diff exists.
    let fx = Fx::clean();
    let reviewer = Scripted::new(vec![]);
    assert_exit(&fx.run_with(&fx.request(Action::Check), Some(&reviewer)), Exit::Ok, "final-review-evidence");
    assert!(reviewer.calls.borrow().is_empty());
    // A reused blocking verdict still blocks, and its status is republished on the head.
    let fx = Fx::new(vec![seal(&blocking(HEAD, &["h1"]))]);
    assert_exit(&fx.run_with(&fx.request(Action::Status), Some(&reviewer)), Exit::Blocking, "review");
    assert_eq!(fx.statuses(HEAD)[0].1, CheckState::Failure);

    // Re-review: the recorded verdict is for another head.
    let fx = Fx::new(vec![seal(&clean(HEAD2))]);
    let reviewer = Scripted::new(vec![(0, Some(seal(&clean(HEAD))))]);
    assert_exit(&fx.run_with(&fx.request(MERGE), Some(&reviewer)), Exit::Ok, "merge-verification");
    assert_eq!(*reviewer.calls.borrow(), [1]);
}

#[test]
fn reviewer_results_follow_the_action_table() {
    let run = |runs: Vec<(i32, Option<Value>)>| {
        let fx = Fx::new(vec![]);
        let reviewer = Scripted::new(runs);
        let o = fx.run_with(&fx.request(MERGE), Some(&reviewer));
        let calls = reviewer.calls.borrow().len();
        (o, calls, fx.count("merge"))
    };
    // Transient failure, then clean: retried once.
    let (o, calls, merges) = run(vec![(3, None), (0, Some(seal(&clean(HEAD))))]);
    assert_exit(&o, Exit::Ok, "merge-verification");
    assert_eq!((calls, merges), (2, 1));
    // Transient twice: cannot complete.
    let (o, calls, merges) = run(vec![(3, None), (3, None)]);
    assert_exit(&o, Exit::ReviewIncomplete, "review");
    assert_eq!((calls, merges), (2, 0));
    // Truncated: never retried.
    let (o, calls, _) = run(vec![(4, None)]);
    assert_exit(&o, Exit::ReviewIncomplete, "review");
    assert_eq!(calls, 1);
    // No slot: deferred, its own exit code.
    let (o, calls, merges) = run(vec![(12, None)]);
    assert_exit(&o, Exit::ReviewDeferred, "review");
    assert_eq!((calls, merges), (1, 0));
    // Blocking.
    let (o, _, merges) = run(vec![(10, Some(seal(&blocking(HEAD, &["h1"]))))]);
    assert_exit(&o, Exit::Blocking, "review");
    assert_eq!(merges, 0);
    // Seeded red: "clean" with no receipt, and "clean" with a receipt for another head, are claims.
    let (o, _, merges) = run(vec![(0, None)]);
    assert_exit(&o, Exit::ReviewIncomplete, "review");
    assert_eq!(merges, 0);
    let (o, _, merges) = run(vec![(0, Some(seal(&clean(HEAD2))))]);
    assert_exit(&o, Exit::ReviewIncomplete, "review");
    assert_eq!(merges, 0);
    // Seeded red: exit 0 with a blocking receipt is judged by the receipt, not the exit code.
    let (o, _, merges) = run(vec![(0, Some(seal(&blocking(HEAD, &["h1"]))))]);
    assert_exit(&o, Exit::Blocking, "review");
    assert_eq!(merges, 0);
}

// ---- no-merge: 0 ----

#[test]
fn no_merge_stops_after_a_clean_review_and_leaves_the_pull_request_open() {
    let fx = Fx::clean();
    let o = fx.run(Action::Merge { no_merge: true });
    assert_exit(&o, Exit::Ok, "no-merge");
    assert!(o.steps.contains(&"lock"));
    assert_eq!(fx.count("merge"), 0);
    assert!(!fx.pr().merged);
    assert_eq!(fx.statuses(HEAD)[0].1, CheckState::Success);
    // Failing: a blocking verdict is not "reviewed clean".
    let fx = Fx::new(vec![seal(&blocking(HEAD, &["h1"]))]);
    assert_exit(&fx.run(Action::Merge { no_merge: true }), Exit::Blocking, "review");
}

// ---- ci: 1, 2, 3 ----

fn with_ci(fx: &Fx, states: &[(&str, StatusState)]) {
    fx.forge.set_ci_config(REPO, true).unwrap();
    for (context, state) in states {
        fx.forge.seed_status(REPO, HEAD, context, *state).unwrap();
    }
}

#[test]
fn ci_passes_fails_and_is_absent() {
    // Green.
    let fx = Fx::clean();
    with_ci(&fx, &[("build", StatusState::Success), ("lint (advisory)", StatusState::Failure)]);
    assert_exit(&fx.run(MERGE), Exit::Ok, "merge-verification");
    // Failed: exit 1, nothing merged.
    let fx = Fx::clean();
    with_ci(&fx, &[("build", StatusState::Failure)]);
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::CiFailed, "ci");
    assert!(o.reasons[0].contains("build"));
    assert_eq!(fx.count("merge"), 0);
    // A repository with no CI at all merges without waiting (the fixture's default), but one
    // with workflow files and no status yet waits.
    let fx = Fx::clean();
    fx.forge.set_ci_config(REPO, true).unwrap();
    assert_exit(&fx.run(Action::Check), Exit::CiTimeout, "ci");
}

#[test]
fn pending_ci_is_polled_until_the_deadline() {
    let mut fx = Fx::clean();
    fx.cfg.ci_timeout_s = 60;
    fx.cfg.ci_poll_s = 10;
    with_ci(&fx, &[("build", StatusState::Pending)]);
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::CiTimeout, "ci");
    assert_eq!(fx.clock.sleeps.get(), 6, "one poll every 10 s for 60 s");
    assert_eq!(fx.count("merge"), 0);
    // A check does not wait.
    let fx = Fx::clean();
    with_ci(&fx, &[("build", StatusState::Pending)]);
    assert_exit(&fx.run(Action::Check), Exit::CiTimeout, "ci");
    assert_eq!(fx.clock.sleeps.get(), 0);
}

#[test]
fn ci_that_finishes_during_the_poll_lets_the_merge_through() {
    let fx = Fx::clean();
    with_ci(&fx, &[("build", StatusState::Pending)]);
    // The CI system reports on the second poll. The step runs inside the gate's sleep.
    let forge = fx.forge.clone();
    fx.clock.on_sleep.borrow_mut().push(Box::new(|| {}));
    fx.clock
        .on_sleep
        .borrow_mut()
        .push(Box::new(move || forge.seed_status(REPO, HEAD, "build", StatusState::Success).unwrap()));
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::Ok, "merge-verification");
    assert_eq!(fx.clock.sleeps.get(), 2);
}

/// Seeded red: branch protection requires a context nobody posts. That is pending forever, not a pass.
#[test]
fn a_required_context_that_never_posts_times_out() {
    let mut fx = Fx::clean();
    fx.cfg.ci_timeout_s = 20;
    fx.forge.require(REPO, "main", &["build", "never"]).unwrap();
    with_ci(&fx, &[("build", StatusState::Success)]);
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::CiTimeout, "ci");
    assert!(o.reasons[0].contains("never"));
    assert_eq!(fx.count("merge"), 0);
    // Passing: once it posts, the merge goes through.
    fx.forge.seed_status(REPO, HEAD, "never", StatusState::Success).unwrap();
    assert_exit(&fx.run(MERGE), Exit::Ok, "merge-verification");
}

#[test]
fn the_gates_own_required_context_is_satisfied_by_the_status_it_publishes() {
    let fx = Fx::clean();
    fx.forge.require(REPO, "main", &["rita/review"]).unwrap();
    assert_exit(&fx.run(MERGE), Exit::Ok, "merge-verification");
    // Seeded red: a check publishes nothing, so the required context is still missing.
    let fx = Fx::clean();
    fx.forge.require(REPO, "main", &["rita/review"]).unwrap();
    assert_exit(&fx.run(Action::Check), Exit::CiTimeout, "ci");
}

#[test]
fn unreadable_ci_evidence_is_not_a_pass() {
    let fx = Fx::clean();
    with_ci(&fx, &[("build", StatusState::Success)]);
    fx.forge.script(Fault::on("statuses", Effect::Fail { kind: ErrorKind::Partial, message: "page 2 failed".into() }));
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::NoPr, "ci");
    assert_eq!(fx.count("merge"), 0);
}

// ---- head-stability: 9 ----

/// Seeded red: someone pushes between the review and the merge.
#[test]
fn a_head_that_moves_during_the_run_stops_the_merge() {
    let fx = Fx::clean();
    fx.forge.script(
        Fault::on("pr", Effect::MoveHead { repo: REPO.into(), branch: "feature".into(), sha: HEAD2.into() }).after(1),
    );
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::HeadMoved, "head-stability");
    assert!(o.reasons[0].contains(HEAD2));
    assert_eq!(fx.count("merge"), 0);
    assert!(!fx.pr().merged);
    // The status went on the commit that was reviewed, not on the new head.
    assert!(fx.statuses(HEAD2).is_empty());
    // The same for a check: the answer was about a head that is gone.
    let fx = Fx::clean();
    fx.forge.script(
        Fault::on("pr", Effect::MoveHead { repo: REPO.into(), branch: "feature".into(), sha: HEAD2.into() }).after(1),
    );
    assert_exit(&fx.run(Action::Check), Exit::HeadMoved, "head-stability");
}

/// Seeded red: the push lands in the last gap, between the final look and the merge call. The
/// merge is pinned, so the forge refuses it.
#[test]
fn a_head_that_moves_just_before_the_merge_call_is_caught_by_the_pin() {
    let fx = Fx::clean();
    fx.forge.script(Fault::on(
        "merge",
        Effect::MoveHead { repo: REPO.into(), branch: "feature".into(), sha: HEAD2.into() },
    ));
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::HeadMoved, "merge-api");
    assert!(!fx.pr().merged);
}

// ---- final-review-evidence: 6 ----

/// Seeded red: a second reviewer records a blocking verdict for the same head while the gate is
/// waiting for CI.
#[test]
fn a_blocking_verdict_recorded_mid_run_stops_the_merge() {
    let fx = Fx::clean();
    with_ci(&fx, &[("build", StatusState::Pending)]);
    let receipts = fx.receipts.clone();
    let forge = fx.forge.clone();
    fx.clock.on_sleep.borrow_mut().push(Box::new(move || {
        receipts.push(seal_at(&blocking(HEAD, &["late"]), T0 + 90_000));
        forge.seed_status(REPO, HEAD, "build", StatusState::Success).unwrap();
    }));
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::Blocking, "final-review-evidence");
    assert_eq!(fx.count("merge"), 0);
    // The status on the head now says failure: the newest word for the context.
    let newest = rita_forge::newest_per_context(&fx.forge.statuses(&repo(), HEAD).unwrap());
    assert_eq!(newest.iter().find(|c| c.context == "rita/review").unwrap().state, CheckState::Failure);
}

// ---- merge-api, merge-verification: 4 ----

#[test]
fn a_merge_that_is_refused_or_does_not_land_is_a_failure() {
    for kind in [ErrorKind::NotLanded, ErrorKind::Refused, ErrorKind::Http] {
        let fx = Fx::clean();
        fx.forge.script(Fault::on("merge", Effect::Fail { kind, message: "no".into() }));
        let o = fx.run(MERGE);
        assert_exit(&o, Exit::MergeFailed, "merge-api");
        assert!(!o.evidence.merged && !fx.pr().merged);
    }
    // Passing: the forge says "already merged" and the source confirms it.
    let fx = Fx::clean();
    fx.forge.script(Fault::on("merge", Effect::MarkMerged { repo: REPO.into(), pr: 1 }));
    assert_exit(&fx.run(MERGE), Exit::Ok, "merge-verification");
}

// ---- shadow ----

#[test]
fn shadow_mode_decides_and_changes_nothing() {
    let mut fx = Fx::clean();
    fx.cfg.mode = Mode::Shadow;
    let o = fx.run(MERGE);
    assert_exit(&o, Exit::Ok, "merge-payload");
    assert!(o.shadow && o.reasons[0].starts_with("shadow:"));
    let mut fx = Fx::new(vec![seal(&blocking(HEAD, &["h1"]))]);
    fx.cfg.mode = Mode::Shadow;
    assert_exit(&fx.run(MERGE), Exit::Blocking, "review");
    let mut empty = Fx::clean();
    empty.cfg.mode = Mode::Shadow;
    empty.forge.push(REPO, "feature", HEAD, "", &[]).unwrap();
    assert_exit(&empty.run(MERGE), Exit::EmptyDiff, "empty-diff");
    for fx in [&fx, &empty] {
        for write in ["set_status", "merge", "edit_pr"] {
            assert_eq!(fx.count(write), 0, "{write}");
        }
    }
}

// ---- the contract ----

/// The README's exit code table and the code agree, so callers can program against the numbers.
#[test]
fn every_exit_code_is_documented() {
    let readme = include_str!("../../README.md");
    for (i, exit) in Exit::ALL.iter().enumerate() {
        assert_eq!(exit.code() as usize, i);
        assert!(readme.contains(&format!("| `{i}` |")), "exit code {i} is not in the README table");
    }
    assert!(!readme.contains("| `13` |"));
}

#[test]
fn a_second_pull_request_is_judged_on_its_own_receipts() {
    let fx = Fx::clean();
    fx.forge.seed_pr(REPO, SeedPr::new("other", HEAD2).with_diff(DIFF, &["src/pay.py"])).unwrap();
    // The clean receipt is for pull request 1; pull request 2 has none.
    let o = fx.run_with(&Request { pr: Some(2), ..fx.request(MERGE) }, None);
    assert_exit(&o, Exit::ReviewIncomplete, "review");
}
