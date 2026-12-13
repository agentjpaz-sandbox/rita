//! One JSON vocabulary for every forge operation, so a caller in any language can drive a
//! [`Forge`]: `op` names a trait method, `args` carries its arguments. Used by the plugin's
//! `invoke` actions and by the `fake-forge` binary.

use crate::types::*;
use crate::Forge;
use serde::de::DeserializeOwned;
use serde_json::{json, Value};

/// The operations [`dispatch`] understands. Each is also an action in `plugin.toml`.
pub const OPS: &[&str] = &[
    "pr",
    "list_prs",
    "find_pr",
    "open_pr",
    "edit_pr",
    "set_draft",
    "diff",
    "files",
    "comments",
    "comment",
    "statuses",
    "set_status",
    "required_contexts",
    "has_ci_config",
    "branch",
    "branches",
    "reviews",
    "submit_review",
    "merge",
];

fn field<T: DeserializeOwned>(args: &Value, key: &str) -> Result<T> {
    let v = args.get(key).cloned().unwrap_or(Value::Null);
    serde_json::from_value(v).map_err(|e| ForgeError::new(ErrorKind::Invalid, format!("argument {key:?}: {e}")))
}

fn out<T: serde::Serialize>(v: T) -> Result<Value> {
    serde_json::to_value(v).map_err(|e| ForgeError::new(ErrorKind::Decode, e.to_string()))
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// Run one operation. `args.repo` is always `owner/name`.
pub fn dispatch(forge: &dyn Forge, op: &str, args: &Value) -> Result<Value> {
    let repo: Repo = field(args, "repo")?;
    let n = || field::<u64>(args, "n");
    let text = |key: &str| field::<String>(args, key);
    match op {
        "pr" => out(forge.pr(&repo, n()?)?),
        "list_prs" => {
            out(forge.list_prs(&repo, args.get("filter").map_or(Ok(PrFilter::Open), |_| field(args, "filter"))?)?)
        }
        "find_pr" => out(forge.find_pr(&repo, &text("head")?)?),
        "open_pr" => out(forge.open_pr(&repo, &field(args, "new")?)?),
        "edit_pr" => out(forge.edit_pr(&repo, n()?, &field(args, "patch")?)?),
        "set_draft" => out(forge.set_draft(&repo, n()?, field(args, "draft")?)?),
        "diff" => {
            // `hex` is the exact bytes (hash these); `text` is a convenience and may be lossy.
            let bytes = forge.diff(&repo, n()?)?;
            Ok(json!({"hex": hex(&bytes), "text": String::from_utf8_lossy(&bytes), "bytes": bytes.len()}))
        }
        "files" => out(forge.files(&repo, n()?)?),
        "comments" => out(forge.comments(&repo, n()?)?),
        "comment" => out(forge.comment(&repo, n()?, &text("body")?)?),
        "statuses" => out(forge.statuses(&repo, &text("sha")?)?),
        "set_status" => out(forge.set_status(&repo, &text("sha")?, &field(args, "status")?)?),
        "required_contexts" => out(forge.required_contexts(&repo, &text("branch")?)?),
        "has_ci_config" => out(forge.has_ci_config(&repo, &text("reference")?)?),
        "branch" => out(forge.branch(&repo, &text("name")?)?),
        "branches" => out(forge.branches(&repo)?),
        "reviews" => out(forge.reviews(&repo, n()?)?),
        "submit_review" => out(forge.submit_review(&repo, n()?, &field(args, "review")?)?),
        "merge" => out(forge.merge(&repo, n()?, &field(args, "merge")?)?),
        _ => Err(ForgeError::new(ErrorKind::Unsupported, format!("no forge operation {op:?}"))),
    }
}
