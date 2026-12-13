//! REVIEW through the real `review` plugin code with its fake engine, and the receipt checked
//! against the operator's trust store. The daemon is stood in for by
//! `plugins/review/tests/fake_rita.py`, which runs the review plugin's own `run` action and signs with the
//! published test key; everything on the loop's side is the code the plugin runs.

mod common;

use common::*;
use rita_gate::invoke::Via;
use rita_gate::receipt::Keyring;
use rita_loop::adapters::{CommandAdapters, GitProbe, ReviewReceipt, ReviewRequest, Reviewer};
use rita_loop::engine::{fire, start, status, Deps};
use rita_loop::ledger::{JsonFileStore, Row};
use rita_loop::machine::{Evidence, LoopKind, ReviewState, Stage, StepResult};
use rita_loop::review::{check_receipt, diff_of, keyring, Checked, PluginReviewer};
use rita_loop::runner::WorktreeRunner;
use serde_json::{json, Value};
use std::path::{Path, PathBuf};

/// The public half of the review plugin's test key (RFC 8032 section 7.1 TEST 3).
const TEST_KEY: &str = "/FHNjmIYoaONpH7QAjDwWAgW7RO6MwOsXeuRFUiQgCU=";
/// Some other key: the gate's scenario key.
const OTHER_KEY: &str = "6kpsY+KcUgq+9VB7Ey7F+ZVHdq6+vnuSQh7qaRRG0iw=";

fn root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../..").canonicalize().unwrap()
}

fn fake_rita(mode: &str, log: &Path) -> Vec<String> {
    let r = root();
    vec![
        "python3".into(),
        r.join("plugins/review/tests/fake_rita.py").to_string_lossy().into(),
        r.join("plugins/review").to_string_lossy().into(),
        mode.into(),
        log.to_string_lossy().into(),
    ]
}

fn trusted(key: &str, allow_fake: bool) -> Keyring {
    keyring(&json!([key]), allow_fake).unwrap().unwrap()
}

struct World {
    root: PathBuf,
    repo: PathBuf,
    store: JsonFileStore,
    model: FakeModel,
    forge: FakeForge,
    clock: TestClock,
}

impl World {
    fn new(name: &str) -> World {
        let root = tmp(name);
        let repo = fixture_repo(&root);
        World {
            store: JsonFileStore::open(root.join("state/ledger")).unwrap(),
            root,
            repo,
            model: FakeModel::new(Mode::Honest),
            forge: FakeForge::default(),
            clock: clock(),
        }
    }

    fn fire(&mut self, run: &str, reviewer: &mut dyn Reviewer) -> Row {
        let mut deps = Deps {
            store: &mut self.store,
            worker: &mut self.model,
            runner: &mut WorktreeRunner,
            probe: &mut GitProbe,
            reviewer,
            shipper: &mut self.forge,
            clock: &self.clock,
        };
        fire(&mut deps, run, "test-owner").unwrap()
    }

    /// Start a dev loop and fire it up to its REVIEW stage.
    fn run_to_review(&mut self) -> String {
        let cfg = config(&self.root, &self.repo, LoopKind::DevLoop, "TASK-R");
        let run = start(&mut self.store, &mut GitProbe, &self.clock, cfg).unwrap().run;
        let mut none = CommandAdapters { worker: vec![], reviewer: vec![], shipper: vec![], timeout_secs: 5 };
        while status(&self.store, &run).unwrap().1.stage != Stage::Review {
            self.fire(&run, &mut none);
        }
        run
    }

    fn workspace(&self, run: &str) -> PathBuf {
        self.root.join("state/workspaces").join(run)
    }

    fn plugin(&self, mode: &str, keys: Keyring) -> PluginReviewer {
        PluginReviewer {
            via: Via::Command(fake_rita(mode, &self.root.join("rita.log"))),
            plugin: "review".into(),
            keys,
            tier: "full".into(),
            timeout_secs: 120,
        }
    }

    fn calls(&self) -> Vec<Value> {
        std::fs::read_to_string(self.root.join("rita.log"))
            .unwrap_or_default()
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect()
    }
}

