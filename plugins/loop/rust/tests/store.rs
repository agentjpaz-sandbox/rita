//! The storage trait's two implementations, the claim rule, and the runner's four states over
//! real processes.

mod common;

use common::tmp;
use rita_loop::claim::{decide, ClaimError, Lease};
use rita_loop::ledger::{JsonFileStore, MemoryStore, Row, Storage, StoreError};
use rita_loop::machine::{CheckState, Counters, Stage};
use rita_loop::runner::*;

fn row(run: &str, seq: u64) -> Row {
    Row {
        v: 1,
        kind: "loop.stage".into(),
        loop_name: "dev-loop".into(),
        run: run.into(),
        subject: "S".into(),
        seq,
        fire: seq as u32,
        stage: Stage::Understand,
        attempt: 1,
        result: None,
        reason: String::new(),
        evidence: None,
        ground_truth: None,
        claim_unverified: false,
        worker: None,
        tree_sha: String::new(),
        head_sha: String::new(),
        base_sha: String::new(),
        next_stage: Stage::Spec,
        counters: Counters::default(),
        outcome: None,
        pr: None,
        review_receipt: None,
        config: None,
        ts: "2026-01-01T00:00:00Z".into(),
    }
}

fn exercise(store: &mut dyn Storage) {
    store.append(&row("a", 0)).unwrap();
    store.append(&row("b", 0)).unwrap();
    store.append(&row("a", 1)).unwrap();
    // A second writer with a stale view, or a replay, is refused.
    assert_eq!(store.append(&row("a", 1)), Err(StoreError::OutOfSequence { run: "a".into(), expected: 2, got: 1 }));
    assert_eq!(store.append(&row("a", 5)), Err(StoreError::OutOfSequence { run: "a".into(), expected: 2, got: 5 }));
    assert_eq!(store.rows("a").unwrap().len(), 2);
    assert_eq!(store.head("a").unwrap().unwrap().seq, 1);
    assert!(store.head("zzz").unwrap().is_none());

    let lease = store.claim("k", "one", 100, 50).unwrap();
    assert_eq!(lease.expires_at, 150);
    assert_eq!(
        store.claim("k", "two", 149, 50),
        Err(ClaimError::AlreadyRunning { owner: "one".into(), expires_at: 150 })
    );
    // The holder may renew; another key is independent.
    assert_eq!(store.claim("k", "one", 120, 50).unwrap().expires_at, 170);
    assert!(store.claim("other", "two", 120, 50).is_ok());
    // Only the holder can release.
    assert!(!store.release("k", "two").unwrap());
    assert!(store.claim("k", "two", 121, 50).is_err());
    assert!(store.release("k", "one").unwrap());
    assert!(store.claim("k", "two", 121, 50).is_ok());
    // An expired lease is taken over.
    assert_eq!(store.claim("k", "three", 171, 10).unwrap().owner, "three");
}

#[test]
fn memory_store_contract() {
    exercise(&mut MemoryStore::default());
}

#[test]
fn json_file_store_contract_and_persistence() {
    let dir = tmp("store");
    exercise(&mut JsonFileStore::open(&dir).unwrap());
    // A second handle on the same directory sees the same ledger and the same leases.
    let mut again = JsonFileStore::open(&dir).unwrap();
    assert_eq!(again.all().unwrap().len(), 3);
    assert!(matches!(again.claim("k", "four", 175, 10), Err(ClaimError::AlreadyRunning { .. })));
    let text = std::fs::read_to_string(dir.join("ledger.jsonl")).unwrap();
    assert!(text.lines().next().unwrap().contains("\"loop\":\"dev-loop\""));
}

#[test]
fn claim_rule() {
    let live = Lease { key: "k".into(), owner: "a".into(), expires_at: 10 };
    assert!(decide(Some(&live), "k", "b", 9, 5).is_err());
    assert!(decide(Some(&live), "k", "b", 10, 5).is_ok(), "a lease is dead at its expiry");
    assert!(decide(None, "k", "b", 0, 5).is_ok());
    for (key, owner, ttl) in [("", "b", 5), (" k", "b", 5), ("k", "", 5), ("k", "b", 0)] {
        assert!(matches!(decide(None, key, owner, 0, ttl), Err(ClaimError::Invalid(_))));
    }
}

fn argv(parts: &[&str]) -> Vec<String> {
    parts.iter().map(|s| s.to_string()).collect()
}

