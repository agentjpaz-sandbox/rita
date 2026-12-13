//! Policy changes: a change that would loosen the standing policy waits here for the operator.
//! `GET /policy`, `GET /api/v1/policy`, `POST [/api/v1]/policy/{id}/approve|reject` (operator token).
//! nav: 40 /policy Policy

use crate::http::percent_decode;
use crate::router::{unavailable, Ctx, Reply};

pub fn route(c: &Ctx) -> Option<Reply> {
    match c.seg {
        ["policy"] if c.get() => Some(c.st.data.policy().map_err(unavailable).and_then(|p| {
            c.reply(
                || {
                    let mut chrome = c.chrome();
                    chrome.refresh = (!chrome.signed_in).then_some(20);
                    crate::pages::policy(&chrome, &p, c.now())
                },
                || p.to_json(),
            )
        })),
        ["policy", id, action @ ("approve" | "reject")] if c.post() => Some(c.operator().and_then(|()| {
            let (id, approve) = (percent_decode(id), *action == "approve");
            c.st.data.policy_decide(&id, approve, &c.caller.decided_by()).map_err(|e| (409, e))?;
            let done = if approve { "approved and applied" } else { "rejected" };
            c.done("/policy", &format!("Policy change {id} {done}."), c.st.data.policy().map_err(unavailable)?.to_json())
        })),
        _ => None,
    }
}
