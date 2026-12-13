//! The decision rules as tables. Each rule is seen passing and failing.

mod common;

use common::*;
use rita_forge::{Check, CheckSource, CheckState, Comment};
use rita_gate::decide::*;
use rita_gate::receipt::{Body, Outcome, Verified};

fn digest_of(v: &Verified) -> Option<String> {
    Some(v.digest.clone())
}

// ---- reviewer result ----

#[test]
fn reviewer_exit_codes_map_to_actions() {
    use ReviewAction::*;
    let table = [
        (0, 1, 2, Proceed),
        (10, 1, 2, Block),
        (3, 1, 2, Retry),
        (3, 2, 2, Cannot),    // attempts used up
        (4, 1, 2, Cannot),    // truncated: never retried
        (5, 1, 2, Cannot),    // configuration
        (9, 1, 2, Cannot),    // identical failing reply
        (12, 1, 2, Deferred), // no slot
        (12, 2, 2, Deferred),
        (1, 1, 2, Cannot),
        (-9, 1, 2, Cannot),
        (137, 1, 2, Cannot),
    ];
    for (rc, attempt, max, want) in table {
        assert_eq!(review_action(rc, attempt, max), want, "rc {rc} attempt {attempt}/{max}");
    }
}

// ---- CI ----

fn check(context: &str, state: CheckState, at: i64) -> Check {
    Check {
        context: context.into(),
        state,
        description: String::new(),
        target_url: String::new(),
        at_ms: Some(at),
        source: CheckSource::Status,
    }
}

fn ci(checks: &[Check], required: Option<&[&str]>, has_ci_config: bool) -> CiState {
    let required: Option<Vec<String>> = required.map(|r| r.iter().map(|s| s.to_string()).collect());
    ci_state(&CiInput { checks, required: required.as_deref(), has_ci_config, own_context: "rita/review" })
}

#[test]
fn ci_without_required_contexts() {
    use CheckState::*;
    // Passing: success and skipped pass; advisory and the gate's own context do not count.
    let green = [
        check("build", Success, 1),
        check("docs", Skipped, 1),
        check("lint (advisory)", Failure, 1),
        check("rita/review", Failure, 1),
    ];
    assert_eq!(ci(&green, None, true), CiState::Green);
    // Failing: a failure, and an error.
    assert_eq!(
        ci(&[check("build", Failure, 1), check("e2e", Pending, 1)], None, true),
        CiState::Failed(vec!["build".into()])
    );
    assert_eq!(ci(&[check("build", Error, 1)], None, true), CiState::Failed(vec!["build".into()]));
    // Pending.
    assert_eq!(
        ci(&[check("build", Success, 1), check("e2e", Pending, 1)], None, true),
        CiState::Pending(vec!["e2e".into()])
    );
    // Newest per context: a rerun that passed replaces the failure, and the reverse.
    assert_eq!(ci(&[check("build", Failure, 1), check("build", Success, 2)], None, true), CiState::Green);
    assert_eq!(
        ci(&[check("build", Success, 1), check("build", Failure, 2)], None, true),
        CiState::Failed(vec!["build".into()])
    );
    // Only advisory contexts posted: nothing blocks.
    assert_eq!(ci(&[check("lint (advisory)", Failure, 1)], None, true), CiState::Green);
}

#[test]
fn ci_with_required_contexts() {
    use CheckState::*;
    let checks = [check("build", Success, 1), check("extra", Failure, 1)];
    // Only the required contexts count.
    assert_eq!(ci(&checks, Some(&["build"]), true), CiState::Green);
    // A required context that never posts is pending, not a pass.
    assert_eq!(ci(&checks, Some(&["build", "never"]), true), CiState::Pending(vec!["never".into()]));
    // A required context is not excused by an advisory-looking name or by being the gate's own.
    assert_eq!(
        ci(&[check("lint (advisory)", Failure, 1)], Some(&["lint (advisory)"]), true),
        CiState::Failed(vec!["lint (advisory)".into()])
    );
    assert_eq!(
        ci(&[check("rita/review", Failure, 1)], Some(&["rita/review"]), true),
        CiState::Failed(vec!["rita/review".into()])
    );
    // Failure is reported ahead of pending.
    assert_eq!(ci(&[check("a", Failure, 1)], Some(&["a", "b"]), true), CiState::Failed(vec!["a".into()]));
}