#[test]
fn worktree_runner_reports_the_observed_exit() {
    let dir = tmp("runner");
    let mut r = WorktreeRunner;
    let limits = Limits { timeout_secs: 20, tail_lines: 2 };

    let ok = r.run(&dir, &argv(&["sh", "-c", "echo one; echo two; echo three"]), &limits);
    assert_eq!((ok.state, ok.exit_code), (CheckState::Clean, Some(0)));
    assert_eq!(ok.output_tail, "two\nthree");
    assert_eq!(ok.output_sha256, sha256_hex(b"one\ntwo\nthree\n"));

    // Printing "PASS" while exiting 3 is a failure.
    let lied = r.run(&dir, &argv(&["sh", "-c", "echo 'ALL TESTS PASS'; exit 3"]), &limits);
    assert_eq!((lied.state, lied.exit_code), (CheckState::Failed, Some(3)));

    let killed = r.run(&dir, &argv(&["sh", "-c", "kill -TERM $$"]), &limits);
    assert_eq!((killed.state, killed.exit_code), (CheckState::Failed, Some(128 + 15)));

    let missing = r.run(&dir, &argv(&["rita-no-such-program"]), &limits);
    assert_eq!((missing.state, missing.exit_code), (CheckState::Errored, Some(EXIT_SETUP)));

    let no_dir = r.run(&dir.join("absent"), &argv(&["true"]), &limits);
    assert_eq!((no_dir.state, no_dir.exit_code), (CheckState::Errored, Some(EXIT_SETUP)));

    for bad in [argv(&[]), argv(&["-rf"]), argv(&[""])] {
        let o = r.run(&dir, &bad, &limits);
        assert_eq!((o.state, o.exit_code), (CheckState::Errored, Some(EXIT_SETUP)), "{bad:?}");
    }
}

#[test]
fn worktree_runner_times_out_as_errored_124() {
    let dir = tmp("timeout");
    let started = std::time::Instant::now();
    let o = WorktreeRunner.run(
        &dir,
        &argv(&["sh", "-c", "echo started; sleep 30"]),
        &Limits { timeout_secs: 1, tail_lines: 5 },
    );
    assert_eq!((o.state, o.exit_code), (CheckState::Errored, Some(EXIT_TIMEOUT)));
    assert_eq!(o.output_tail, "started");
    assert!(started.elapsed().as_secs() < 10);
}

#[test]
fn run_check_applies_skip_detect_and_no_command_rules() {
    let dir = tmp("check");
    let limits = Limits::default();
    let mut fake = FakeRunner::with([FakeExit::Exit(0)]);

    let skipped = run_check(
        &mut fake,
        &dir,
        &VerifySpec { command: argv(&["make", "ci"]), skip_reason: Some("why".into()) },
        &limits,
    );
    assert_eq!((skipped.state, skipped.exit_code), (CheckState::Skipped, None));
    let none = run_check(&mut fake, &dir, &VerifySpec::default(), &limits);
    assert_eq!((none.state, none.exit_code), (CheckState::Errored, Some(EXIT_SETUP)));
    assert!(fake.calls.is_empty(), "neither a skip nor a missing command reaches the runner");

    std::fs::write(dir.join("Makefile"), "ci:\n\ttrue\n").unwrap();
    let detected = run_check(&mut fake, &dir, &VerifySpec::default(), &limits);
    assert_eq!(detected.state, CheckState::Clean);
    assert_eq!(fake.calls, vec![argv(&["make", "ci"])]);
    // The fake never invents a result.
    assert_eq!(fake.run(&dir, &argv(&["x"]), &limits).state, CheckState::Errored);
}

#[test]
fn container_argv_is_locked_down() {
    let c = ContainerRunner { runtime: "podman".into(), image: "ci:1".into() };
    let a = c.container_argv(std::path::Path::new("/w"), &argv(&["make", "ci"]));
    for flag in ["--network=none", "--cap-drop=ALL", "--pull=never", "--security-opt=no-new-privileges", "--rm"] {
        assert!(a.contains(&flag.to_string()), "{flag}");
    }
    assert_eq!(&a[a.len() - 4..], &argv(&["--entrypoint", "make", "ci:1", "ci"])[..]);
    let mut bad = ContainerRunner { runtime: "podman".into(), image: "--privileged".into() };
    assert_eq!(bad.run(std::path::Path::new("/"), &argv(&["true"]), &Limits::default()).state, CheckState::Errored);
}
