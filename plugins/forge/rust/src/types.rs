//! The forge vocabulary shared by every implementation. Nothing here knows about a particular forge.

use serde::{Deserialize, Serialize};
use std::fmt;

/// Why a forge call did not produce an answer. A caller can match on `kind`; `message` is for people.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ForgeError {
    pub kind: ErrorKind,
    pub message: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ErrorKind {
    /// The repository, pull request, branch or commit does not exist.
    NotFound,
    /// The forge refused the token (401 or 403).
    Denied,
    /// A list could not be read to its end. A short list is never returned in its place.
    Partial,
    /// The head of the pull request is not the commit the caller expected.
    HeadMismatch,
    /// The forge accepted a merge request but the pull request is not merged at source.
    NotLanded,
    /// The forge refused the change (not mergeable, validation failed, conflict).
    Refused,
    /// Any other HTTP status.
    Http,
    /// The connection failed or timed out.
    Transport,
    /// The forge's answer could not be read as what was asked for.
    Decode,
    /// The arguments or the configuration are wrong.
    Invalid,
    /// This forge cannot do this.
    Unsupported,
}

impl ForgeError {
    pub fn new(kind: ErrorKind, message: impl Into<String>) -> ForgeError {
        ForgeError { kind, message: message.into() }
    }
}

impl fmt::Display for ForgeError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{:?}: {}", self.kind, self.message)
    }
}

impl std::error::Error for ForgeError {}

pub type Result<T> = std::result::Result<T, ForgeError>;

pub(crate) fn invalid<T>(message: impl Into<String>) -> Result<T> {
    Err(ForgeError::new(ErrorKind::Invalid, message))
}

/// `owner/name`. Both parts are checked so they can be placed in a URL path as they are.
#[derive(Debug, Clone, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(try_from = "String", into = "String")]
pub struct Repo {
    pub owner: String,
    pub name: String,
}

fn safe_segment(s: &str) -> bool {
    !s.is_empty()
        && s != "."
        && s != ".."
        && !s.starts_with('-')
        && s.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.'))
}

impl Repo {
    pub fn parse(s: &str) -> Result<Repo> {
        match s.split_once('/') {
            Some((owner, name)) if safe_segment(owner) && safe_segment(name) => {
                Ok(Repo { owner: owner.to_string(), name: name.to_string() })
            }
            _ => invalid(format!("{s:?} is not a repository in the form owner/name")),
        }
    }
}

impl TryFrom<String> for Repo {
    type Error = ForgeError;
    fn try_from(s: String) -> Result<Repo> {
        Repo::parse(&s)
    }
}

impl From<Repo> for String {
    fn from(r: Repo) -> String {
        r.to_string()
    }
}

impl fmt::Display for Repo {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}/{}", self.owner, self.name)
    }
}