#[test]
fn no_status_is_pending_unless_the_repository_has_no_ci() {
    // No status at all, workflows present: wait.
    assert!(matches!(ci(&[], None, true), CiState::Pending(_)));
    // The census: no workflows, nobody else posted, nothing required.
    assert_eq!(ci(&[], None, false), CiState::NoCi);
    assert_eq!(ci(&[check("rita/review", CheckState::Success, 1)], None, false), CiState::NoCi);
    // Seeded red: the census does not apply when something is required.
    assert_eq!(ci(&[], Some(&["build"]), false), CiState::Pending(vec!["build".into()]));
}

// ---- review evidence ----

fn rebuttal(id: u64, at: i64) -> Comment {
    Comment {
        id,
        body: "Review finding refuted: src/pay.py -- the caller clamps first".into(),
        author: "author".into(),
        created_ms: at,
    }
}

/// A re-review that follows `parent` and judged finding `h1` as `outcome`.
fn answer(outcome: Outcome, parent: &Verified) -> Body {
    let mut b =
        if matches!(outcome, Outcome::Confirmed | Outcome::Unverified) { blocking(HEAD, &["h1"]) } else { clean(HEAD) };
    b.findings.items = vec![item("h1", outcome)];
    b.parent = digest_of(parent);
    b
}

fn state(receipts: &[Verified], comments: &[Comment]) -> ReviewState {
    review_state(receipts, HEAD, &diff_sha(), comments)
}

#[test]
fn some_verdict_must_name_the_head() {
    // Passing.
    assert!(matches!(state(&[verified(&clean(HEAD), T0)], &[]), ReviewState::Clean { .. }));
    // Failing: nothing; a verdict for another head; a verdict for this head but another diff.
    assert!(matches!(state(&[], &[]), ReviewState::Missing { .. }));
    let ReviewState::Missing { reason } = state(&[verified(&clean(HEAD2), T0)], &[]) else { panic!() };
    assert!(reason.contains("another head"), "{reason}");
    let mut stale = clean(HEAD);
    stale.diff_sha256 = rita_gate::receipt::sha256_hex(b"old diff");
    let ReviewState::Missing { reason } = state(&[verified(&stale, T0)], &[]) else { panic!() };
    assert!(reason.contains("another diff"), "{reason}");
}

#[test]
fn blocking_wins_over_clean_whatever_the_order() {
    let b = |t| verified(&blocking(HEAD, &["h1"]), t);
    let c = |t| verified(&clean(HEAD), t);
    for receipts in [
        vec![b(T0), c(T0 + 5000), c(T0 + 9000)],
        vec![c(T0), c(T0 + 5000), b(T0 + 9000)],
        vec![c(T0), b(T0 + 5000), c(T0 + 9000)],
    ] {
        assert!(matches!(state(&receipts, &[]), ReviewState::Blocking { findings: 1, .. }));
    }
    // A blocking verdict for another head does not block this one.
    assert!(matches!(state(&[verified(&blocking(HEAD2, &["h1"]), T0), c(T0 + 5000)], &[]), ReviewState::Clean { .. }));
}

