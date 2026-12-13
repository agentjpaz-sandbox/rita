//! Grants: pending asks, active grants, and the operator's decisions.
//! `GET /grants`, `GET /api/v1/grants[?status=]`, `GET /api/v1/grants/{id}`,
//! `POST [/api/v1]/grants/{id}/approve|deny|revoke` (operator token).
//! nav: 20 /grants Grants

use crate::data::{Grant, GrantEvent};
use crate::grants::{self, Scope};
use crate::http::percent_decode;
use crate::router::{param, unavailable, Ctx, Params, Refused, Reply};
use serde_json::json;

/// The scope an approval asks for. Accepts `scope=session`, `scope=duration` with `duration=30m`
/// or `duration_ms=1800000`, and the page's single field `choice=session|30m|1h|2h|8h`.
fn scope_from(p: &Params) -> Result<Scope, Refused> {
    let bad = |what: &str| (400, format!("{what}. Fix: send scope=session, or scope=duration with duration=30m, 1h, 2h or 8h."));
    let duration = |text: Option<&str>| {
        text.and_then(grants::parse_duration).map(Scope::Duration).ok_or_else(|| bad("the duration is missing or unreadable"))
    };
    if let Some(choice) = param(p, "choice") {
        return if choice == "session" { Ok(Scope::Session) } else { duration(Some(choice)) };
    }
    match param(p, "scope") {
        Some("session") => Ok(Scope::Session),
        Some("duration") => duration(param(p, "duration_ms").or(param(p, "duration"))),
        Some(other) => Err(bad(&format!("{other:?} is not a scope"))),
        None => Err(bad("the approval names no scope")),
    }
}

fn decide(c: &Ctx, id: &str, action: &str) -> Result<Grant, Refused> {
    c.operator()?;
    let p = c.params()?;
    let current = c.st.data.grant(id).map_err(unavailable)?.ok_or((404, format!("there is no grant {id}")))?;
    let (now, by) = (c.now(), c.caller.decided_by());
    let (next, event) = match action {
        "approve" => (grants::approve(&current, scope_from(&p)?, &by, now)?, GrantEvent::Approved),
        "deny" => (grants::deny(&current, &by, now)?, GrantEvent::Denied),
        _ => (grants::revoke(&current, &by, now)?, GrantEvent::Revoked),
    };
    c.st.data.grant_decide(&next, &current.status, event).map_err(|e| (503, format!("the decision was not stored: {e}")))
}

pub fn route(c: &Ctx) -> Option<Reply> {
    let now = c.now();
    match c.seg {
        ["grants"] if c.get() => Some(c.st.data.grants(None).map_err(unavailable).and_then(|all| {
            let status = c.req.query("status");
            c.reply(
                || {
                    let mut chrome = c.chrome();
                    // Reload while only watching; a signed-in operator may be half way through a form.
                    chrome.refresh = (!chrome.signed_in).then_some(20);
                    crate::pages::grants(&chrome, &all, now)
                },
                || {
                    let shown = all.iter().filter(|g| status.is_none_or(|s| grants::state(g, now) == s));
                    json!({"grants": shown.map(|g| g.to_json(now)).collect::<Vec<_>>()})
                },
            )
        })),
        ["grants", id] if c.get() && c.api => {
            let id = percent_decode(id);
            let found = c.st.data.grant(&id).map_err(unavailable);
            Some(found.and_then(|g| g.ok_or((404, format!("there is no grant {id}")))).map(|g| crate::Response::json(200, g.to_json(now))))
        }
        ["grants", id, action @ ("approve" | "deny" | "revoke")] if c.post() => {
            Some(decide(c, &percent_decode(id), action).and_then(|g| {
                let done = match *action {
                    "approve" => "approved",
                    "deny" => "denied",
                    _ => "revoked",
                };
                c.done("/grants", &format!("Grant {} {done}.", g.name), g.to_json(c.now()))
            }))
        }
        _ => None,
    }
}
