//! The gate's decision rules as pure functions: no forge, no clock, no files. Each takes what was
//! observed and returns what follows. `gate.rs` gathers the observations and applies these in order.

use crate::receipt::{Outcome, Verdict, Verified};
use rita_forge::{newest_per_context, Check, CheckState, Comment};

/// The text a rebuttal comment must contain to be one.
pub const REBUTTAL_MARK: &str = "Review finding refuted";

// ---- reviewer result ----

/// What the gate does with a reviewer run. The reviewer's contract: 0 clean, 10 blocking,
/// 3 transient failure, 4 truncated, 5 configuration, 9 identical failing reply, 12 no review slot.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ReviewAction {
    /// The review ran and found nothing blocking.
    Proceed,
    /// The review ran and found something blocking.
    Block,
    /// A transient failure with attempts left.
    Retry,
    /// The review could not complete. Not a pass.
    Cannot,
    /// No review slot in time. Nothing ran; never overridden.
    Deferred,
}

pub fn review_action(rc: i32, attempt: u32, max_attempts: u32) -> ReviewAction {
    match rc {
        0 => ReviewAction::Proceed,
        10 => ReviewAction::Block,
        3 if attempt < max_attempts => ReviewAction::Retry,
        // 4 is a truncated reply: the same input truncates the same way, so it is never retried.
        12 => ReviewAction::Deferred,
        _ => ReviewAction::Cannot,
    }
}

// ---- CI ----

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CiState {
    /// Every context that counts has passed.
    Green,
    /// The repository has no CI: no workflow files, no status from anyone else, nothing required.
    NoCi,
    /// These contexts have not reported a final state.
    Pending(Vec<String>),
    /// These contexts failed.
    Failed(Vec<String>),
}

pub struct CiInput<'a> {
    /// Every status on the head commit, not reduced.
    pub checks: &'a [Check],
    /// The contexts branch protection requires, when it requires any.
    pub required: Option<&'a [String]>,
    pub has_ci_config: bool,
    /// The gate's own review status. It is not CI.
    pub own_context: &'a str,
}

/// The CI rule. Newest status per context. With required contexts, only those count and one that
/// has not posted is pending. Without, every context counts except the gate's own and those ending
/// in `(advisory)`. `success` and `skipped` pass. No status at all is pending, unless the
/// repository demonstrably has no CI.
pub fn ci_state(input: &CiInput) -> CiState {
    let newest = newest_per_context(input.checks);
    let mut pending = Vec::new();
    let mut failed = Vec::new();
    let mut sort = |context: &str, state: Option<CheckState>| match state {
        Some(CheckState::Success | CheckState::Skipped) => {}
        Some(CheckState::Failure | CheckState::Error) => failed.push(context.to_string()),
        Some(CheckState::Pending) | None => pending.push(context.to_string()),
    };
    match input.required.filter(|r| !r.is_empty()) {
        Some(required) => {
            for context in required {
                sort(context, newest.iter().find(|c| &c.context == context).map(|c| c.state));
            }
        }
        None => {
            let external: Vec<&Check> = newest.iter().filter(|c| c.context != input.own_context).collect();
            if external.is_empty() {
                return if input.has_ci_config {
                    CiState::Pending(vec!["(no status has been posted yet)".to_string()])
                } else {
                    CiState::NoCi
                };
            }
            for c in external.iter().filter(|c| !c.context.ends_with("(advisory)")) {
                sort(&c.context, Some(c.state));
            }
        }
    }
    if !failed.is_empty() {
        CiState::Failed(failed)
    } else if !pending.is_empty() {
        CiState::Pending(pending)
    } else {
        CiState::Green
    }
}

// ---- review evidence ----

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ReviewState {
    /// A clean verdict names this head and no blocking verdict for it stands.
    Clean { receipt: String },
    /// A blocking verdict for this head stands.
    Blocking { receipt: String, findings: u64, held: Vec<String> },
    /// No verdict names this head. Not a pass.
    Missing { reason: String },
}

/// True when `later` is a review that may answer `blocking`'s findings: issued after it, and
/// following it through `parent` links, so it is a re-review of that verdict and not an unrelated run.
fn answers(blocking: &Verified, later: &Verified, same_head: &[&Verified]) -> bool {
    if later.digest == blocking.digest || later.issued_ms <= blocking.issued_ms {
        return false;
    }
    let mut at = later;
    for _ in 0..same_head.len() + 1 {
        match at.body.parent.as_deref() {
            Some(parent) if parent == blocking.digest => return true,
            Some(parent) => match same_head.iter().find(|r| r.digest == parent) {
                Some(next) => at = next,
                None => return false,
            },
            None => return false,
        }
    }
    false
}

