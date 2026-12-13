//! The plugin's actions through the SDK, against a fake forge kept in a file.

mod common;

use common::*;
use rita_forge::fake::SeedPr;
use rita_forge::{CheckState, FakeForge, Forge};
use rita_gate::shim::plugin;
use rita_sdk::{MockApi, Plugin};
use serde_json::{json, Value};

struct Fx {
    dir: std::path::PathBuf,
    api: MockApi,
}

fn fx(name: &str, extra: &[(&str, Value)]) -> Fx {
    let dir = std::env::temp_dir().join(format!("rita-gate-shim-{}-{name}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(dir.join("locks")).unwrap();
    let state = dir.join("forge.json");
    FakeForge::at(&state)
        .unwrap()
        .seed_pr(REPO, SeedPr::new("feature", HEAD).with_diff(DIFF, &["src/pay.py"]))
        .unwrap();
    let mut config = vec![
        ("kind", json!("fake")),
        ("fake_state", json!(state.to_str().unwrap())),
        ("lock_dir", json!(dir.join("locks").to_str().unwrap())),
        ("trusted_keys", json!({signer().key_id(): signer().public_key()})),
    ];
    config.extend(extra.iter().cloned());
    Fx { dir, api: MockApi::with_config(&config) }
}

impl Fx {
    fn forge(&self) -> FakeForge {
        FakeForge::at(&self.dir.join("forge.json")).unwrap()
    }
}

impl Drop for Fx {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

#[test]
fn evaluate_publishes_the_verdict_and_check_does_not() {
    let f = fx("evaluate", &[]);
    let args = json!({"repo": REPO, "pr": 1, "receipts": [seal(&clean(HEAD))]});
    let o = plugin().invoke("check", &args, &f.api).unwrap();
    assert_eq!((o["decision"].as_str(), o["exit"].as_u64()), (Some("allow"), Some(0)));
    assert!(f.forge().statuses(&repo(), HEAD).unwrap().is_empty());

    let o = plugin().invoke("evaluate", &args, &f.api).unwrap();
    assert_eq!(o["evidence"]["status_published"], "success: no blocking findings (1 advisory)");
    let statuses = f.forge().statuses(&repo(), HEAD).unwrap();
    assert_eq!((statuses[0].context.as_str(), statuses[0].state), ("rita/review", CheckState::Success));

    // Seeded red: a blocking receipt denies with exit 6; no receipt denies with exit 8.
    let blocked = plugin()
        .invoke("evaluate", &json!({"repo": REPO, "pr": 1, "receipts": [seal(&blocking(HEAD, &["f1"]))]}), &f.api)
        .unwrap();
    assert_eq!((blocked["decision"].as_str(), blocked["exit"].as_u64()), (Some("deny"), Some(6)));
    let none = plugin().invoke("check", &json!({"repo": REPO, "pr": 1}), &f.api).unwrap();
    assert_eq!(none["exit"], 8);
}

#[test]
fn merge_reads_receipts_from_a_directory_and_merges() {
    let f = fx("merge", &[]);
    let receipts = f.dir.join("receipts");
    std::fs::create_dir_all(&receipts).unwrap();
    std::fs::write(receipts.join("r1.json"), seal(&clean(HEAD)).to_string()).unwrap();
    let api = {
        let mut api = MockApi::with_config(&[("receipts_dir", json!(receipts.to_str().unwrap()))]);
        api.config.extend(f.api.config.clone());
        api
    };
    let o = plugin().invoke("merge", &json!({"repo": REPO, "pr": 1, "actor": "operator"}), &api).unwrap();
    assert_eq!((o["exit"].as_u64(), o["evidence"]["merged"].as_bool()), (Some(0), Some(true)), "{o}");
    assert!(f.forge().pr(&repo(), 1).unwrap().merged);

    // Seeded red: a receipt file that cannot be read stops the gate; it is not skipped.
    let g = fx("merge-bad", &[("receipts_dir", json!(receipts.to_str().unwrap()))]);
    std::fs::write(receipts.join("r2.json"), "{not json").unwrap();
    let o = plugin().invoke("merge", &json!({"repo": REPO, "pr": 1}), &g.api).unwrap();
    assert_eq!(o["exit"], 8);
    assert!(!g.forge().pr(&repo(), 1).unwrap().merged);
}

#[test]
fn shadow_mode_and_bad_config() {
    let f = fx("shadow", &[("mode", json!("shadow"))]);
    let o =
        plugin().invoke("evaluate", &json!({"repo": REPO, "pr": 1, "receipts": [seal(&clean(HEAD))]}), &f.api).unwrap();
    assert_eq!((o["exit"].as_u64(), o["shadow"].as_bool()), (Some(0), Some(true)));
    assert!(f.forge().statuses(&repo(), HEAD).unwrap().is_empty());

    let bad = fx("badmode", &[("mode", json!("off"))]);
    assert_eq!(plugin().invoke("check", &json!({"repo": REPO, "pr": 1}), &bad.api).unwrap_err().code, "config");
    assert_eq!(
        plugin().invoke("check", &json!({"repo": REPO, "pr": 1}), &MockApi::default()).unwrap_err().code,
        "config"
    );
}

#[test]
fn verify_receipt_reports_why() {
    let f = fx("verify", &[]);
    let receipt = seal(&clean(HEAD));
    let ok = plugin().invoke("verify_receipt", &json!({"receipt": receipt, "head_sha": HEAD}), &f.api).unwrap();
    assert_eq!((ok["valid"].as_bool(), ok["verdict"].as_str()), (Some(true), Some("clean")));
    // Seeded red: another head; a fake-engine receipt; a tampered one.
    let stale = plugin().invoke("verify_receipt", &json!({"receipt": receipt, "head_sha": HEAD2}), &f.api).unwrap();
    assert_eq!((stale["valid"].as_bool(), stale["reject"]["code"].as_str()), (Some(false), Some("wrong_head")));
    let mut fake = clean(HEAD);
    fake.reviewer.engine = "fake".into();
    let refused = plugin().invoke("verify_receipt", &json!({"receipt": seal(&fake)}), &f.api).unwrap();
    assert_eq!(refused["reject"]["code"], "fake_engine");
    let allowed = fx("verify-fake", &[("allow_fake_engine", json!(true))]);
    assert_eq!(
        plugin().invoke("verify_receipt", &json!({"receipt": seal(&fake)}), &allowed.api).unwrap()["valid"],
        true
    );
    let mut tampered = receipt.clone();
    tampered["body"]["verdict"] = json!("blocking");
    assert_eq!(
        plugin().invoke("verify_receipt", &json!({"receipt": tampered}), &f.api).unwrap()["reject"]["code"],
        "bad_digest"
    );
}

// ---- A reviewer wired in: the review plugin, through `rita plugin invoke` ----

/// The public half of the review plugin's test key (RFC 8032 section 7.1 TEST 3).
const REVIEW_KEY: &str = "/FHNjmIYoaONpH7QAjDwWAgW7RO6MwOsXeuRFUiQgCU=";

fn review_fixture(name: &str) -> String {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../review");
    std::fs::read_to_string(root.join("tests/fixtures").join(name)).unwrap()
}

/// `fake_rita.py` stands in for `rita`: it runs the review plugin's own `run` with its fake engine
/// and signs with the test key. Pull request 2 changes `shop/cart.py` with the review fixture `patch`.
fn wired(name: &str, mode: &str, patch: &str, extra: &[(&str, Value)]) -> Fx {
    let review = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../review").canonicalize().unwrap();
    let dir = std::env::temp_dir().join(format!("rita-gate-shim-{}-{name}", std::process::id()));
    let rita = json!(["python3", review.join("tests/fake_rita.py"), review, mode, dir.join("rita.log"),]);
    let mut config = vec![
        ("reviewer", json!("review")),
        ("rita_command", rita),
        ("trusted_keys", json!([REVIEW_KEY])),
        ("allow_fake_engine", json!(true)),
    ];
    config.extend(extra.iter().cloned());
    let f = fx(name, &config);
    f.forge().seed_pr(REPO, SeedPr::new("fix", HEAD2).with_diff(&review_fixture(patch), &["src/pay.py"])).unwrap();
    f
}

fn calls(f: &Fx) -> Vec<Value> {
    std::fs::read_to_string(f.dir.join("rita.log"))
        .unwrap_or_default()
        .lines()
        .map(|l| serde_json::from_str(l).unwrap())
        .collect()
}

#[test]
fn with_a_reviewer_wired_a_head_with_no_verdict_is_reviewed_and_judged() {
    let f = wired("reviewer-clean", "ok", "clean.patch", &[]);
    let o = plugin().invoke("evaluate", &json!({"repo": REPO, "pr": 2, "session": "author-7"}), &f.api).unwrap();
    assert_eq!((o["decision"].as_str(), o["exit"].as_u64()), (Some("allow"), Some(0)), "{o}");
    assert_eq!(o["evidence"]["verdict"], "clean");
    let statuses = f.forge().statuses(&repo(), HEAD2).unwrap();
    assert_eq!(statuses[0].state, CheckState::Success);
    // The review was asked about this pull request, its head and the forge's diff, at the gate's tier.
    let calls = calls(&f);
    assert_eq!(calls.len(), 1);
    let args = &calls[0]["args"];
    assert_eq!(
        (args["repo"].as_str(), args["pr"].as_u64(), args["head_sha"].as_str()),
        (Some(REPO), Some(2), Some(HEAD2))
    );
    assert_eq!((args["tier"].as_str(), args["author_session"].as_str()), (Some("full"), Some("author-7")));

    // A blocking review denies with exit 6 and publishes the failure.
    let g = wired("reviewer-blocking", "ok", "seeded-defect.patch", &[]);
    let o = plugin().invoke("evaluate", &json!({"repo": REPO, "pr": 2}), &g.api).unwrap();
    assert_eq!((o["decision"].as_str(), o["exit"].as_u64()), (Some("deny"), Some(6)), "{o}");
    assert_eq!(g.forge().statuses(&repo(), HEAD2).unwrap()[0].state, CheckState::Failure);
}

#[test]
fn seeded_red_the_reviewers_receipt_is_judged_like_any_other() {
    // Tampered after signing: refused, nothing published, exit 8.
    let f = wired("reviewer-tamper", "tamper", "seeded-defect.patch", &[]);
    let o = plugin().invoke("evaluate", &json!({"repo": REPO, "pr": 2}), &f.api).unwrap();
    assert_eq!(o["exit"], 8, "{o}");
    assert!(o["reasons"][0].as_str().unwrap().contains("the body was changed"), "{o}");
    assert!(f.forge().statuses(&repo(), HEAD2).unwrap().is_empty());
    // The fake engine, without the test-only setting: refused.
    let g = wired("reviewer-fake", "ok", "clean.patch", &[("allow_fake_engine", json!(false))]);
    let o = plugin().invoke("evaluate", &json!({"repo": REPO, "pr": 2}), &g.api).unwrap();
    assert_eq!(o["exit"], 8, "{o}");
    assert!(o["reasons"][0].as_str().unwrap().contains("fake test model"), "{o}");
    // The review plugin cannot be reached: exit 8, and the reason names the fix.
    let h = wired("reviewer-down", "fail", "clean.patch", &[]);
    let o = plugin().invoke("evaluate", &json!({"repo": REPO, "pr": 2}), &h.api).unwrap();
    assert_eq!(o["exit"], 8, "{o}");
    assert!(o["reasons"][0].as_str().unwrap().contains("enable the review plugin"), "{o}");
}

#[test]
fn check_never_starts_a_review_and_evaluate_reviews_once() {
    let f = wired("reviewer-check", "ok", "clean.patch", &[]);
    let o = plugin().invoke("check", &json!({"repo": REPO, "pr": 2}), &f.api).unwrap();
    assert_eq!(o["exit"], 8, "{o}");
    assert!(calls(&f).is_empty(), "check only reads");
    // evaluate runs the review once (a clean verdict is not retried).
    let o = plugin().invoke("evaluate", &json!({"repo": REPO, "pr": 2}), &f.api).unwrap();
    assert_eq!(o["exit"], 0, "{o}");
    assert_eq!(calls(&f).len(), 1);
    assert_eq!(calls(&f)[0]["plugin"], "review");
}

#[test]
fn the_receipts_dir_skips_other_pull_requests_quietly() {
    let receipts = std::env::temp_dir().join(format!("rita-gate-shim-{}-receipts-other", std::process::id()));
    let _ = std::fs::remove_dir_all(&receipts);
    std::fs::create_dir_all(&receipts).unwrap();
    let mut other = clean(HEAD);
    other.subject.pr = Some(99);
    std::fs::write(receipts.join("other.json"), seal(&other).to_string()).unwrap();
    std::fs::write(receipts.join("mine.json"), seal(&clean(HEAD)).to_string()).unwrap();
    let f = fx("dir-other", &[("receipts_dir", json!(receipts.to_str().unwrap()))]);
    let o = plugin().invoke("check", &json!({"repo": REPO, "pr": 1}), &f.api).unwrap();
    assert_eq!(o["exit"], 0, "{o}");
    assert_eq!(o["evidence"]["rejected_receipts"], json!([]), "{o}");
    // Seeded red: the same receipt for this pull request but another head is still a rejected one.
    std::fs::write(receipts.join("mine.json"), seal(&clean(HEAD2)).to_string()).unwrap();
    let o = plugin().invoke("check", &json!({"repo": REPO, "pr": 1}), &f.api).unwrap();
    assert_eq!(o["exit"], 8, "{o}");
    let _ = std::fs::remove_dir_all(&receipts);
}
