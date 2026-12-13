//! The forge interface: one trait over pull requests, commit statuses, branches, diffs and reviews,
//! with three implementations.
//!
//! - [`FakeForge`]: in memory, deterministic, scriptable. Every test uses it.
//! - [`Gitea`] and [`GitHub`]: REST over a small blocking HTTP client. The base URL and the token
//!   come from the caller's configuration; nothing is built in.
//!
//! Rules the trait encodes, so a caller cannot get them wrong:
//! - a list that could not be read to its end is an error ([`ErrorKind::Partial`]), never a short list;
//! - a merge always names the head commit it expects ([`Merge::pinned`]) and is confirmed at source;
//! - [`Forge::set_status`] is an error unless the forge confirms it created the status;
//! - timestamps are UTC milliseconds parsed from a value with an offset, or the call fails.

pub mod fake;
pub mod gitea;
pub mod github;
pub mod http;
pub mod rpc;
pub mod shim;
pub mod types;

pub use fake::{Effect, FakeForge, Fault};
pub use gitea::Gitea;
pub use github::GitHub;
pub use types::*;

/// What every forge can do for rita. All methods block.
pub trait Forge: Send + Sync {
    /// A short name for this forge instance, for logs and receipts (`fake`, `gitea`, `github`).
    fn id(&self) -> &str;

    // Pull requests.
    fn pr(&self, repo: &Repo, n: u64) -> Result<Pr>;
    /// Every pull request matching the filter, fully paged.
    fn list_prs(&self, repo: &Repo, filter: PrFilter) -> Result<Vec<Pr>>;
    /// The open pull request whose head branch is `head`, if there is exactly one.
    fn find_pr(&self, repo: &Repo, head: &str) -> Result<Option<Pr>> {
        let mut found: Vec<Pr> =
            self.list_prs(repo, PrFilter::Open)?.into_iter().filter(|p| p.head_ref == head).collect();
        match found.len() {
            0 => Ok(None),
            1 => Ok(found.pop()),
            n => Err(ForgeError::new(ErrorKind::Refused, format!("{n} open pull requests have the head {head:?}"))),
        }
    }
    fn open_pr(&self, repo: &Repo, new: &NewPr) -> Result<Pr>;
    fn edit_pr(&self, repo: &Repo, n: u64, patch: &PrPatch) -> Result<Pr>;
    fn set_draft(&self, repo: &Repo, n: u64, draft: bool) -> Result<()>;
    /// The pull request's diff, byte for byte as the forge serves it.
    fn diff(&self, repo: &Repo, n: u64) -> Result<Vec<u8>>;
    /// The paths the pull request changes, fully paged.
    fn files(&self, repo: &Repo, n: u64) -> Result<Vec<String>>;
    /// Every comment on the pull request, oldest first, fully paged.
    fn comments(&self, repo: &Repo, n: u64) -> Result<Vec<Comment>>;
    fn comment(&self, repo: &Repo, n: u64, body: &str) -> Result<Comment>;

    // Commit statuses.
    /// Every status and check run recorded for the commit, fully paged. Not reduced: a context may
    /// appear many times; the caller picks the newest.
    fn statuses(&self, repo: &Repo, sha: &str) -> Result<Vec<Check>>;
    /// Publish one status. `Ok` only when the forge confirmed it created the status.
    fn set_status(&self, repo: &Repo, sha: &str, status: &NewStatus) -> Result<()>;
    /// The contexts branch protection requires on `branch`. `None` when the branch has no
    /// protection or requires no status checks.
    fn required_contexts(&self, repo: &Repo, branch: &str) -> Result<Option<Vec<String>>>;
    /// True when the repository has CI workflow files at `reference`.
    fn has_ci_config(&self, repo: &Repo, reference: &str) -> Result<bool>;

    // Branches.
    fn branch(&self, repo: &Repo, name: &str) -> Result<Option<Branch>>;
    fn branches(&self, repo: &Repo) -> Result<Vec<Branch>>;

    // Reviews.
    fn reviews(&self, repo: &Repo, n: u64) -> Result<Vec<Review>>;
    fn submit_review(&self, repo: &Repo, n: u64, review: &NewReview) -> Result<Review>;

    // Merge.
    /// Merge exactly `merge.expected_head()`. Implementations re-read the pull request after the
    /// forge answers: an accepted request that did not land is [`ErrorKind::NotLanded`].
    fn merge(&self, repo: &Repo, n: u64, merge: &Merge) -> Result<Merged>;
}

/// Reduce a status list to the newest entry per context. "Newest" is the largest timestamp; with
/// equal or missing timestamps, the later entry in the list.
pub fn newest_per_context(checks: &[Check]) -> Vec<Check> {
    let mut out: Vec<Check> = Vec::new();
    for c in checks {
        match out.iter_mut().find(|o| o.context == c.context) {
            Some(o) => {
                if c.at_ms.unwrap_or(i64::MIN) >= o.at_ms.unwrap_or(i64::MIN) {
                    *o = c.clone();
                }
            }
            None => out.push(c.clone()),
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn check(context: &str, state: CheckState, at: Option<i64>) -> Check {
        Check {
            context: context.into(),
            state,
            description: String::new(),
            target_url: String::new(),
            at_ms: at,
            source: CheckSource::Status,
        }
    }

    #[test]
    fn newest_status_per_context_wins_whatever_the_order() {
        let list = [
            check("ci", CheckState::Success, Some(20)),
            check("ci", CheckState::Failure, Some(10)),
            check("lint", CheckState::Pending, None),
            check("lint", CheckState::Success, None),
        ];
        let got = newest_per_context(&list);
        assert_eq!(got.len(), 2);
        assert_eq!(got[0].state, CheckState::Success);
        assert_eq!(got[1].state, CheckState::Success);
        // Seeded red: an older success does not hide a newer failure.
        let list = [check("ci", CheckState::Success, Some(10)), check("ci", CheckState::Failure, Some(20))];
        assert_eq!(newest_per_context(&list)[0].state, CheckState::Failure);
    }
}
