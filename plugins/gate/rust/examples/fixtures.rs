//! Writes the committed fixtures under `plugins/gate/scenarios/`: a fake-forge state, signed
//! receipts, and the `rita test` scenarios with the outcome the gate gives for each.
//!
//!     cargo run -p rita-gate --example fixtures
//!
//! The signing seed is a fixed test value, so the output is the same on every run. It is not a
//! secret and nothing outside the tests trusts its key.

use rita_forge::fake::SeedPr;
use rita_forge::FakeForge;
use rita_gate::receipt::{
    rfc3339, sha256_hex, Body, Findings, Item, Outcome, ReviewerInfo, Signer, Subject, Verdict, KIND, SCHEMA,
};
use rita_sdk::{MockApi, Plugin};
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::path::Path;

const REPO: &str = "acme/app";
const HEAD: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const STALE: &str = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
const DIFF: &str = "diff --git a/src/pay.py b/src/pay.py\n+amount = clamp(amount)\n";
const T0: i64 = 1_800_000_000_000;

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

fn clean(head: &str, engine: &str) -> Body {
    Body {
        schema: SCHEMA.to_string(),
        kind: KIND.to_string(),
        subject: Subject { head_sha: head.to_string(), base_sha: String::new(), repo: REPO.to_string(), pr: Some(1) },
        diff_sha256: sha256_hex(DIFF.as_bytes()),
        lenses: vec!["adversarial-reviewer".to_string(), "structural-reviewer".to_string()],
        tier: "full".to_string(),
        verdict: Verdict::Clean,
        findings: Findings { counts: counts(0, 1), items: vec![] },
        reviewer: ReviewerInfo { engine: engine.to_string(), isolated: true, models: BTreeMap::new() },
        inputs: BTreeMap::new(),
        parent: None,
        key_id: String::new(),
        issued_at: rfc3339(T0 + 1000),
    }
}

fn quick() -> Body {
    Body { tier: "quick".to_string(), ..clean(HEAD, "child") }
}

fn blocking() -> Body {
    let finding = Item {
        id: "f1".to_string(),
        hash: sha256_hex(b"f1"),
        severity: "important".to_string(),
        file: "src/pay.py".to_string(),
        line: 41,
        outcome: Outcome::Confirmed,
    };
    Body {
        verdict: Verdict::Blocking,
        findings: Findings { counts: counts(1, 0), items: vec![finding] },
        ..clean(HEAD, "child")
    }
}

fn write(path: &Path, value: &Value) {
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    std::fs::write(path, serde_json::to_string_pretty(value).unwrap() + "\n").unwrap();
}

fn main() {
    let plugin_dir = Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap().to_path_buf();
    // Scenario config paths are relative to the plugin directory, which is where the core runs it.
    std::env::set_current_dir(&plugin_dir).unwrap();
    let fixtures = Path::new("scenarios/fixtures");
    let signer = Signer::from_seed([7; 32]);

    let seed = fixtures.join("forge.json");
    std::fs::create_dir_all(fixtures).unwrap();
    let _ = std::fs::remove_file(&seed);
    FakeForge::at(&seed).unwrap().seed_pr(REPO, SeedPr::new("feature", HEAD).with_diff(DIFF, &["src/pay.py"])).unwrap();
    std::fs::copy(&seed, "../forge/scenarios/fixtures/forge.json").ok();

    let good = signer.seal(&clean(HEAD, "child")).unwrap();
    // Tampered after signing: the verdict is flipped and the signature left as it was.
    let mut tampered = signer.seal(&blocking()).unwrap();
    tampered["body"]["verdict"] = json!("clean");
    tampered["body"]["findings"] = good["body"]["findings"].clone();
    let cases = [
        ("clean", good.clone(), "pass", "a clean receipt for the head allows and the verdict is published"),
        (
            "blocking",
            signer.seal(&blocking()).unwrap(),
            "blocking",
            "a blocking receipt denies and the failure is published",
        ),
        (
            "stale-head",
            signer.seal(&clean(STALE, "child")).unwrap(),
            "red-stale-head",
            "seeded red: a receipt for another head commit is not evidence",
        ),
        ("tampered", tampered, "red-tampered", "seeded red: a receipt whose body was changed after signing is refused"),
        (
            "fake-engine",
            signer.seal(&clean(HEAD, "fake")).unwrap(),
            "red-fake-engine",
            "seeded red: a receipt from the fake review engine is refused",
        ),
        (
            "quick-tier",
            signer.seal(&quick()).unwrap(),
            "red-quick-tier",
            "seeded red: a clean receipt below the minimum review tier is refused",
        ),
    ];
    let scratch = std::env::temp_dir().join(format!("rita-gate-fixtures-{}", std::process::id()));
    for (case, receipt, scenario, name) in cases {
        let dir = fixtures.join(case);
        write(&dir.join("receipt.json"), &receipt);
        let config = json!({
            "kind": "fake",
            "fake_seed": seed.to_str().unwrap(),
            "receipts_dir": dir.to_str().unwrap(),
            "trusted_keys": [signer.public_key()],
        });
        let mut pairs: Vec<(&str, Value)> =
            config.as_object().unwrap().iter().map(|(k, v)| (k.as_str(), v.clone())).collect();
        pairs.push(("lock_dir", json!(scratch.to_str().unwrap())));
        let args = json!({"repo": REPO, "pr": 1});
        let result = rita_gate::shim::plugin().invoke("evaluate", &args, &MockApi::with_config(&pairs)).unwrap();
        write(
            &Path::new("scenarios").join(format!("{scenario}.json")),
            &json!({"name": name, "invoke": "evaluate", "args": args, "config": config, "expect": {"ok": true, "result": result}}),
        );
        println!("{scenario}: exit {} ({})", result["exit"], result["decision"]);
    }
    let _ = std::fs::remove_dir_all(&scratch);
}
