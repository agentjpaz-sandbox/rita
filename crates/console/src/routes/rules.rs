//! Rules: what is enforced where, by hash. `GET /rules`, `GET /api/v1/rules`.
//! nav: 30 /rules Rules

use crate::router::{unavailable, Ctx, Reply};
use serde_json::json;

pub fn route(c: &Ctx) -> Option<Reply> {
    if !(c.get() && c.seg == ["rules"]) {
        return None;
    }
    Some(c.st.data.rules().map_err(unavailable).and_then(|rules| {
        c.reply(|| crate::pages::rules(&c.chrome(), &rules), || json!({"rules": rules.iter().map(|r| r.to_json()).collect::<Vec<_>>()}))
    }))
}