/// A commit id as the caller must write it: 7 to 64 hex digits. Branch names are never accepted
/// where a commit is meant.
pub fn check_sha(sha: &str) -> Result<()> {
    if (7..=64).contains(&sha.len()) && sha.chars().all(|c| c.is_ascii_hexdigit()) {
        Ok(())
    } else {
        invalid(format!("{sha:?} is not a commit id"))
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PrState {
    Open,
    Closed,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Pr {
    pub number: u64,
    pub title: String,
    pub body: String,
    pub state: PrState,
    pub draft: bool,
    pub merged: bool,
    pub head_ref: String,
    pub head_sha: String,
    pub base_ref: String,
    /// Absent when the forge does not report it.
    #[serde(default)]
    pub base_sha: Option<String>,
    /// Absent in list answers on some forges.
    #[serde(default)]
    pub changed_files: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct NewPr {
    pub title: String,
    #[serde(default)]
    pub body: String,
    pub head: String,
    pub base: String,
    /// Honoured per forge: a flag on GitHub, a `Draft: ` title prefix on Gitea.
    #[serde(default)]
    pub draft: bool,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct PrPatch {
    #[serde(default)]
    pub title: Option<String>,
    #[serde(default)]
    pub body: Option<String>,
    #[serde(default)]
    pub state: Option<PrState>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PrFilter {
    Open,
    Closed,
    All,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Comment {
    pub id: u64,
    pub body: String,
    pub author: String,
    /// Milliseconds since the Unix epoch, UTC. A forge timestamp without an offset is an error.
    pub created_ms: i64,
}

/// The state of one check on a commit, unified over commit statuses and check runs.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CheckState {
    Pending,
    Success,
    Failure,
    Error,
    Skipped,
}

impl CheckState {
    /// Read a forge's word for a state. An unknown word is `Error`, never a pass.
    pub fn from_forge(word: &str) -> CheckState {
        match word.to_ascii_lowercase().as_str() {
            "success" => CheckState::Success,
            "skipped" | "neutral" => CheckState::Skipped,
            "pending" | "queued" | "in_progress" | "running" | "waiting" | "requested" | "expected" => {
                CheckState::Pending
            }
            "failure" | "failed" | "timed_out" | "cancelled" | "action_required" | "startup_failure" => {
                CheckState::Failure
            }
            _ => CheckState::Error,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            CheckState::Pending => "pending",
            CheckState::Success => "success",
            CheckState::Failure => "failure",
            CheckState::Error => "error",
            CheckState::Skipped => "skipped",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CheckSource {
    Status,
    CheckRun,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Check {
    pub context: String,
    pub state: CheckState,
    #[serde(default)]
    pub description: String,
    #[serde(default)]
    pub target_url: String,
    /// When the forge recorded it, if it said. Used to pick the newest per context.
    #[serde(default)]
    pub at_ms: Option<i64>,
    pub source: CheckSource,
}

/// The states a caller may publish. `skipped` cannot be published.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum StatusState {
    Pending,
    Success,
    Failure,
    Error,
}

impl StatusState {
    pub fn as_str(self) -> &'static str {
        match self {
            StatusState::Pending => "pending",
            StatusState::Success => "success",
            StatusState::Failure => "failure",
            StatusState::Error => "error",
        }
    }

    pub fn check(self) -> CheckState {
        CheckState::from_forge(self.as_str())
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct NewStatus {
    pub context: String,
    pub state: StatusState,
    #[serde(default)]
    pub description: String,
    #[serde(default)]
    pub target_url: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Branch {
    pub name: String,
    pub sha: String,
    #[serde(default)]
    pub protected: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ReviewState {
    Approved,
    ChangesRequested,
    Commented,
    Pending,
    Dismissed,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Review {
    pub id: u64,
    pub author: String,
    pub state: ReviewState,
    #[serde(default)]
    pub body: String,
    /// The commit the review was written against.
    #[serde(default)]
    pub commit_sha: String,
    #[serde(default)]
    pub submitted_ms: Option<i64>,
}

/// What a caller may submit. `Pending` and `Dismissed` are forge-side states, not submissions.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ReviewEvent {
    Approve,
    RequestChanges,
    Comment,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct NewReview {
    pub event: ReviewEvent,
    #[serde(default)]
    pub body: String,
    /// The commit the review is about. Mandatory: a review that names no commit proves nothing.
    pub commit_sha: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MergeMethod {
    #[default]
    Squash,
    Merge,
    Rebase,
}

/// A merge request. There is no way to build one without the head commit the caller reviewed:
/// the field is private to construction by [`Merge::pinned`] and checked when deserialised.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(try_from = "MergeWire")]
pub struct Merge {
    expected_head: String,
    #[serde(default)]
    pub method: MergeMethod,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub message: String,
    #[serde(default)]
    pub delete_branch: bool,
}

#[derive(Deserialize)]
struct MergeWire {
    expected_head: String,
    #[serde(default)]
    method: MergeMethod,
    #[serde(default)]
    title: String,
    #[serde(default)]
    message: String,
    #[serde(default)]
    delete_branch: bool,
}

impl TryFrom<MergeWire> for Merge {
    type Error = ForgeError;
    fn try_from(w: MergeWire) -> Result<Merge> {
        let mut m = Merge::pinned(&w.expected_head)?;
        m.method = w.method;
        m.title = w.title;
        m.message = w.message;
        m.delete_branch = w.delete_branch;
        Ok(m)
    }
}

impl Merge {
    /// A squash merge of exactly `expected_head`. If the pull request's head is anything else when
    /// the merge runs, the merge is refused with [`ErrorKind::HeadMismatch`].
    pub fn pinned(expected_head: &str) -> Result<Merge> {
        check_sha(expected_head)?;
        Ok(Merge {
            expected_head: expected_head.to_string(),
            method: MergeMethod::Squash,
            title: String::new(),
            message: String::new(),
            delete_branch: false,
        })
    }

    pub fn expected_head(&self) -> &str {
        &self.expected_head
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Merged {
    /// The merge commit, when the forge reported one.
    #[serde(default)]
    pub sha: Option<String>,
    /// True when the forge said the pull request was merged before this call and that was
    /// confirmed at source.
    #[serde(default)]
    pub already_merged: bool,
    /// True when the head branch was asked to be deleted and the forge confirmed it.
    #[serde(default)]
    pub branch_deleted: bool,
}

/// Parse an RFC 3339 timestamp to milliseconds since the Unix epoch. A timestamp without `Z` or a
/// numeric offset is rejected: guessing a zone would let an ordering rule pass on a wrong clock.
pub fn parse_time_ms(s: &str) -> Result<i64> {
    let bad = || ForgeError::new(ErrorKind::Decode, format!("{s:?} is not an RFC 3339 timestamp with an offset"));
    let b = s.as_bytes();
    if b.len() < 20 || !s.is_ascii() || b[4] != b'-' || b[7] != b'-' || !matches!(b[10], b'T' | b't' | b' ') {
        return Err(bad());
    }
    let num = |from: usize, to: usize| s.get(from..to).and_then(|t| t.parse::<i64>().ok()).ok_or_else(bad);
    let (year, month, day) = (num(0, 4)?, num(5, 7)?, num(8, 10)?);
    if b[13] != b':' || b[16] != b':' {
        return Err(bad());
    }
    let (hour, minute, second) = (num(11, 13)?, num(14, 16)?, num(17, 19)?);
    if !(1..=12).contains(&month) || !(1..=31).contains(&day) || hour > 23 || minute > 59 || second > 60 {
        return Err(bad());
    }
    let mut i = 19;
    let mut millis = 0i64;
    if b[i] == b'.' {
        let start = i + 1;
        i = start;
        while i < b.len() && b[i].is_ascii_digit() {
            i += 1;
        }
        if i == start {
            return Err(bad());
        }
        let frac = format!("{:0<3}", &s[start..i]);
        millis = frac[..3].parse().map_err(|_| bad())?;
    }
    let offset_s = match b.get(i) {
        Some(b'Z') | Some(b'z') if i + 1 == b.len() => 0,
        Some(sign @ (b'+' | b'-')) if i + 6 == b.len() && b[i + 3] == b':' => {
            let (h, m) = (num(i + 1, i + 3)?, num(i + 4, i + 6)?);
            if h > 23 || m > 59 {
                return Err(bad());
            }
            (h * 3600 + m * 60) * if *sign == b'+' { 1 } else { -1 }
        }
        _ => return Err(bad()),
    };
    // Days from the civil date (proleptic Gregorian).
    let y = if month <= 2 { year - 1 } else { year };
    let era = y.div_euclid(400);
    let yoe = y.rem_euclid(400);
    let doy = (153 * (if month > 2 { month - 3 } else { month + 9 }) + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    let days = era * 146_097 + doe - 719_468;
    Ok((days * 86_400 + hour * 3600 + minute * 60 + second - offset_s) * 1000 + millis)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn repo_parses_and_refuses_path_tricks() {
        assert_eq!(Repo::parse("acme/widgets").unwrap().to_string(), "acme/widgets");
        for bad in ["acme", "acme/", "/w", "a/b/c", "../x", "a/..", "a/b?x=1", "a b/c", "-a/b", "a/%2e"] {
            assert!(Repo::parse(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn timestamps_need_an_offset() {
        assert_eq!(parse_time_ms("1970-01-01T00:00:00Z").unwrap(), 0);
        assert_eq!(parse_time_ms("2026-12-12T00:00:00Z").unwrap(), 1_797_033_600_000);
        assert_eq!(parse_time_ms("2026-12-12T02:00:00+02:00").unwrap(), 1_797_033_600_000);
        assert_eq!(parse_time_ms("2026-12-11T19:00:00.250-05:00").unwrap(), 1_797_033_600_250);
        assert_eq!(parse_time_ms("2024-02-29T12:00:00Z").unwrap(), 1_709_208_000_000);
        // Seeded red: no zone, garbage, and out-of-range fields are errors, not guesses.
        for bad in
            ["2026-12-12T00:00:00", "2026-12-12", "yesterday", "2026-13-12T00:00:00Z", "2026-12-12T00:00:00+0200"]
        {
            assert!(parse_time_ms(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn a_merge_cannot_exist_without_a_head() {
        assert!(Merge::pinned("").is_err());
        assert!(Merge::pinned("main").is_err());
        assert!(serde_json::from_str::<Merge>(r#"{"method":"squash"}"#).is_err());
        assert!(serde_json::from_str::<Merge>(r#"{"expected_head":"main"}"#).is_err());
        let m: Merge = serde_json::from_str(r#"{"expected_head":"abc1234"}"#).unwrap();
        assert_eq!(m.expected_head(), "abc1234");
    }

    #[test]
    fn an_unknown_state_is_never_a_pass() {
        assert_eq!(CheckState::from_forge("warning"), CheckState::Error);
        assert_eq!(CheckState::from_forge("SUCCESS"), CheckState::Success);
        assert_eq!(CheckState::from_forge("cancelled"), CheckState::Failure);
    }
}
