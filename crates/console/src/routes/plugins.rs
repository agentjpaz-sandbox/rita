//! Plugins: installed, enabled, declared capabilities, health. `GET /plugins`, `GET /api/v1/plugins`.
//! nav: 80 /plugins Plugins

use crate::router::{unavailable, Ctx, Reply};
use serde_json::json;

pub fn route(c: &Ctx) -> Option<Reply> {
    if !(c.get() && c.seg == ["plugins"]) {
        return None;
    }
    Some(c.st.data.plugins().map_err(unavailable).and_then(|plugins| {
        c.reply(
            || crate::pages::plugins(&c.chrome(), &plugins),
            || json!({"plugins": plugins.iter().map(|p| p.to_json()).collect::<Vec<_>>()}),
        )
    }))
}
