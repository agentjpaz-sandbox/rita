//! Grants: operator-issued, scoped, time-boxed exceptions. A rule that names a grant asks instead
//! of denying; an active grant lets the call through and the audit record says `granted`.
//! Agents can never grant: [`ensure_operator`] refuses anything that is not a person at a terminal,
//! and a core policy rule denies the grant command to agent tool calls.

use crate::receipts::Signer;
use crate::util::sha256_hex;
use rita_store::{Grant, Store, StoreError};
use serde_json::json;

/// No grant outlives this.
pub const MAX_MS: i64 = 8 * 3_600_000;

#[derive(Debug, Clone, PartialEq)]
pub enum Scope {
    /// Until the session ends (and never past [`MAX_MS`]).
    Session(String),
    /// For a duration, for every session.
    For(i64),
}

fn live(g: &Grant, now_ms: i64) -> bool {
    g.status == "active" && g.expires_ms.is_some_and(|e| e > now_ms)
}

/// The grant's status as a person reads it: an active grant past its time is `expired`.
pub fn display_status(g: &Grant, now_ms: i64) -> &str {
    if g.status == "active" && !live(g, now_ms) {
        "expired"
    } else {
        &g.status
    }
}

/// The active grant `name` usable by this session, if any.
pub fn active(store: &dyn Store, name: &str, session: &str, now_ms: i64) -> Result<Option<Grant>, StoreError> {
    Ok(store
        .grant_list(Some("active"))?
        .into_iter()
        .find(|g| g.name == name && live(g, now_ms) && g.session.as_deref().is_none_or(|s| s == session)))
}

fn new_id(store: &dyn Store, name: &str, session: &str, now_ms: i64) -> Result<String, StoreError> {
    for salt in 0..1000 {
        let id = sha256_hex(format!("{name}|{session}|{now_ms}|{salt}").as_bytes())[..8].to_string();
        if store.grant_get(&id)?.is_none() {
            return Ok(id);
        }
    }
    Err(StoreError("could not allocate a grant id".into()))
}

/// Open a pending request (or return the one already open for this name and session).
pub fn request(
    store: &dyn Store,
    name: &str,
    session: &str,
    rule: &str,
    reason: &str,
    now_ms: i64,
) -> Result<Grant, StoreError> {
    if let Some(g) =
        store.grant_list(Some("pending"))?.into_iter().find(|g| g.name == name && g.session.as_deref() == Some(session))
    {
        return Ok(g);
    }
    let g = Grant {
        id: new_id(store, name, session, now_ms)?,
        name: name.into(),
        session: Some(session.into()),
        status: "pending".into(),
        rule: rule.into(),
        reason: reason.into(),
        requested_ms: now_ms,
        ..Grant::default()
    };
    store.grant_put(&g)?;
    Ok(g)
}

/// Approve a pending request by id, or pre-approve by grant name. Only ever called for an operator.
pub fn approve(
    store: &dyn Store,
    signer: &Signer,
    id_or_name: &str,
    scope: Option<Scope>,
    by: &str,
    now_ms: i64,
) -> Result<Grant, String> {
    let e = |x: StoreError| x.to_string();
    let mut g = match store.grant_get(id_or_name).map_err(e)? {
        Some(g) if g.status == "pending" => g,
        Some(g) => return Err(format!("grant {} is {}, not pending.", g.id, display_status(&g, now_ms))),
        None => Grant {
            id: new_id(store, id_or_name, "", now_ms).map_err(e)?,
            name: id_or_name.into(),
            status: "pending".into(),
            reason: "pre-approved by the operator".into(),
            requested_ms: now_ms,
            ..Grant::default()
        },
    };
    // Default scope: the session that asked; a pre-approval needs an explicit scope.
    let scope = match (scope, &g.session) {
        (Some(s), _) => s,
        (None, Some(session)) => Scope::Session(session.clone()),
        (None, None) => return Err("say how long: --for <duration> (8h at most) or --session <id>.".into()),
    };
    let ttl = match scope {
        Scope::Session(s) => {
            g.session = Some(s);
            MAX_MS
        }
        Scope::For(ms) if ms <= 0 => return Err("the duration must be positive.".into()),
        Scope::For(ms) => {
            g.session = None;
            ms.min(MAX_MS)
        }
    };
    g.status = "active".into();
    g.decided_ms = Some(now_ms);
    g.expires_ms = Some(now_ms + ttl);
    g.decided_by = by.into();
    let body = json!({"id": g.id, "name": g.name, "session": g.session, "expires_ms": g.expires_ms, "by": by});
    let receipt = signer.sign("grant_approved", g.id.as_bytes(), body, now_ms);
    g.receipt = serde_json::to_string(&receipt).unwrap_or_default();
    store.grant_put(&g).map_err(e)?;
    Ok(g)
}

/// Refuse a pending request.
pub fn deny(store: &dyn Store, id: &str, by: &str, now_ms: i64) -> Result<Grant, String> {
    let mut g = store.grant_get(id).map_err(|e| e.to_string())?.ok_or_else(|| format!("no grant with id {id}."))?;
    if g.status != "pending" {
        return Err(format!("grant {} is {}, not pending.", g.id, display_status(&g, now_ms)));
    }
    g.status = "denied".into();
    g.decided_ms = Some(now_ms);
    g.decided_by = by.into();
    store.grant_put(&g).map_err(|e| e.to_string())?;
    Ok(g)
}

