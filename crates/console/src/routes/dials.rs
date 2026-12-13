//! Dials: named presets over config keys. `GET /dials`, `GET /api/v1/dials`,
//! `POST [/api/v1]/dials/{name}` (operator token; limits in `crate::dials`).
//! nav: 60 /dials Dials
//!
//! A move takes the path of every other policy edit: the backend audits it, a change that only
//! tightens applies at once, and one that loosens waits on `/policy` for the operator's approval.

use crate::data::Dial;
use crate::http::percent_decode;
use crate::router::{param, unavailable, Ctx, Refused, Reply};
use serde_json::json;

/// The dial as the policy in force reads it after the request, and the change that waits, if any.
fn set(c: &Ctx, name: &str) -> Result<(Dial, String, Option<String>), Refused> {
    c.operator()?;
    let p = c.params()?;
    let dials = c.st.data.dials().map_err(unavailable)?;
    let dial = dials.iter().find(|d| d.name == name).ok_or((404, format!("there is no dial {name}")))?;
    let value = param(&p, "value").ok_or((400, "the request names no value. Fix: send value=<setting>.".to_string()))?;
    let value = value.trim().to_string();
    crate::dials::check(dial, &value)?;
    let now = c
        .st
        .data
        .dial_set(name, &value, &c.caller.decided_by())
        .map_err(|e| (503, format!("the dial was not changed: {e}")))?;
    let waits = match now.value == value {
        true => None,
        false => Some(c.st.data.policy().map_err(unavailable)?.change.map(|ch| ch.id).unwrap_or_default()),
    };
    Ok((now, value, waits))
}

fn message(d: &Dial, asked: &str, waits: &Option<String>) -> String {
    match waits {
        None => format!("{} is now {}. Applied at once: it only tightens.", d.name, d.value),
        Some(id) if !id.is_empty() => format!(
            "{} = {asked} loosens the policy in force, so it is not applied: {} stays {}. It waits as policy change \
             {id}. Fix: approve it on the Policy page or with `rita policy approve {id}` in the operator's terminal.",
            d.name, d.name, d.value
        ),
        Some(_) => format!(
            "{} = {asked} was not applied: {} stays {}. Fix: see the Policy page for why the last reload was held.",
            d.name, d.name, d.value
        ),
    }
}

pub fn route(c: &Ctx) -> Option<Reply> {
    match c.seg {
        ["dials"] if c.get() => Some(c.st.data.dials().map_err(unavailable).and_then(|dials| {
            c.reply(
                || crate::pages::dials(&c.chrome(), &dials),
                || json!({"dials": dials.iter().map(|d| d.to_json()).collect::<Vec<_>>()}),
            )
        })),
        ["dials", name] if c.post() => Some(set(c, &percent_decode(name)).and_then(|(d, asked, waits)| {
            let mut data = d.to_json();
            data["requested"] = json!(asked);
            data["applied"] = json!(waits.is_none());
            data["policy_change"] = json!(waits.as_deref().filter(|id| !id.is_empty()));
            c.done("/dials", &message(&d, &asked, &waits), data)
        })),
        _ => None,
    }
}
