//! Grants through the console: what a pending ask shows, approve, deny, revoke, expiry and the cap.

mod common;
use common::*;
use rita_console::grants::MAX_MS;
use rita_console::{Request, Response};

fn op(f: &Fixture, req: Request) -> Response {
    f.handle(&req.with_header("X-Rita-Operator-Token", &f.token))
}

fn states(f: &Fixture, status: &str) -> Vec<String> {
    let v = json(&f.handle(&get(&format!("/api/v1/grants?status={status}"))));
    v["grants"].as_array().unwrap().iter().map(|g| g["id"].as_str().unwrap().to_string()).collect()
}

#[test]
fn a_pending_ask_carries_rule_reason_scope_and_requested_duration() {
    let f = local();
    let g = json(&f.handle(&get("/api/v1/grants/g1")));
    assert_eq!(g["status"], "pending");
    assert_eq!(g["state"], "pending");
    assert_eq!(g["name"], "op-cli");
    assert_eq!(g["rule"], "no-op-cli");
    assert_eq!(g["reason"], "Bash ran op whoami");
    assert_eq!(g["session"], "s-1");
    assert_eq!(g["requested_scope"], "duration");
    assert_eq!(g["requested_duration_ms"], 1_800_000);
    assert_eq!(states(&f, "pending"), ["g-demo-1", "g1"]);
    assert_eq!(f.handle(&get("/api/v1/grants/nope")).status, 404);
}

