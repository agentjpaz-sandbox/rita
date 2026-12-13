//! The pending policy change in the console: shown to anyone who may read, decided only with the
//! operator token.

mod common;
use common::*;
use rita_console::data::{PolicyChange, PolicyState};

fn waiting() -> Fixture {
    let f = local();
    let change = PolicyChange {
        id: "ab12cd34ef56".into(),
        status: "pending".into(),
        opened_ms: T0 - 60_000,
        diff: vec![
            "removed: rule no-curl (was profile default 1f2e)".into(),
            "changed: switch gitguard: enforce -> shadow".into(),
        ],
    };
    f.data.set_policy(PolicyState { held: Some("policy change ab12cd34ef56 waits".into()), change: Some(change) });
    f
}

#[test]
fn the_change_is_shown_with_its_diff_and_buttons_only_for_the_operator() {
    let f = waiting();
    let v = json(&f.handle(&get("/api/v1/policy")));
    assert_eq!(v["change"]["id"], "ab12cd34ef56");
    assert_eq!(v["change"]["diff"][1], "changed: switch gitguard: enforce -> shadow");
    let page = f.handle(&get("/policy")).body;
    assert!(page.contains("removed: rule no-curl") && page.contains("Not applied"), "{page}");
    assert!(page.contains("Sign in with the operator token") && !page.contains("/policy/ab12cd34ef56/approve"));
    let signed = f.handle(&get("/policy").with_header("Cookie", &f.sign_in())).body;
    assert!(
        signed.contains("action=\"/policy/ab12cd34ef56/approve\"") && signed.contains("/policy/ab12cd34ef56/reject")
    );
    // Nothing waiting, and a reload that was held back for another reason.
    f.data.set_policy(PolicyState { held: Some("policy test: key must be a string".into()), change: None });
    let page = f.handle(&get("/policy")).body;
    assert!(page.contains("The last reload was not applied") && page.contains("key must be a string"), "{page}");
}

#[test]
fn only_the_operator_token_decides() {
    let f = waiting();
    let approve = "/api/v1/policy/ab12cd34ef56/approve";
    // Seen red: no token, a wrong token, a made-up cookie. Nothing is decided.
    for req in [
        post(approve, "{}"),
        post(approve, "{}").with_header("X-Rita-Operator-Token", &"0".repeat(64)),
        post("/policy/ab12cd34ef56/approve", "").with_header("Cookie", "rita_op=guess").with_header("Origin", ORIGIN),
    ] {
        let r = f.handle(&req);
        assert_eq!(r.status, 403, "{}", r.body);
    }
    assert!(f.data.events().is_empty());
    assert_eq!(json(&f.handle(&get("/api/v1/policy")))["change"]["status"], "pending");
    // The wrong id is refused even with the token: the operator approves the diff they were shown.
    let stale =
        f.handle(&post("/api/v1/policy/000000000000/approve", "{}").with_header("X-Rita-Operator-Token", &f.token));
    assert_eq!(stale.status, 409, "{}", stale.body);
    // With the token it is decided, by the operator.
    let r = f.handle(&post(approve, "{}").with_header("X-Rita-Operator-Token", &f.token));
    assert_eq!(r.status, 200, "{}", r.body);
    assert!(json(&r)["change"].is_null());
    assert_eq!(
        f.data.events()[0],
        serde_json::json!({"event": "policy_approved", "id": "ab12cd34ef56", "by": "operator"})
    );
}

#[test]
fn a_rejected_change_stays_listed_and_cannot_be_approved() {
    let f = waiting();
    let cookie = f.sign_in();
    let form = |path: &str| post(path, "").with_header("Cookie", &cookie).with_header("Origin", ORIGIN);
    assert_eq!(f.handle(&form("/policy/ab12cd34ef56/reject")).status, 303);
    assert_eq!(json(&f.handle(&get("/api/v1/policy")))["change"]["status"], "rejected");
    assert_eq!(f.handle(&form("/policy/ab12cd34ef56/approve")).status, 409);
    let page = f.handle(&get("/policy").with_header("Cookie", &cookie)).body;
    assert!(page.contains("revert the edit") && !page.contains("action=\"/policy/ab12cd34ef56/approve\""), "{page}");
}
