//! Grant decisions as pure functions: given a grant and the operator's choice, what must the
//! grant read afterwards, or why is the choice refused. No clock, no store.

use crate::data::Grant;

/// The cap on any approval, session scope included.
pub const MAX_MS: i64 = 8 * 60 * 60 * 1000;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Scope {
    /// The asking session only, until it ends or the cap passes.
    Session,
    /// Every session, for this many milliseconds.
    Duration(i64),
}

/// A refused decision: the HTTP status and what to tell the operator.
pub type Refused = (u16, String);

/// `30m`, `2h`, `45s` or a bare number of milliseconds.
pub fn parse_duration(s: &str) -> Option<i64> {
    let s = s.trim();
    let (digits, unit) = match s.char_indices().find(|(_, c)| !c.is_ascii_digit()) {
        Some((i, _)) => s.split_at(i),
        None => (s, "ms"),
    };
    let n: i64 = digits.parse().ok()?;
    let per = match unit {
        "ms" => 1,
        "s" => 1000,
        "m" => 60_000,
        "h" => 3_600_000,
        _ => return None,
    };
    n.checked_mul(per)
}

pub fn expired(g: &Grant, now_ms: i64) -> bool {
    g.status == "active" && g.expires_ms.is_none_or(|e| e <= now_ms)
}

/// The stored status with expiry applied: an active grant past its expiry (or with none) reads `expired`.
pub fn state(g: &Grant, now_ms: i64) -> &str {
    if expired(g, now_ms) {
        "expired"
    } else {
        &g.status
    }
}

fn must_be(g: &Grant, want: &str, now_ms: i64, verb: &str) -> Result<(), Refused> {
    let is = state(g, now_ms);
    if is == want {
        return Ok(());
    }
    Err((409, format!("grant {} is {is}, so it cannot be {verb}. Only a {want} grant can.", g.id)))
}

pub fn approve(g: &Grant, scope: Scope, by: &str, now_ms: i64) -> Result<Grant, Refused> {
    must_be(g, "pending", now_ms, "approved")?;
    let mut out = g.clone();
    match scope {
        Scope::Session => {
            if g.session.as_deref().is_none_or(str::is_empty) {
                return Err((
                    400,
                    format!("grant {} was not asked by a session. Fix: approve it for a duration.", g.id),
                ));
            }
            out.expires_ms = Some(now_ms + MAX_MS);
        }
        Scope::Duration(ms) => {
            if ms <= 0 {
                return Err((400, "the duration must be more than zero. Fix: choose 30m, 1h, 2h or 8h.".into()));
            }
            if ms > MAX_MS {
                return Err((
                    400,
                    "a grant lasts 8 hours at most. Fix: choose a duration of 8h or less and approve again later if needed."
                        .into(),
                ));
            }
            out.session = None;
            out.expires_ms = Some(now_ms + ms);
        }
    }
    out.status = "active".into();
    out.decided_ms = Some(now_ms);
    out.decided_by = by.into();
    Ok(out)
}

pub fn deny(g: &Grant, by: &str, now_ms: i64) -> Result<Grant, Refused> {
    must_be(g, "pending", now_ms, "denied")?;
    Ok(Grant {
        status: "denied".into(),
        decided_ms: Some(now_ms),
        decided_by: by.into(),
        expires_ms: None,
        ..g.clone()
    })
}

pub fn revoke(g: &Grant, by: &str, now_ms: i64) -> Result<Grant, Refused> {
    must_be(g, "active", now_ms, "revoked")?;
    Ok(Grant { status: "revoked".into(), decided_ms: Some(now_ms), decided_by: by.into(), ..g.clone() })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pending() -> Grant {
        Grant {
            id: "g1".into(),
            name: "op-cli".into(),
            session: Some("s1".into()),
            status: "pending".into(),
            ..Default::default()
        }
    }

    #[test]
    fn durations_parse() {
        assert_eq!(parse_duration("30m"), Some(1_800_000));
        assert_eq!(parse_duration("8h"), Some(MAX_MS));
        assert_eq!(parse_duration("1500"), Some(1500));
        assert_eq!(parse_duration("45s"), Some(45_000));
        for bad in ["", "h", "1d", "-5m", "1.5h", "99999999999999999999h", "9223372036854775807h"] {
            assert_eq!(parse_duration(bad), None, "{bad}");
        }
    }

    #[test]
    fn approve_for_the_session_keeps_the_session_and_gets_the_cap() {
        let g = approve(&pending(), Scope::Session, "operator", 1000).unwrap();
        assert_eq!((g.status.as_str(), g.session.as_deref()), ("active", Some("s1")));
        assert_eq!(g.expires_ms, Some(1000 + MAX_MS));
        assert_eq!((g.decided_ms, g.decided_by.as_str()), (Some(1000), "operator"));
    }

    #[test]
    fn approve_for_a_duration_covers_every_session_until_expiry() {
        let g = approve(&pending(), Scope::Duration(1_800_000), "operator", 1000).unwrap();
        assert_eq!(g.session, None);
        assert_eq!(g.expires_ms.unwrap() - g.decided_ms.unwrap(), 1_800_000);
        assert_eq!(approve(&pending(), Scope::Duration(MAX_MS), "o", 0).unwrap().expires_ms, Some(MAX_MS));
    }

    /// Seeded red: nothing lasts longer than eight hours, and a zero or negative duration is not a grant.
    #[test]
    fn the_cap_is_eight_hours() {
        for ms in [MAX_MS + 1, 24 * 3_600_000, i64::MAX, 0, -1] {
            let (status, why) = approve(&pending(), Scope::Duration(ms), "o", 1000).unwrap_err();
            assert_eq!(status, 400, "{ms}");
            assert!(why.contains("Fix:"), "{why}");
        }
    }

    #[test]
    fn a_session_approval_needs_a_session() {
        let g = Grant { session: None, ..pending() };
        assert_eq!(approve(&g, Scope::Session, "o", 0).unwrap_err().0, 400);
    }

    #[test]
    fn only_pending_is_decided_and_only_active_is_revoked() {
        let active = approve(&pending(), Scope::Session, "o", 1000).unwrap();
        assert_eq!(approve(&active, Scope::Session, "o", 2000).unwrap_err().0, 409);
        assert_eq!(deny(&active, "o", 2000).unwrap_err().0, 409);
        assert_eq!(revoke(&pending(), "o", 2000).unwrap_err().0, 409);
        let revoked = revoke(&active, "o", 2000).unwrap();
        assert_eq!(revoked.status, "revoked");
        assert_eq!(revoke(&revoked, "o", 3000).unwrap_err().0, 409);
        let denied = deny(&pending(), "o", 2000).unwrap();
        assert_eq!(denied.status, "denied");
        assert_eq!(approve(&denied, Scope::Session, "o", 3000).unwrap_err().0, 409);
    }

    #[test]
    fn an_active_grant_past_its_expiry_is_expired() {
        let active = approve(&pending(), Scope::Duration(60_000), "o", 1000).unwrap();
        assert_eq!(state(&active, 60_999), "active");
        assert_eq!(state(&active, 61_000), "expired");
        assert_eq!(revoke(&active, "o", 61_000).unwrap_err().0, 409);
        // An active grant with no expiry was never capped: treat it as expired.
        let odd = Grant { expires_ms: None, ..active };
        assert_eq!(state(&odd, 0), "expired");
    }
}