/// Revoke one grant by id, or every pending and active grant with `all`. Returns what was revoked.
pub fn revoke(store: &dyn Store, which: &str, by: &str, now_ms: i64) -> Result<Vec<Grant>, StoreError> {
    let mut out = Vec::new();
    for mut g in store.grant_list(None)? {
        let open = g.status == "pending" || live(&g, now_ms);
        if open && (which == "all" || g.id == which) {
            g.status = "revoked".into();
            g.decided_ms = Some(now_ms);
            g.decided_by = by.into();
            store.grant_put(&g)?;
            out.push(g);
        }
    }
    Ok(out)
}

/// At session end: session-scoped grants and that session's pending requests are closed.
pub fn end_session(store: &dyn Store, session: &str, now_ms: i64) -> Result<(), StoreError> {
    for mut g in store.grant_list(None)? {
        if g.session.as_deref() == Some(session) && (g.status == "pending" || g.status == "active") {
            g.status = "revoked".into();
            g.decided_ms = Some(now_ms);
            g.decided_by = "session_end".into();
            store.grant_put(&g)?;
        }
    }
    Ok(())
}

/// Environment variables that mark an agent's session. A process that has one is not the operator.
pub const AGENT_MARKERS: &[&str] = &["RITA_AGENT_SESSION", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CODEX_SANDBOX"];

/// Approving, denying and revoking need a person at a terminal: stdin must be a TTY and the
/// process must not sit inside an agent's session. There is no override.
pub fn ensure_operator(stdin_is_tty: bool, env: &dyn Fn(&str) -> Option<String>) -> Result<(), String> {
    if let Some(marker) = AGENT_MARKERS.iter().find(|m| env(m).is_some_and(|v| !v.is_empty())) {
        return Err(format!(
            "this is an agent session ({marker} is set). Only the operator issues grants: run this in your own terminal."
        ));
    }
    if !stdin_is_tty {
        return Err(
            "grants are approved from an operator terminal; stdin is not a TTY. Run this in your own terminal.".into(),
        );
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use rita_store::sqlite::SqliteStore;

    fn setup() -> (SqliteStore, Signer) {
        (SqliteStore::memory().unwrap(), Signer::from_seed([1; 32]))
    }

    #[test]
    fn request_approve_use_expire() {
        let (s, signer) = setup();
        assert!(active(&s, "deploy", "s1", 0).unwrap().is_none());
        let pending = request(&s, "deploy", "s1", "no-deploy", "why", 100).unwrap();
        assert_eq!(request(&s, "deploy", "s1", "no-deploy", "why", 101).unwrap().id, pending.id);
        let g = approve(&s, &signer, &pending.id, Some(Scope::For(1000)), "operator", 200).unwrap();
        assert_eq!(g.expires_ms, Some(1200));
        assert!(active(&s, "deploy", "s1", 300).unwrap().is_some());
        assert!(active(&s, "deploy", "another-session", 300).unwrap().is_some());
        assert!(active(&s, "other", "s1", 300).unwrap().is_none());
        // Seeded red: after expiry the grant no longer counts.
        assert!(active(&s, "deploy", "s1", 1200).unwrap().is_none());
        assert_eq!(display_status(&s.grant_get(&g.id).unwrap().unwrap(), 1200), "expired");
        let receipt: crate::receipts::Receipt = serde_json::from_str(&g.receipt).unwrap();
        assert!(receipt.verify(Some(g.id.as_bytes())));
    }

    #[test]
    fn session_scope_and_the_eight_hour_cap() {
        let (s, signer) = setup();
        let p = request(&s, "deploy", "s1", "r", "", 0).unwrap();
        let g = approve(&s, &signer, &p.id, None, "operator", 0).unwrap();
        assert_eq!(g.session.as_deref(), Some("s1"));
        assert!(active(&s, "deploy", "s1", 1).unwrap().is_some());
        assert!(active(&s, "deploy", "s2", 1).unwrap().is_none());
        end_session(&s, "s1", 2).unwrap();
        assert!(active(&s, "deploy", "s1", 3).unwrap().is_none());

        let long = approve(&s, &signer, "deploy", Some(Scope::For(100 * 3_600_000)), "operator", 0).unwrap();
        assert_eq!(long.expires_ms, Some(MAX_MS));
        assert!(approve(&s, &signer, "deploy", None, "operator", 0).unwrap_err().contains("--for"));
        assert!(approve(&s, &signer, &long.id, None, "operator", 0).unwrap_err().contains("not pending"));
    }

    #[test]
    fn revoke_and_deny() {
        let (s, signer) = setup();
        let a = approve(&s, &signer, "x", Some(Scope::For(5000)), "operator", 0).unwrap();
        let p = request(&s, "y", "s1", "r", "", 0).unwrap();
        assert_eq!(deny(&s, &p.id, "operator", 1).unwrap().status, "denied");
        assert_eq!(revoke(&s, &a.id, "operator", 1).unwrap().len(), 1);
        assert!(active(&s, "x", "s1", 2).unwrap().is_none());
        assert!(revoke(&s, "all", "operator", 3).unwrap().is_empty());
    }

    /// Seeded red: an agent session or a pipe is never the operator.
    #[test]
    fn only_an_operator_terminal_may_decide() {
        let none = |_: &str| None;
        assert!(ensure_operator(true, &none).is_ok());
        assert!(ensure_operator(false, &none).unwrap_err().contains("not a TTY"));
        let agent = |k: &str| (k == "CLAUDECODE").then(|| "1".to_string());
        assert!(ensure_operator(true, &agent).unwrap_err().contains("agent session"));
    }
}
