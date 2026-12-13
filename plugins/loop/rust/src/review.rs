//! The REVIEW stage's two reviewers that check a signature.
//!
//! - [`PluginReviewer`]: runs the `review` plugin through the daemon (`review.run`, see
//!   `rita_gate::invoke`) on the diff from the run's base to the tree under review, and
//!   verifies the signed `receipt/v1` it returns.
//! - [`Checked`]: wraps a command adapter. With a trust store configured, an adapter's answer
//!   counts only when it carries a `receipt` that verifies; a bare claim of a verdict is refused.
//!
//! Verification is the gate's (`rita_gate::receipt::authenticate`): the key comes from the
//! operator's trust store (`review_trusted_keys`), never from the receipt; the digest and the
//! Ed25519 signature are checked over the canonical body; a fake-engine review is refused unless
//! the test-only `review_allow_fake_engine` is set. Then the receipt must name exactly this tree
//! (`subject.head_sha`) and exactly this diff (`diff_sha256`).

use crate::adapters::{ReviewReceipt, ReviewRequest, Reviewer};
use rita_gate::invoke::{self, ReviewCall, Via};
use rita_gate::receipt::{authenticate, sha256_hex, Keyring, Verdict};
use serde_json::Value;
use std::path::Path;
use std::time::Duration;

/// The trust store from `[config.loop]`: `review_trusted_keys` (a list of base64 public keys, or a
/// table of key id to key) and `review_allow_fake_engine`. `Ok(None)` when no key is configured.
pub fn keyring(keys: &Value, allow_fake_engine: bool) -> Result<Option<Keyring>, String> {
    let bad = || {
        "review_trusted_keys must be a list of base64 public keys, or a table of key id to base64 public key. Fix: set it in [config.loop]".to_string()
    };
    let mut ring = Keyring { allow_fake_engine, ..Keyring::default() };
    match keys {
        Value::Null => return Ok(None),
        Value::Array(list) => {
            for k in list {
                ring = ring.with(k.as_str().ok_or_else(bad)?);
            }
        }
        Value::Object(map) => {
            for (id, k) in map {
                ring.keys.insert(id.clone(), k.as_str().ok_or_else(bad)?.to_string());
            }
        }
        _ => return Err(bad()),
    }
    if ring.keys.is_empty() {
        return Err(bad());
    }
    Ok(Some(ring))
}

/// The diff a review of `tree` covers: from the run's base commit to the tree, as git prints it.
pub fn diff_of(workspace: &Path, base: &str, tree: &str) -> Result<Vec<u8>, String> {
    let hex = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_hexdigit());
    if !hex(base) || !hex(tree) {
        return Err("the base and the tree must be object ids".into());
    }
    // Exact bytes: stdout alone (the review hashes what it is given), stderr only for the message.
    let out = std::process::Command::new("git")
        .args(["diff", "--no-ext-diff", "--no-textconv", "--no-color", base, tree, "--"])
        .current_dir(workspace)
        .stdin(std::process::Stdio::null())
        .output()
        .map_err(|e| format!("git could not start: {e}"))?;
    if !out.status.success() {
        return Err(format!("git diff failed: {}", String::from_utf8_lossy(&out.stderr).trim()));
    }
    Ok(out.stdout)
}

/// Verify a receipt and turn it into what the machine needs. Every refusal says why.
pub fn check_receipt(receipt: &Value, keys: &Keyring, tree: &str, diff: &[u8]) -> Result<ReviewReceipt, String> {
    let v = authenticate(receipt, keys).map_err(|e| {
        format!("the review receipt was refused: {e}. Fix: the reviewer must sign with a key in review_trusted_keys")
    })?;
    if v.head() != tree {
        return Err(format!("the review receipt is for {}, not the tree under review {tree}", v.head()));
    }
    let expected = sha256_hex(diff);
    if v.body.diff_sha256 != expected {
        return Err(format!(
            "the review receipt covers another diff ({}), not this run's ({expected})",
            v.body.diff_sha256
        ));
    }
    Ok(ReviewReceipt {
        digest: v.digest.clone(),
        subject_tree: tree.to_string(),
        verdict: match v.body.verdict {
            Verdict::Clean => "clean",
            Verdict::Blocking => "blocking",
        }
        .into(),
        same_family_as_writer: false,
        summary: String::new(),
        receipt: Some(receipt.clone()),
    })
}

/// The `review` plugin, through the core.
pub struct PluginReviewer {
    pub via: Via,
    pub plugin: String,
    pub keys: Keyring,
    pub tier: String,
    pub timeout_secs: u64,
}

impl Reviewer for PluginReviewer {
    fn review(&mut self, req: &ReviewRequest) -> Result<Option<ReviewReceipt>, String> {
        let diff = diff_of(&req.workspace, &req.base_sha, &req.tree_sha)?;
        let session = format!("loop:{}", req.run);
        let call = ReviewCall {
            plugin: &self.plugin,
            diff: &diff,
            scratch: &req.artifacts,
            head_sha: &req.tree_sha,
            base_sha: &req.base_sha,
            repo: "",
            pr: None,
            tier: &self.tier,
            author_session: &session,
        };
        let answer = invoke::review(&self.via, &call, Duration::from_secs(self.timeout_secs))?;
        let Some(receipt) = answer.receipt else {
            // No verdict: nothing to review, incomplete, or a bad request. Never clean.
            if answer.exit_code == 2 {
                return Ok(None);
            }
            return Err(format!("the review plugin exited {} with no receipt: {}", answer.exit_code, answer.error));
        };
        let mut checked = check_receipt(&receipt, &self.keys, &req.tree_sha, &diff)?;
        let tier = receipt["body"]["tier"].as_str().unwrap_or_default();
        if tier != self.tier {
            return Err(format!("the review ran at tier {tier:?}, not the {:?} review_tier asks for", self.tier));
        }
        checked.summary = answer.blocking.join("; ");
        Ok(Some(checked))
    }
}

/// A command adapter whose answers must carry a receipt that verifies.
pub struct Checked<R> {
    pub inner: R,
    pub keys: Keyring,
}

impl<R: Reviewer> Reviewer for Checked<R> {
    fn review(&mut self, req: &ReviewRequest) -> Result<Option<ReviewReceipt>, String> {
        let Some(claimed) = self.inner.review(req)? else { return Ok(None) };
        let Some(receipt) = claimed.receipt.as_ref() else {
            return Err("the reviewer adapter answered without a signed receipt. Fix: return the review plugin's receipt/v1 as `receipt`, or use review_plugin".into());
        };
        let diff = diff_of(&req.workspace, &req.base_sha, &req.tree_sha)?;
        let mut checked = check_receipt(receipt, &self.keys, &req.tree_sha, &diff)?;
        checked.summary = claimed.summary;
        checked.same_family_as_writer = claimed.same_family_as_writer;
        Ok(Some(checked))
    }
}