#[test]
fn a_blocking_verdict_clears_only_by_an_explicit_refutation() {
    let b = verified(&blocking(HEAD, &["h1"]), T0);
    let comments = [rebuttal(5, T0 + 3000)];
    // Passing: a rebuttal naming the file was posted after the verdict, and a re-review that
    // follows the verdict, issued after the rebuttal, refuted the finding.
    let r = verified(&answer(Outcome::Refuted, &b), T0 + 5000);
    assert!(clears_blocking(&b, &[&b, &r], &comments));
    assert!(matches!(state(&[b.clone(), r.clone()], &comments), ReviewState::Clean { .. }));
    // A chain of re-reviews also counts: the second follows the first, which follows the verdict.
    let mid = verified(&Body { parent: digest_of(&b), ..clean(HEAD) }, T0 + 4000);
    let end = verified(&answer(Outcome::Refuted, &mid), T0 + 6000);
    assert!(clears_blocking(&b, &[&b, &mid, &end], &comments));

    // Failing, one condition at a time.
    // Absence never clears: a later clean re-review that does not mention the finding.
    let silent = verified(&Body { parent: digest_of(&b), ..clean(HEAD) }, T0 + 5000);
    assert!(!clears_blocking(&b, &[&b, &silent], &comments));
    assert!(matches!(state(&[b.clone(), silent], &comments), ReviewState::Blocking { .. }));
    // Outcomes other than refuted do not clear.
    for outcome in [Outcome::Advisory, Outcome::Duplicate] {
        let other = verified(&answer(outcome, &b), T0 + 5000);
        assert!(!clears_blocking(&b, &[&b, &other], &comments), "{outcome:?}");
    }
    // No rebuttal; a comment that is not a rebuttal; a rebuttal about another file; a rebuttal
    // older than the verdict; a rebuttal posted after the re-review was issued.
    assert!(!clears_blocking(&b, &[&r], &[]));
    assert!(!clears_blocking(
        &b,
        &[&r],
        &[Comment { body: "looks fine to me, src/pay.py".into(), ..rebuttal(5, T0 + 3000) }]
    ));
    assert!(!clears_blocking(
        &b,
        &[&r],
        &[Comment { body: "Review finding refuted: src/other.py -- no".into(), ..rebuttal(5, T0 + 3000) }]
    ));
    assert!(!clears_blocking(&b, &[&r], &[rebuttal(5, T0 - 9000)]));
    assert!(!clears_blocking(&b, &[&r], &[rebuttal(5, T0 + 6000)]));
    // The refuting review does not follow the blocking verdict (no parent, or another parent).
    let unrelated = verified(&Body { parent: None, ..answer(Outcome::Refuted, &b) }, T0 + 5000);
    assert!(!clears_blocking(&b, &[&unrelated], &comments));
    let elsewhere = verified(&Body { parent: Some(h("another receipt")), ..answer(Outcome::Refuted, &b) }, T0 + 5000);
    assert!(!clears_blocking(&b, &[&elsewhere], &comments));
    // It was issued before the blocking verdict.
    let early = verified(&answer(Outcome::Refuted, &b), T0 - 5000);
    assert!(!clears_blocking(&b, &[&early], &[rebuttal(5, T0 - 6000)]));
    // Another re-review confirmed it, or left it unverified.
    for outcome in [Outcome::Confirmed, Outcome::Unverified] {
        let other = verified(&answer(outcome, &b), T0 + 7000);
        assert!(!clears_blocking(&b, &[&r, &other], &comments), "{outcome:?}");
    }
    // Two findings, one refuted: not cleared.
    let two = verified(&blocking(HEAD, &["h1", "h2"]), T0);
    let half = verified(&answer(Outcome::Refuted, &two), T0 + 5000);
    assert!(!clears_blocking(&two, &[&half], &comments));
    // A receipt does not clear itself.
    assert!(!clears_blocking(&r, &[&r], &comments));
}

// ---- reuse ----

#[test]
fn reuse_only_when_nothing_is_unknown() {
    let files = vec!["src/pay.py".to_string()];
    let reuse = |receipts: &[Verified], files: &[String], comments: &[Comment]| {
        reuse_decision(receipts, HEAD, &diff_sha(), files, comments)
    };
    // Passing: clean, and blocking (a reused blocking verdict still blocks, but it is reused).
    assert!(matches!(reuse(&[verified(&clean(HEAD), T0)], &files, &[]), Reuse::Reuse { .. }));
    assert!(matches!(reuse(&[verified(&blocking(HEAD, &["h1"]), T0)], &files, &[]), Reuse::Reuse { .. }));

    let again = |receipts: &[Verified], files: &[String], comments: &[Comment], part: &str| match reuse(
        receipts, files, comments,
    ) {
        Reuse::Review { reason } => assert!(reason.contains(part), "{reason}"),
        other => panic!("expected a re-review ({part}), got {other:?}"),
    };
    // Failing: nothing recorded; another head; the newest is for another head even if an older one fits.
    again(&[], &files, &[], "no verdict");
    again(&[verified(&clean(HEAD2), T0)], &files, &[], "another head");
    again(&[verified(&clean(HEAD), T0), verified(&clean(HEAD2), T0 + 5000)], &files, &[], "another head");
    // The diff changed under the same head.
    let mut stale = clean(HEAD);
    stale.diff_sha256 = rita_gate::receipt::sha256_hex(b"old diff");
    again(&[verified(&stale, T0)], &files, &[], "diff has changed");
    // It cites a file the pull request no longer changes.
    again(&[verified(&blocking(HEAD, &["h1"]), T0)], &["src/other.py".to_string()], &[], "src/pay.py");
    // A rebuttal posted after the newest verdict: review again.
    let b = verified(&blocking(HEAD, &["h1"]), T0);
    again(std::slice::from_ref(&b), &files, &[rebuttal(5, T0 + 3000)], "rebuttal comment 5");
    // Once a later verdict exists, the newest verdict is reusable again.
    let r = verified(&answer(Outcome::Refuted, &b), T0 + 5000);
    assert!(matches!(reuse(&[b, r], &files, &[rebuttal(5, T0 + 3000)]), Reuse::Reuse { .. }));
}
