//! Usage: tokens, dollars and machine resources by plugin. `GET /usage`, `GET /api/v1/usage`.
//! nav: 50 /usage Usage

use crate::router::{unavailable, Ctx, Reply};

pub fn route(c: &Ctx) -> Option<Reply> {
    if !(c.get() && c.seg == ["usage"]) {
        return None;
    }
    Some(c.st.data.usage().map_err(unavailable).and_then(|u| c.reply(|| crate::pages::usage(&c.chrome(), &u), || u.to_json())))
}
