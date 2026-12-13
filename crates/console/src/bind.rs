//! The bind rule. One pure function decides whether an address may be listened on; it runs before
//! any socket is opened. There is no flag, environment variable or config key that bypasses it.

use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BindClass {
    Loopback,
    Tailnet,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BindError {
    /// `0.0.0.0` or `::`.
    AllInterfaces,
    /// In the tailnet range, but this node's tailnet addresses could not be read.
    TailnetUnconfirmed,
    /// In the tailnet range, but not one of this node's addresses.
    NotThisNodesTailnetAddress,
    /// LAN, link-local or public.
    NotLoopbackOrTailnet,
}

/// Unwrap an IPv4-mapped IPv6 address (`::ffff:a.b.c.d`) so the range checks see the real address.
pub fn canonical(ip: IpAddr) -> IpAddr {
    match ip {
        IpAddr::V6(v6) => v6.to_ipv4_mapped().map(IpAddr::V4).unwrap_or(ip),
        v4 => v4,
    }
}

/// `100.64.0.0/10` or `fd7a:115c:a1e0::/48`. The IPv4 range is shared carrier-grade NAT space, so
/// being inside it proves nothing on its own: see `classify_bind`.
pub fn in_tailnet_range(ip: IpAddr) -> bool {
    match canonical(ip) {
        IpAddr::V4(v4) => in_cgnat(v4),
        IpAddr::V6(v6) => in_tailnet_v6(v6),
    }
}

fn in_cgnat(ip: Ipv4Addr) -> bool {
    let o = ip.octets();
    o[0] == 100 && (o[1] & 0xc0) == 64
}

fn in_tailnet_v6(ip: Ipv6Addr) -> bool {
    let s = ip.segments();
    s[0] == 0xfd7a && s[1] == 0x115c && s[2] == 0xa1e0
}

/// May the console listen on `addr`? `tailnet_ips` is this node's tailnet addresses as reported by
/// `tailscale ip`, or `None` when they could not be read (no binary, logged out, timeout).
pub fn classify_bind(addr: IpAddr, tailnet_ips: Option<&[IpAddr]>) -> Result<BindClass, BindError> {
    let ip = canonical(addr);
    if ip.is_unspecified() {
        return Err(BindError::AllInterfaces);
    }
    if ip.is_loopback() {
        return Ok(BindClass::Loopback);
    }
    if in_tailnet_range(ip) {
        return match tailnet_ips {
            None => Err(BindError::TailnetUnconfirmed),
            Some(own) if own.iter().any(|o| canonical(*o) == ip) => Ok(BindClass::Tailnet),
            Some(_) => Err(BindError::NotThisNodesTailnetAddress),
        };
    }
    Err(BindError::NotLoopbackOrTailnet)
}

/// The startup error for a refused bind. It names both accepted forms and the way out.
pub fn refusal(addr: SocketAddr, e: BindError) -> String {
    let why = match e {
        BindError::AllInterfaces => "it means every interface",
        BindError::TailnetUnconfirmed => {
            "it is in the tailnet range but `tailscale ip` could not confirm it (no tailscale binary, not logged in, or \
             no answer), and that range is also handed out by carriers and clouds"
        }
        BindError::NotThisNodesTailnetAddress => "`tailscale ip` does not list it as this node's tailnet address",
        BindError::NotLoopbackOrTailnet => "it is a LAN, link-local or public address",
    };
    format!(
        "refusing to bind {addr}: {why}. The console listens on 127.0.0.1 (or ::1) or this node's tailnet address \
         only, and nothing overrides that. Fix: use --bind 127.0.0.1:{port} and `tailscale serve` to reach it from \
         other devices.",
        port = addr.port()
    )
}

/// Accept-time check: a peer that is neither loopback nor in the tailnet range is dropped. This
/// also covers an interface that changes after startup.
pub fn allowed_peer(ip: IpAddr) -> bool {
    let ip = canonical(ip);
    ip.is_loopback() || in_tailnet_range(ip)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ip(s: &str) -> IpAddr {
        s.parse().unwrap()
    }

    #[test]
    fn loopback_is_accepted() {
        for a in ["127.0.0.1", "::1", "127.8.8.8", "::ffff:127.0.0.1"] {
            assert_eq!(classify_bind(ip(a), None), Ok(BindClass::Loopback), "{a}");
        }
    }

    /// Seeded red: every one of these must be refused, with or without a tailnet.
    #[test]
    fn all_interfaces_lan_and_public_are_refused() {
        let own = [ip("100.64.0.10")];
        for (a, want) in [
            ("0.0.0.0", BindError::AllInterfaces),
            ("::", BindError::AllInterfaces),
            ("::ffff:0.0.0.0", BindError::AllInterfaces),
            ("192.168.1.5", BindError::NotLoopbackOrTailnet),
            ("10.0.0.1", BindError::NotLoopbackOrTailnet),
            ("172.16.0.1", BindError::NotLoopbackOrTailnet),
            ("169.254.1.1", BindError::NotLoopbackOrTailnet),
            ("8.8.8.8", BindError::NotLoopbackOrTailnet),
            ("203.0.113.7", BindError::NotLoopbackOrTailnet),
            ("100.63.255.255", BindError::NotLoopbackOrTailnet),
            ("100.128.0.1", BindError::NotLoopbackOrTailnet),
            ("2001:db8::1", BindError::NotLoopbackOrTailnet),
            ("fe80::1", BindError::NotLoopbackOrTailnet),
            ("fd7a:115c:a1e1::1", BindError::NotLoopbackOrTailnet),
            ("::ffff:192.168.1.5", BindError::NotLoopbackOrTailnet),
        ] {
            assert_eq!(classify_bind(ip(a), None), Err(want), "{a} without tailnet");
            assert_eq!(classify_bind(ip(a), Some(&own)), Err(want), "{a} with tailnet");
        }
    }

    #[test]
    fn a_tailnet_address_needs_confirmation_that_it_is_ours() {
        let own = [ip("100.64.0.10"), ip("fd7a:115c:a1e0::10")];
        assert_eq!(classify_bind(ip("100.64.0.10"), Some(&own)), Ok(BindClass::Tailnet));
        assert_eq!(classify_bind(ip("::ffff:100.64.0.10"), Some(&own)), Ok(BindClass::Tailnet));
        assert_eq!(classify_bind(ip("fd7a:115c:a1e0::10"), Some(&own)), Ok(BindClass::Tailnet));
        // Seeded red: in range is not enough.
        assert_eq!(classify_bind(ip("100.64.0.10"), None), Err(BindError::TailnetUnconfirmed));
        assert_eq!(classify_bind(ip("100.64.0.10"), Some(&[])), Err(BindError::NotThisNodesTailnetAddress));
        assert_eq!(
            classify_bind(ip("100.64.0.10"), Some(&[ip("100.64.0.11")])),
            Err(BindError::NotThisNodesTailnetAddress)
        );
        assert_eq!(classify_bind(ip("fd7a:115c:a1e0::99"), Some(&own)), Err(BindError::NotThisNodesTailnetAddress));
    }

    #[test]
    fn the_refusal_names_both_accepted_forms_and_the_fix() {
        let m = refusal("0.0.0.0:8765".parse().unwrap(), BindError::AllInterfaces);
        assert!(m.contains("refusing to bind 0.0.0.0:8765"), "{m}");
        assert!(m.contains("127.0.0.1") && m.contains("tailnet") && m.contains("Fix:"), "{m}");
    }

    #[test]
    fn peers_outside_loopback_and_tailnet_are_dropped() {
        for a in ["127.0.0.1", "::1", "100.64.0.11", "::ffff:100.100.1.1", "fd7a:115c:a1e0::5"] {
            assert!(allowed_peer(ip(a)), "{a}");
        }
        for a in ["192.168.1.5", "10.1.2.3", "8.8.8.8", "100.128.0.1", "2001:db8::1", "0.0.0.0"] {
            assert!(!allowed_peer(ip(a)), "{a}");
        }
    }
}