/// The clearing rule. A blocking verdict stops blocking only when, for every finding it holds:
/// a rebuttal comment naming the finding's file was posted after the verdict; a later review of
/// the same head that follows the verdict (`parent`) and was issued after that rebuttal records
/// the finding as `refuted`; and no such review records it as `confirmed` or `unverified`.
/// A finding that is merely absent from a later review is not cleared.
///
/// `receipt/v1` carries neither the review's start time nor the rebuttals it read, so this
/// cannot prove the later review read the rebuttal, only that the rebuttal existed before the
/// review was issued. See the README.
pub fn clears_blocking(blocking: &Verified, same_head: &[&Verified], comments: &[Comment]) -> bool {
    let held = blocking.body.held();
    if held.is_empty() {
        return false;
    }
    let later: Vec<&&Verified> = same_head.iter().filter(|r| answers(blocking, r, same_head)).collect();
    held.iter().all(|item| {
        let rebutted_at = comments
            .iter()
            .filter(|c| {
                c.body.contains(REBUTTAL_MARK) && c.body.contains(&item.file) && c.created_ms >= blocking.issued_ms
            })
            .map(|c| c.created_ms)
            .min();
        let Some(rebutted_at) = rebutted_at else { return false };
        let outcomes: Vec<Outcome> = later
            .iter()
            .filter(|r| r.issued_ms >= rebutted_at)
            .flat_map(|r| r.body.findings.items.iter().filter(|i| i.hash == item.hash).map(|i| i.outcome))
            .collect();
        outcomes.contains(&Outcome::Refuted)
            && !outcomes.iter().any(|o| matches!(o, Outcome::Confirmed | Outcome::Unverified))
    })
}

/// The review rule for one head. `receipts` are authentic receipts for this pull request (any
/// head, any diff). For the head in front of the gate: blocking wins over any number of clean
/// verdicts, whatever the order, unless cleared; and some verdict must name this head and diff.
pub fn review_state(receipts: &[Verified], head: &str, diff_sha256: &str, comments: &[Comment]) -> ReviewState {
    let same_head: Vec<&Verified> = receipts.iter().filter(|r| r.head() == head).collect();
    let current: Vec<&Verified> = same_head.iter().copied().filter(|r| r.body.diff_sha256 == diff_sha256).collect();
    let newest = |verdict: Verdict, skip_cleared: bool| {
        current
            .iter()
            .filter(|r| r.body.verdict == verdict)
            .filter(|r| !(skip_cleared && clears_blocking(r, &current, comments)))
            .max_by_key(|r| r.issued_ms)
            .copied()
    };
    if let Some(b) = newest(Verdict::Blocking, true) {
        return ReviewState::Blocking {
            receipt: b.digest.clone(),
            findings: b.body.blocking(),
            held: b.body.held().into_iter().map(|i| i.hash.clone()).collect(),
        };
    }
    if let Some(c) = newest(Verdict::Clean, false) {
        return ReviewState::Clean { receipt: c.digest.clone() };
    }
    let reason = if !current.is_empty() {
        "every verdict for this head was a blocking one that has since been refuted; no clean verdict names it"
            .to_string()
    } else if !same_head.is_empty() {
        format!("the recorded review of {head} is for another diff; the diff has changed since")
    } else if let Some(other) = receipts.iter().max_by_key(|r| r.issued_ms) {
        format!("the recorded review is for another head ({}), not {head}", other.head())
    } else {
        format!("no review verdict names the head {head}")
    };
    ReviewState::Missing { reason }
}

// ---- reuse ----

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Reuse {
    /// The newest verdict still stands for what is in front of the gate.
    Reuse { receipt: String },
    /// Review again, and why.
    Review { reason: String },
}

/// The reuse rule: reuse the newest verdict only when it names the current head and diff, cites
/// no file outside the pull request's current file list, and no rebuttal was posted after it.
/// Anything unknown means review again. A reused blocking verdict still blocks.
pub fn reuse_decision(
    receipts: &[Verified],
    head: &str,
    diff_sha256: &str,
    files: &[String],
    comments: &[Comment],
) -> Reuse {
    let again = |reason: String| Reuse::Review { reason };
    let Some(newest) = receipts.iter().max_by_key(|r| r.issued_ms) else {
        return again("no verdict has been recorded".to_string());
    };
    if newest.head() != head {
        return again(format!("the newest verdict is for another head ({})", newest.head()));
    }
    if newest.body.diff_sha256 != diff_sha256 {
        return again("the diff has changed since the newest verdict".to_string());
    }
    if let Some(stray) = newest
        .body
        .findings
        .items
        .iter()
        .map(|i| i.file.as_str())
        .find(|f| !f.is_empty() && !files.iter().any(|x| x == f))
    {
        return again(format!("the newest verdict cites {stray}, which the pull request does not change"));
    }
    if let Some(unread) = comments.iter().find(|c| c.body.contains(REBUTTAL_MARK) && c.created_ms >= newest.issued_ms) {
        return again(format!("rebuttal comment {} was posted after the newest verdict", unread.id));
    }
    Reuse::Reuse { receipt: newest.digest.clone() }
}
