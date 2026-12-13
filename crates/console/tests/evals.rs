//! The Evals page: read-only, shows what is produced and names what is not.

mod common;
use common::*;
use rita_console::data::{EvalRun, EvalScenario, EvalSuite, Evals, ImproveStep};

#[test]
fn the_page_shows_scores_history_and_runs() {
    let f = local();
    f.data.set_evals(Evals {
        suites: vec![EvalSuite {
            name: "scout scenario rig".into(),
            source: "plugins/scout/evalrig/baseline.json".into(),
            model: "fake".into(),
            total: Some(0.996),
            note: "this port's own floor".into(),
            scenarios: vec![
                EvalScenario {
                    id: "schema-q".into(),
                    passed: true,
                    score: 1.0,
                    route: "fast".into(),
                    ..Default::default()
                },
                EvalScenario {
                    id: "two-terms".into(),
                    passed: false,
                    score: 0.4,
                    failed_checks: vec!["route".into()],
                    ..Default::default()
                },
            ],
            ..Default::default()
        }],
        history: vec![ImproveStep {
            at: "2026-12-01".into(),
            candidate: "c0ffee".into(),
            kind: "lesson".into(),
            verdict: "rejected".into(),
            reason: "the score is lower with the change".into(),
            before: Some(0.9),
            after: Some(0.8),
            deltas: vec![("two-terms".into(), -0.1)],
            ..Default::default()
        }],
        runs: vec![EvalRun {
            seq: 7,
            ts_ms: T0,
            session: "s1".into(),
            tool: "review.run".into(),
            decision: "allow".into(),
            ..Default::default()
        }],
        missing: vec!["review verdicts are not stored".into()],
    });
    let b = f.handle(&get("/evals")).body;
    for want in [
        "scout scenario rig",
        "0.996",
        "schema-q",
        "two-terms",
        "failing",
        "c0ffee",
        "rejected",
        "two-terms -0.100",
        "the score is lower with the change",
        "review.run",
        "review verdicts are not stored",
        "Variant comparison",
    ] {
        assert!(b.contains(want), "evals: missing {want}");
    }
    assert!(!b.contains("<form"), "the page is read-only");
    let v = json(&f.handle(&get("/api/v1/evals")));
    assert_eq!(v["suites"][0]["scenarios"][1]["failed_checks"][0], "route");
    assert_eq!(v["history"][0]["deltas"][0]["delta"], -0.1);
    assert_eq!(v["runs"][0]["tool"], "review.run");
}

#[test]
fn nothing_produced_is_said_plainly_and_writes_are_not_served() {
    let f = local();
    f.data.set_evals(Evals::default());
    let b = f.handle(&get("/evals")).body;
    assert!(b.contains("No eval suite was found") && b.contains("gate has recorded no decision"), "{b}");
    assert!(b.contains("No graded run is on the record"));
    // There is no write: a POST, even with the token, is not a route.
    let r = f.handle(&post("/api/v1/evals", "{}").with_header("X-Rita-Operator-Token", &f.token));
    assert_eq!(r.status, 404);
    f.data.set_down(true);
    assert_eq!(f.handle(&get("/api/v1/evals")).status, 503);
}