#[test]
fn a_clean_review_by_the_plugin_is_verified_and_the_run_ships_that_tree() {
    let mut w = World::new("review-plugin-clean");
    let run = w.run_to_review();
    let mut reviewer = w.plugin("ok", trusted(TEST_KEY, true));
    let row = w.fire(&run, &mut reviewer);
    assert_eq!(
        (row.stage, row.result, row.next_stage),
        (Stage::Review, Some(StepResult::Pass), Stage::Ship),
        "{}",
        row.reason
    );
    assert_eq!(row.evidence, Some(Evidence::Review(ReviewState::Clean)));
    // The review plugin was asked about exactly this tree, at the configured tier, with the diff in a file.
    let calls = w.calls();
    assert_eq!(calls.len(), 1);
    let args = &calls[0]["args"];
    assert_eq!(args["head_sha"].as_str(), Some(row.tree_sha.as_str()));
    assert_eq!(args["tier"], "full");
    assert_eq!(calls[0]["session"], format!("loop:{run}"));
    assert!(!Path::new(args["diff_path"].as_str().unwrap()).exists(), "the diff file is removed after the review");
    // The digest on the row is the signed receipt's.
    assert_eq!(row.review_receipt.as_deref().map(str::len), Some(64));
    let shipped = w.fire(&run, &mut reviewer);
    assert_eq!((shipped.stage, shipped.next_stage), (Stage::Ship, Stage::Done));
    assert_eq!(w.forge.requests.len(), 1);
}

#[test]
fn a_blocking_review_goes_back_with_its_findings() {
    let mut w = World::new("review-plugin-blocking");
    let run = w.run_to_review();
    // The tree under review now holds a line the fake engine's lenses flag.
    std::fs::write(w.workspace(&run).join("src/pay.py"), "discount = eval(request.args.get(\"discount\", \"0\"))\n")
        .unwrap();
    let mut reviewer = w.plugin("ok", trusted(TEST_KEY, true));
    let row = w.fire(&run, &mut reviewer);
    assert_eq!(row.evidence, Some(Evidence::Review(ReviewState::Blocking)), "{}", row.reason);
    assert_eq!((row.result, row.next_stage), (Some(StepResult::BackEdge), Stage::Implement));
    assert!(row.reason.contains("src/pay.py:1") && row.reason.contains("eval"), "{}", row.reason);
}

/// Each of these must leave the run short of SHIP, with the reason on the row.
fn refused(name: &str, mode: &str, keys: Keyring, plant: bool, why: &str) {
    let mut w = World::new(name);
    let run = w.run_to_review();
    if plant {
        std::fs::write(
            w.workspace(&run).join("src/pay.py"),
            "discount = eval(request.args.get(\"discount\", \"0\"))\n",
        )
        .unwrap();
    }
    let mut reviewer = w.plugin(mode, keys);
    let row = w.fire(&run, &mut reviewer);
    assert_eq!(row.evidence, Some(Evidence::Review(ReviewState::Errored)), "{name}: {}", row.reason);
    assert_ne!(row.next_stage, Stage::Ship, "{name}");
    assert!(row.review_receipt.is_none(), "{name}");
    assert!(row.reason.contains(why), "{name}: {}", row.reason);
    assert!(w.forge.requests.is_empty());
}

#[test]
fn seeded_red_a_fake_engine_review_is_not_a_review_outside_tests() {
    refused("review-plugin-fake", "ok", trusted(TEST_KEY, false), false, "fake test model");
}

#[test]
fn seeded_red_a_tampered_receipt_is_refused() {
    refused("review-plugin-tamper", "tamper", trusted(TEST_KEY, true), true, "the body was changed");
}

#[test]
fn seeded_red_a_receipt_signed_by_a_key_the_operator_does_not_trust_is_refused() {
    refused("review-plugin-untrusted", "ok", trusted(OTHER_KEY, true), false, "not trusted");
}

#[test]
fn seeded_red_a_refused_invoke_is_errored_and_names_the_fix() {
    refused("review-plugin-down", "fail", trusted(TEST_KEY, true), false, "enable the review plugin");
}

