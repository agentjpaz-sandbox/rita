//! The status publisher: a verdict receipt becomes a commit status on the head commit.
//!
//! There is deliberately no status for "the review did not run": a missing context is the signal,
//! and branch protection blocks on it. Only a receipt with a verdict can produce a status, and the
//! verdict type has two values.

use crate::receipt::{Verdict, Verified};
use rita_forge::{ErrorKind, Forge, ForgeError, NewStatus, Repo, StatusState};

/// The status a verdict stands for: clean is `success`, blocking is `failure`.
pub fn status_for(receipt: &Verified, context: &str) -> NewStatus {
    let (blocking, advisory) = (receipt.body.blocking(), receipt.body.advisory());
    let (state, description) = match receipt.body.verdict {
        Verdict::Blocking => (StatusState::Failure, format!("{} blocking finding(s); merge gated", blocking)),
        Verdict::Clean if advisory > 0 => {
            (StatusState::Success, format!("no blocking findings ({} advisory)", advisory))
        }
        Verdict::Clean => (StatusState::Success, "no blocking findings".to_string()),
    };
    NewStatus { context: context.to_string(), state, description, target_url: String::new() }
}

/// Publish the receipt's verdict on `head`. Refused when the receipt is for another commit: a
/// status must never be placed on a commit the review did not see.
pub fn publish(
    forge: &dyn Forge,
    repo: &Repo,
    head: &str,
    receipt: &Verified,
    context: &str,
) -> Result<NewStatus, ForgeError> {
    if receipt.head() != head {
        return Err(ForgeError::new(
            ErrorKind::Invalid,
            format!("the receipt is for {}, not the head {head}; no status published", receipt.head()),
        ));
    }
    if context.trim().is_empty() {
        return Err(ForgeError::new(ErrorKind::Invalid, "the status context is empty"));
    }
    let status = status_for(receipt, context);
    forge.set_status(repo, head, &status)?;
    Ok(status)
}
