//! Activity: sessions, tool calls and decisions. `GET /activity`, `GET /api/v1/activity`.
//! nav: 10 /activity Activity

use crate::data::ActivityQuery;
use crate::router::{unavailable, Ctx, Reply};
use serde_json::json;

fn query(c: &Ctx) -> ActivityQuery {
    let after_seq = c.req.query("after_seq").or(c.req.query("after")).and_then(|v| v.parse().ok()).unwrap_or(0);
    ActivityQuery {
        after_seq,
        session: c.req.query("session").map(str::to_string),
        decision: c.req.query("decision").map(str::to_string),
        limit: c.req.query("limit").and_then(|v| v.parse::<usize>().ok()).unwrap_or(200).clamp(1, 1000),
        // With no cursor, show the newest; with one, continue from it in order.
        newest: after_seq == 0,
    }
}

pub fn route(c: &Ctx) -> Option<Reply> {
    if !(c.get() && c.seg == ["activity"]) {
        return None;
    }
    Some((|| {
        let mut q = query(c);
        if !c.api {
            (q.after_seq, q.newest) = (0, true);
        }
        let records = c.st.data.activity(&q).map_err(unavailable)?;
        if c.api {
            let next_seq = records.last().map_or(q.after_seq, |r| r.seq);
            let records: Vec<_> = records.iter().map(|r| r.to_json()).collect();
            return Ok(crate::Response::json(200, json!({"records": records, "next_seq": next_seq})));
        }
        let pending = c.st.data.grants(Some("pending")).map_err(unavailable)?.len();
        let mut chrome = c.chrome();
        chrome.refresh = Some(10);
        let page = crate::pages::activity(&chrome, &records, pending, q.session.as_deref(), q.decision.as_deref(), c.now());
        Ok(crate::Response::html(200, page))
    })())
}