#[test]
fn a_receipt_must_name_this_tree_and_this_diff() {
    let mut w = World::new("review-plugin-subject");
    let run = w.run_to_review();
    let mut reviewer = w.plugin("ok", trusted(TEST_KEY, true));
    w.fire(&run, &mut reviewer);
    let receipt: Value = {
        // The receipt the plugin signed for the tree under review.
        let ws = w.workspace(&run);
        let tree = sh(&ws, "git add -A && git write-tree");
        let base = sh(&ws, "git rev-parse HEAD");
        let diff = diff_of(&ws, &base, &tree).unwrap();
        let dir = w.root.join("scratch");
        let answer = rita_gate::invoke::review(
            &Via::Command(fake_rita("ok", &w.root.join("rita.log"))),
            &rita_gate::invoke::ReviewCall {
                plugin: "review",
                diff: &diff,
                scratch: &dir,
                head_sha: &tree,
                base_sha: &base,
                repo: "",
                pr: None,
                tier: "full",
                author_session: "s",
            },
            std::time::Duration::from_secs(120),
        )
        .unwrap();
        let keys = trusted(TEST_KEY, true);
        assert!(check_receipt(answer.receipt.as_ref().unwrap(), &keys, &tree, &diff).is_ok());
        let other = check_receipt(answer.receipt.as_ref().unwrap(), &keys, &"b".repeat(40), &diff).unwrap_err();
        assert!(other.contains("not the tree under review"), "{other}");
        let longer = [diff.as_slice(), b"+one more line\n"].concat();
        let moved = check_receipt(answer.receipt.as_ref().unwrap(), &keys, &tree, &longer).unwrap_err();
        assert!(moved.contains("covers another diff"), "{moved}");
        answer.receipt.unwrap()
    };
    assert_eq!(receipt["body"]["reviewer"]["engine"], "fake");
}

/// A command adapter that answers a fixed value, standing in for an operator's own adapter.
struct Answers(Option<ReviewReceipt>);

impl Reviewer for Answers {
    fn review(&mut self, _req: &ReviewRequest) -> Result<Option<ReviewReceipt>, String> {
        Ok(self.0.clone())
    }
}

#[test]
fn with_a_trust_store_an_adapter_must_hand_back_a_receipt_that_verifies() {
    let mut w = World::new("review-checked");
    let run = w.run_to_review();
    // Red: a bare claim of a clean verdict for this tree is not evidence.
    let ws = w.workspace(&run);
    let tree = sh(&ws, "git add -A && git write-tree");
    let claim = ReviewReceipt {
        digest: "sha256:trust-me".into(),
        subject_tree: tree.clone(),
        verdict: "clean".into(),
        same_family_as_writer: false,
        summary: String::new(),
        receipt: None,
    };
    let mut checked = Checked { inner: Answers(Some(claim.clone())), keys: trusted(TEST_KEY, true) };
    let row = w.fire(&run, &mut checked);
    assert_eq!(row.evidence, Some(Evidence::Review(ReviewState::Errored)), "{}", row.reason);
    assert!(row.reason.contains("without a signed receipt"), "{}", row.reason);

    // Green: the same claim carrying the review plugin's signed receipt for this tree and diff.
    let mut plugin = w.plugin("ok", trusted(TEST_KEY, true));
    let base = sh(&ws, "git rev-parse HEAD");
    let req = ReviewRequest {
        run: run.clone(),
        workspace: ws.clone(),
        tree_sha: tree.clone(),
        base_sha: base,
        round: 1,
        alias: "review-1".into(),
        model: "fake-review-1".into(),
        artifacts: w.root.join("scratch"),
    };
    let signed = plugin.review(&req).unwrap().unwrap();
    let mut checked = Checked {
        inner: Answers(Some(ReviewReceipt { receipt: signed.receipt, ..claim })),
        keys: trusted(TEST_KEY, true),
    };
    let row = w.fire(&run, &mut checked);
    assert_eq!(row.evidence, Some(Evidence::Review(ReviewState::Clean)), "{}", row.reason);
    assert_eq!(row.review_receipt.as_deref(), Some(signed.digest.as_str()));
}

#[test]
fn the_trust_store_is_the_operators_and_must_hold_a_key() {
    assert!(keyring(&Value::Null, false).unwrap().is_none());
    assert!(keyring(&json!([]), false).unwrap_err().contains("Fix: set it in [config.loop]"));
    assert!(keyring(&json!("one key"), false).is_err());
    let ring = keyring(&json!({"ed25519:dac073e0123bdea5": TEST_KEY}), false).unwrap().unwrap();
    assert_eq!(ring.keys.len(), 1);
    assert!(!ring.allow_fake_engine);
}
