//! Who is calling and what they may do. Order, for every request: peer address, Host, Origin (for
//! anything that is not a GET), caller class, and for writes the operator token.

use crate::bind::{allowed_peer, canonical, in_tailnet_range};
use crate::http::Request;
use crate::tailnet::{self, Identity};
use crate::State;
use std::net::IpAddr;

pub const COOKIE: &str = "rita_op";
pub const TOKEN_HEADER: &str = "x-rita-operator-token";
pub const SESSION_MS: i64 = 12 * 60 * 60 * 1000;
const MAX_SESSIONS: usize = 64;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Caller {
    /// Loopback, or one of this machine's own addresses. May read. That is all it proves: an
    /// agent on this machine is local too.
    Local,
    /// Another tailnet node whose owner is on the allowlist.
    Tailnet(Identity),
}

impl Caller {
    pub fn class(&self) -> &'static str {
        match self {
            Caller::Local => "local",
            Caller::Tailnet(_) => "tailnet",
        }
    }

    /// The name recorded as the decider of a grant.
    pub fn decided_by(&self) -> String {
        match self {
            Caller::Local => "operator".into(),
            Caller::Tailnet(id) if !id.login.is_empty() => id.login.clone(),
            Caller::Tailnet(id) => format!("node:{}", id.node),
        }
    }
}

fn host_port(ip: IpAddr, port: u16) -> String {
    match ip {
        IpAddr::V4(v4) => format!("{v4}:{port}"),
        IpAddr::V6(v6) => format!("[{v6}]:{port}"),
    }
}

/// Every `Host` value this server answers to.
pub fn allowed_hosts(st: &State) -> Vec<String> {
    let port = st.bind.port();
    let mut hosts = vec![format!("127.0.0.1:{port}"), format!("localhost:{port}"), format!("[::1]:{port}")];
    hosts.push(host_port(st.bind.ip(), port));
    hosts.extend(st.cfg.extra_hosts.iter().map(|h| h.to_ascii_lowercase()));
    hosts
}

pub fn host_ok(st: &State, req: &Request) -> bool {
    req.header("host").is_some_and(|h| allowed_hosts(st).contains(&h.to_ascii_lowercase()))
}

/// For anything that is not a GET: an `Origin`, when sent, must be this server, and the browser
/// must not call the request cross-site.
pub fn origin_ok(st: &State, req: &Request) -> Result<(), &'static str> {
    if req.header("sec-fetch-site").is_some_and(|v| v.eq_ignore_ascii_case("cross-site")) {
        return Err("the browser marked this request as cross-site");
    }
    if !req.sent("origin") {
        return Ok(());
    }
    let origin = req.header("origin").unwrap_or("").to_ascii_lowercase();
    let ours = allowed_hosts(st).iter().any(|h| origin == format!("http://{h}") || origin == format!("https://{h}"));
    if ours {
        Ok(())
    } else {
        Err("the Origin header names another site")
    }
}

/// Decide the caller's class from the TCP peer. Headers can only narrow it.
pub fn caller(st: &State, req: &Request) -> Result<Caller, String> {
    let peer = canonical(req.peer);
    if !allowed_peer(peer) {
        return Err("this address is neither loopback nor on the tailnet".into());
    }
    if peer.is_loopback() || st.own_ips.iter().any(|o| canonical(*o) == peer) {
        // Behind `tailscale serve` the proxy names the tailnet user. A local process can forge the
        // header, so it never grants anything; it can only take read access away.
        if let Some(login) = req.header("tailscale-user-login") {
            if !st.cfg.allow_users.iter().any(|u| u.eq_ignore_ascii_case(login)) {
                return Err(format!("{login} is not on the console's allowlist"));
            }
        }
        return Ok(Caller::Local);
    }
    debug_assert!(in_tailnet_range(peer));
    let id = st.whois.lookup(st.tailscale.as_ref(), peer).map_err(|e| format!("tailscale whois {peer} failed: {e}"))?;
    if tailnet::allowed(&id, &st.cfg.allow_users, &st.cfg.allow_tags) {
        Ok(Caller::Tailnet(id))
    } else {
        let who = if id.login.is_empty() { id.tags.join(",") } else { id.login };
        Err(format!("{who} is not on the console's allowlist"))
    }
}

pub const NEEDS_TOKEN: &str = "this write needs the operator token. Fix: sign in at /login with the token from the \
    operator's own terminal, or send it in the X-Rita-Operator-Token header. Agents never have it.";

fn presented_token(req: &Request) -> Option<&str> {
    req.header(TOKEN_HEADER).or_else(|| req.header("authorization").and_then(|a| a.strip_prefix("Bearer ")))
}

/// Is this request the operator's? Either the token itself in a header, or the session cookie
/// from `/login` together with an `Origin` (browsers always send one on a POST; requiring it
/// means a cookie alone is never enough).
pub fn operator(st: &State, req: &Request) -> Result<(), String> {
    if req.sent(TOKEN_HEADER) || req.sent("authorization") {
        return match presented_token(req) {
            Some(t) if crate::token::ct_eq(t.trim(), &st.token) => Ok(()),
            _ => Err(format!("the operator token presented does not match. {NEEDS_TOKEN}")),
        };
    }
    if signed_in(st, req) {
        if !req.sent("origin") {
            return Err("a cookie-authenticated write must carry an Origin header".into());
        }
        return Ok(());
    }
    Err(NEEDS_TOKEN.into())
}

/// Does the request carry a live session cookie? Used for writes and to decide whether to show the buttons.
pub fn signed_in(st: &State, req: &Request) -> bool {
    let Some(sid) = req.cookie(COOKIE) else { return false };
    let now = (st.clock)();
    st.sessions.lock().unwrap().iter().any(|(s, exp)| *exp > now && crate::token::ct_eq(s, sid))
}

/// Exchange the operator token for a session id.
pub fn sign_in(st: &State, token: &str) -> Result<String, String> {
    if !crate::token::ct_eq(token.trim(), &st.token) {
        return Err("that is not the operator token".into());
    }
    let sid = crate::token::random_hex(32)?;
    let now = (st.clock)();
    let mut sessions = st.sessions.lock().unwrap();
    sessions.retain(|_, exp| *exp > now);
    if sessions.len() >= MAX_SESSIONS {
        return Err("too many operator sessions are open. Fix: sign out elsewhere or restart the console.".into());
    }
    sessions.insert(sid.clone(), now + SESSION_MS);
    Ok(sid)
}

pub fn sign_out(st: &State, req: &Request) {
    if let Some(sid) = req.cookie(COOKIE) {
        st.sessions.lock().unwrap().remove(sid);
    }
}
