//! Shared fixtures: a signer with a fixed seed, receipt bodies, a fake clock, a receipt source
//! that can change mid-run.
#![allow(dead_code)]

use rita_forge::fake::SeedPr;
use rita_forge::{FakeForge, Repo};
use rita_gate::gate::{Clock, ReceiptSource};
use rita_gate::receipt::{
    rfc3339, sha256_hex, Body, Findings, Item, Keyring, Outcome, ReviewerInfo, Signer, Subject, Verdict, Verified,
    KIND, SCHEMA,
};
use serde_json::Value;
use std::cell::{Cell, RefCell};
use std::collections::BTreeMap;
use std::rc::Rc;

pub const REPO: &str = "acme/app";
pub const HEAD: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
pub const HEAD2: &str = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
pub const DIFF: &str = "diff --git a/src/pay.py b/src/pay.py\n+amount = clamp(amount)\n";
/// The fake forge's clock starts here; receipts in tests are timed around it.
pub const T0: i64 = 1_800_000_000_000;

pub fn repo() -> Repo {
    Repo::parse(REPO).unwrap()
}

pub fn signer() -> Signer {
    Signer::from_seed([7; 32])
}

pub fn keys() -> Keyring {
    Keyring::default().with(&signer().public_key())
}

pub fn diff_sha() -> String {
    sha256_hex(DIFF.as_bytes())
}

/// The hash of a finding named `name` in these tests.
pub fn h(name: &str) -> String {
    sha256_hex(name.as_bytes())
}

pub fn item(name: &str, outcome: Outcome) -> Item {
    Item {
        id: name.to_string(),
        hash: h(name),
        severity: "important".to_string(),
        file: "src/pay.py".to_string(),
        line: 41,
        outcome,
    }
}

fn counts(blocking: u64, advisory: u64) -> BTreeMap<String, u64> {
    [
        ("blocking", blocking),
        ("advisory", advisory),
        ("rejected", 0),
        ("unverified", 0),
        ("duplicates", 0),
        ("invalid", 0),
    ]
    .into_iter()
    .map(|(k, v)| (k.to_string(), v))
    .collect()
}

pub fn clean(head: &str) -> Body {
    Body {
        schema: SCHEMA.to_string(),
        kind: KIND.to_string(),
        subject: Subject { head_sha: head.to_string(), base_sha: String::new(), repo: REPO.to_string(), pr: Some(1) },
        diff_sha256: diff_sha(),
        lenses: vec!["adversarial-reviewer".to_string(), "structural-reviewer".to_string()],
        tier: "full".to_string(),
        verdict: Verdict::Clean,
        findings: Findings { counts: counts(0, 1), items: vec![] },
        reviewer: ReviewerInfo { engine: "child".to_string(), isolated: true, models: BTreeMap::new() },
        inputs: BTreeMap::new(),
        parent: None,
        key_id: String::new(),
        issued_at: rfc3339(T0 + 1000),
    }
}

pub fn blocking(head: &str, names: &[&str]) -> Body {
    Body {
        verdict: Verdict::Blocking,
        findings: Findings {
            counts: counts(names.len() as u64, 0),
            items: names.iter().map(|n| item(n, Outcome::Confirmed)).collect(),
        },
        ..clean(head)
    }
}

/// Seal a body as issued at `issued_ms` (whole seconds).
pub fn seal_at(body: &Body, issued_ms: i64) -> Value {
    signer().seal(&Body { issued_at: rfc3339(issued_ms), ..body.clone() }).unwrap()
}

pub fn seal(body: &Body) -> Value {
    signer().seal(body).unwrap()
}

pub fn verified(body: &Body, issued_ms: i64) -> Verified {
    rita_gate::authenticate(&seal_at(body, issued_ms), &keys()).unwrap()
}

/// A fake forge with one open pull request (#1) on `feature` at `HEAD`, serving `DIFF`.
pub fn forge() -> FakeForge {
    let f = FakeForge::new();
    f.seed_pr(REPO, SeedPr::new("feature", HEAD).with_diff(DIFF, &["src/pay.py"])).unwrap();
    f
}

/// A clock that moves only when the gate sleeps. Each sleep can run one scripted step first.
#[derive(Default)]
pub struct FakeClock {
    pub now: Cell<i64>,
    pub sleeps: Cell<u32>,
    pub on_sleep: RefCell<Vec<Box<dyn FnOnce()>>>,
}

impl Clock for FakeClock {
    fn now_ms(&self) -> i64 {
        self.now.get()
    }

    fn sleep_ms(&self, ms: u64) {
        self.sleeps.set(self.sleeps.get() + 1);
        self.now.set(self.now.get() + ms as i64);
        let next = {
            let mut steps = self.on_sleep.borrow_mut();
            if steps.is_empty() {
                None
            } else {
                Some(steps.remove(0))
            }
        };
        if let Some(step) = next {
            step();
        }
    }
}

/// Receipts that a test can add to while the gate runs.
#[derive(Clone, Default)]
pub struct Shared(pub Rc<RefCell<Vec<Value>>>);

impl Shared {
    pub fn of(receipts: Vec<Value>) -> Shared {
        Shared(Rc::new(RefCell::new(receipts)))
    }

    pub fn push(&self, receipt: Value) {
        self.0.borrow_mut().push(receipt);
    }
}

impl ReceiptSource for Shared {
    fn receipts(&self, _repo: &Repo, _pr: u64) -> Result<Vec<Value>, String> {
        Ok(self.0.borrow().clone())
    }
}