#[test]
fn approve_for_the_session() {
    let f = local();
    let r = op(&f, post("/api/v1/grants/g1/approve", r#"{"scope":"session"}"#));
    assert_eq!(r.status, 200, "{}", r.body);
    let g = json(&r);
    assert_eq!((g["status"].as_str(), g["session"].as_str()), (Some("active"), Some("s-1")));
    assert_eq!(g["decided_ms"], T0);
    assert_eq!(g["expires_ms"], T0 + MAX_MS, "a session grant still ends at the cap");
    assert_eq!(g["decided_by"], "operator");
    assert!(!g["receipt"].as_str().unwrap().is_empty());
    assert_eq!(states(&f, "active"), ["g1"]);
}

#[test]
fn approve_for_a_duration_from_the_page_form() {
    let f = local();
    let cookie = f.sign_in();
    let r = f
        .handle(&post("/grants/g1/approve", "choice=30m").with_header("Cookie", &cookie).with_header("Origin", ORIGIN));
    assert_eq!(r.status, 303, "{}", r.body);
    assert!(r.header("Location").unwrap().starts_with("/grants?msg="));
    let g = f.grant("g1");
    assert_eq!(g.status, "active");
    assert_eq!(g.expires_ms.unwrap() - g.decided_ms.unwrap(), 1_800_000);
    assert_eq!(g.session, None, "a timed grant covers every session");
}

#[test]
fn every_way_of_naming_a_duration_up_to_eight_hours() {
    for (body, want) in [
        (r#"{"scope":"duration","duration_ms":1800000}"#, 1_800_000),
        (r#"{"scope":"duration","duration":"2h"}"#, 7_200_000),
        (r#"{"scope":"duration","duration":"8h"}"#, MAX_MS),
        ("scope=duration&duration=1h", 3_600_000),
        ("choice=8h", MAX_MS),
    ] {
        let f = local();
        let r = op(&f, post("/api/v1/grants/g1/approve", body));
        assert_eq!(r.status, 200, "{body}: {}", r.body);
        let g = f.grant("g1");
        assert_eq!(g.expires_ms.unwrap() - g.decided_ms.unwrap(), want, "{body}");
    }
}

/// Seeded red: more than eight hours is refused, not shortened, and the ask stays pending.
#[test]
fn the_eight_hour_cap_cannot_be_exceeded() {
    let f = local();
    for body in [
        r#"{"scope":"duration","duration":"24h"}"#,
        r#"{"scope":"duration","duration_ms":28800001}"#,
        r#"{"scope":"duration","duration_ms":9223372036854775807}"#,
        "scope=duration&duration=9h",
        "choice=24h",
        "choice=481m",
    ] {
        let r = op(&f, post("/api/v1/grants/g1/approve", body));
        assert_eq!(r.status, 400, "{body}: {}", r.body);
        assert!(r.body.contains("8 hours"), "{body}: {}", r.body);
        let r = op(&f, post("/grants/g1/approve", body).with_header("Origin", ORIGIN));
        assert_eq!(r.status, 400, "page, {body}");
    }
    assert_eq!(f.grant("g1").status, "pending");
    assert!(f.data.events().is_empty());
}

#[test]
fn an_approval_must_name_a_readable_scope() {
    let f = local();
    for body in [
        "{}",
        "",
        r#"{"scope":"forever"}"#,
        r#"{"scope":"duration"}"#,
        r#"{"scope":"duration","duration":"soon"}"#,
        r#"{"scope":"duration","duration_ms":0}"#,
        r#"{"scope":"duration","duration_ms":-5}"#,
        "choice=",
        "{not json",
        "[1]",
    ] {
        let r = op(&f, post("/api/v1/grants/g1/approve", body));
        assert_eq!(r.status, 400, "{body:?}: {}", r.body);
    }
    assert_eq!(f.grant("g1").status, "pending");
}

#[test]
fn deny_then_nothing_else() {
    let f = local();
    let r = op(&f, post("/api/v1/grants/g1/deny", ""));
    assert_eq!(r.status, 200, "{}", r.body);
    assert_eq!(json(&r)["status"], "denied");
    assert_eq!(op(&f, post("/api/v1/grants/g1/approve", r#"{"scope":"session"}"#)).status, 409);
    assert_eq!(op(&f, post("/api/v1/grants/g1/deny", "")).status, 409);
    assert_eq!(op(&f, post("/api/v1/grants/g1/revoke", "")).status, 409);
    assert_eq!(f.grant("g1").status, "denied");
    assert!(states(&f, "active").is_empty());
}

#[test]
fn revoke_an_active_grant() {
    let f = local();
    assert_eq!(op(&f, post("/api/v1/grants/g1/revoke", "")).status, 409, "a pending ask is denied, not revoked");
    assert_eq!(op(&f, post("/api/v1/grants/g1/approve", "choice=1h")).status, 200);
    assert_eq!(op(&f, post("/api/v1/grants/g1/approve", "choice=1h")).status, 409, "approved once");
    f.advance(60_000);
    let r = op(&f, post("/api/v1/grants/g1/revoke", ""));
    assert_eq!(r.status, 200, "{}", r.body);
    assert_eq!(json(&r)["state"], "revoked");
    assert!(states(&f, "active").is_empty());
    assert_eq!(states(&f, "revoked"), ["g1"]);
    assert_eq!(op(&f, post("/api/v1/grants/g1/revoke", "")).status, 409);
    assert_eq!(op(&f, post("/api/v1/grants/missing/revoke", "")).status, 404);
}

#[test]
fn an_active_grant_expires_on_time() {
    let f = local();
    assert_eq!(op(&f, post("/api/v1/grants/g1/approve", "choice=30m")).status, 200);
    f.advance(1_800_000 - 1);
    assert_eq!(states(&f, "active"), ["g1"]);
    f.advance(1);
    assert!(states(&f, "active").is_empty(), "expired on the millisecond");
    assert_eq!(states(&f, "expired"), ["g1"]);
    assert_eq!(json(&f.handle(&get("/api/v1/grants/g1")))["state"], "expired");
    assert_eq!(op(&f, post("/api/v1/grants/g1/revoke", "")).status, 409);
    let page = f.handle(&get("/grants")).body;
    assert!(page.contains(">expired<"), "the page shows it as expired");
}

#[test]
fn every_decision_is_announced_once_and_without_the_receipt() {
    let f = local();
    op(&f, post("/api/v1/grants/g1/approve", "choice=30m"));
    op(&f, post("/api/v1/grants/g1/revoke", ""));
    op(&f, post("/api/v1/grants/g-demo-1/deny", ""));
    let events = f.data.events();
    let kinds: Vec<&str> = events.iter().map(|e| e["kind"].as_str().unwrap()).collect();
    assert_eq!(kinds, ["grant.approved", "grant.revoked", "grant.denied"]);
    for e in &events {
        assert_eq!(e["by"], "operator");
        assert!(e["grant"].get("receipt").is_none(), "{e}");
        assert!(!e.to_string().contains("memory-receipt"), "{e}");
    }
    assert_eq!(events[0]["grant"]["id"], "g1");
}

/// Seeded red: when the store cannot be reached the write fails and says nothing changed.
#[test]
fn a_decision_that_cannot_be_stored_did_not_happen() {
    let f = local();
    f.data.set_down(true);
    let r = op(&f, post("/api/v1/grants/g1/approve", "choice=30m"));
    assert_eq!(r.status, 503, "{}", r.body);
    assert!(r.body.contains("Nothing was changed"), "{}", r.body);
    f.data.set_down(false);
    assert_eq!(f.grant("g1").status, "pending");
    assert!(f.data.events().is_empty());
}

#[test]
fn dials_move_within_their_limits() {
    let f = local();
    let set =
        |name: &str, value: &str| op(&f, post(&format!("/api/v1/dials/{name}"), &format!(r#"{{"value":"{value}"}}"#)));
    assert_eq!(set("routing", "sideways").status, 400);
    assert_eq!(set("volume", "11").status, 404);
    assert_eq!(set("learning", "").status, 400);
    // Seeded red: guardrails do not move from the console; a budget never goes up.
    assert_eq!(set("guardrails", "open").status, 403);
    assert_eq!(set("guardrails", "strict").status, 403);
    assert_eq!(set("budget", "loose").status, 403);
    assert_eq!(set("budget", "tight").status, 200);
    assert_eq!(set("budget", "normal").status, 403, "once lowered it cannot be raised back here");
    let cookie = f.sign_in();
    let r = f.handle(
        &post("/dials/context", "value=on-demand").with_header("Cookie", &cookie).with_header("Origin", ORIGIN),
    );
    assert_eq!(r.status, 303);
    assert!(r.header("Location").unwrap().starts_with("/dials?msg="));
    let kinds: Vec<String> = f
        .data
        .events()
        .iter()
        .map(|e| format!("{}:{}", e["dial"].as_str().unwrap(), e["to"].as_str().unwrap()))
        .collect();
    assert_eq!(kinds, ["budget:tight", "context:on-demand"]);
}

fn dial_value(f: &Fixture, name: &str) -> String {
    let dials = json(&f.handle(&get("/api/v1/dials")));
    dials["dials"].as_array().unwrap().iter().find(|d| d["name"] == name).unwrap()["value"]
        .as_str()
        .unwrap()
        .to_string()
}

/// Red: a write that loosens does not take effect without the operator's approval of the policy
/// change; next to it, a write that tightens takes effect at once.
#[test]
fn a_loosening_dial_waits_for_approval_and_a_tightening_one_applies() {
    let f = local();
    let set =
        |name: &str, value: &str| op(&f, post(&format!("/api/v1/dials/{name}"), &format!(r#"{{"value":"{value}"}}"#)));

    // Tightening: applied at once, and said so.
    let r = set("budget", "tight");
    assert_eq!((r.status, json(&r)["applied"].as_bool()), (200, Some(true)), "{}", r.body);
    assert_eq!(dial_value(&f, "budget"), "tight");

    // Loosening: answered, but not applied. It waits as the pending policy change.
    let r = set("learning", "propose");
    assert_eq!(r.status, 200, "{}", r.body);
    let v = json(&r);
    assert_eq!(
        (v["applied"].as_bool(), v["value"].as_str(), v["requested"].as_str()),
        (Some(false), Some("off"), Some("propose"))
    );
    assert_eq!(v["policy_change"], "dial-learning");
    assert_eq!(dial_value(&f, "learning"), "off", "a loosening took effect without approval");
    let policy = json(&f.handle(&get("/api/v1/policy")));
    assert_eq!(policy["change"]["diff"][0], "changed: dial learning: off -> propose");
    // The page form says where it waits and what to do.
    let cookie = f.sign_in();
    let r = f
        .handle(&post("/dials/learning", "value=propose").with_header("Cookie", &cookie).with_header("Origin", ORIGIN));
    let msg = rita_console::http::percent_decode(r.header("Location").unwrap());
    assert!(msg.contains("not applied") && msg.contains("rita policy approve dial-learning"), "{msg}");
    // Without the token, approving is refused and nothing moves.
    assert_eq!(f.handle(&post("/api/v1/policy/dial-learning/approve", "{}")).status, 403);
    assert_eq!(dial_value(&f, "learning"), "off");
    // The operator approves: now it applies.
    assert_eq!(op(&f, post("/api/v1/policy/dial-learning/approve", "{}")).status, 200);
    assert_eq!(dial_value(&f, "learning"), "propose");
}

#[test]
fn activity_is_filtered_and_paged_by_sequence() {
    let f = local();
    let all = json(&f.handle(&get("/api/v1/activity")));
    assert_eq!(all["records"].as_array().unwrap().len(), 4);
    assert_eq!(all["next_seq"], 4);
    let denies = json(&f.handle(&get("/api/v1/activity?decision=deny")));
    assert_eq!(denies["records"].as_array().unwrap().len(), 1);
    assert_eq!(denies["records"][0]["rule"], "no-force-push");
    let s2 = json(&f.handle(&get("/api/v1/activity?session=s-demo-2")));
    assert_eq!(s2["records"][0]["decision"], "ask");
    let later = json(&f.handle(&get("/api/v1/activity?after_seq=3")));
    assert_eq!(later["records"].as_array().unwrap().len(), 1);
    f.data.push_activity(record("deny", "new"));
    let next = json(&f.handle(&get("/api/v1/activity?after_seq=4")));
    assert_eq!((next["records"][0]["seq"].as_u64(), next["next_seq"].as_u64()), (Some(5), Some(5)));
    let newest = json(&f.handle(&get("/api/v1/activity?limit=2")));
    assert_eq!(newest["records"][0]["seq"], 4);
    let none = json(&f.handle(&get("/api/v1/activity?after_seq=5")));
    assert_eq!((none["records"].as_array().unwrap().len(), none["next_seq"].as_u64()), (0, Some(5)));
}
