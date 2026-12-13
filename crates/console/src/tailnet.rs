//! Everything the console asks Tailscale: this node's addresses (`tailscale ip`) and who a peer
//! is (`tailscale whois --json <ip>`). The binary is `RITA_TAILSCALE_CMD` when set, else the
//! first `tailscale` on `PATH`; tests put a stub script there.
//!
//! Every failure (no binary, timeout, non-zero exit, unreadable output) is a refusal.

use std::collections::HashMap;
use std::io::Read;
use std::net::IpAddr;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant};

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Identity {
    /// `UserProfile.LoginName`; empty for a tagged node.
    pub login: String,
    /// `Node.ComputedName`, for display.
    pub node: String,
    /// `Node.Tags`.
    pub tags: Vec<String>,
}

pub trait Tailscale: Send + Sync {
    /// This node's tailnet addresses, or `None` when they cannot be read.
    fn own_ips(&self) -> Option<Vec<IpAddr>>;
    /// Who owns the node at `ip`.
    fn whois(&self, ip: IpAddr) -> Result<Identity, String>;
}

/// No Tailscale on this machine: no tailnet bind, no tailnet caller.
pub struct NoTailscale;

impl Tailscale for NoTailscale {
    fn own_ips(&self) -> Option<Vec<IpAddr>> {
        None
    }
    fn whois(&self, _ip: IpAddr) -> Result<Identity, String> {
        Err("there is no tailscale binary on this machine".into())
    }
}

pub struct CliTailscale {
    pub cmd: PathBuf,
    pub timeout: Duration,
}

impl CliTailscale {
    /// `RITA_TAILSCALE_CMD`, else `tailscale` on `PATH`. `None` when neither exists.
    pub fn discover() -> Option<CliTailscale> {
        let timeout = Duration::from_secs(3);
        if let Some(cmd) = std::env::var_os("RITA_TAILSCALE_CMD").filter(|v| !v.is_empty()) {
            return Some(CliTailscale { cmd: PathBuf::from(cmd), timeout });
        }
        let path = std::env::var_os("PATH")?;
        std::env::split_paths(&path)
            .map(|d| d.join("tailscale"))
            .find(|p| p.is_file())
            .map(|cmd| CliTailscale { cmd, timeout })
    }

    fn run(&self, args: &[&str]) -> Result<String, String> {
        let mut child = Command::new(&self.cmd)
            .args(args)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|e| format!("{}: {e}", self.cmd.display()))?;
        let mut stdout = child.stdout.take().expect("piped");
        let reader = std::thread::spawn(move || {
            let mut out = Vec::new();
            let _ = stdout.by_ref().take(1 << 20).read_to_end(&mut out);
            out
        });
        let deadline = Instant::now() + self.timeout;
        let status = loop {
            match child.try_wait().map_err(|e| e.to_string())? {
                Some(s) => break s,
                None if Instant::now() >= deadline => {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(format!("tailscale {} did not answer in {:?}", args.join(" "), self.timeout));
                }
                None => std::thread::sleep(Duration::from_millis(5)),
            }
        };
        let out = reader.join().map_err(|_| "reading tailscale output failed".to_string())?;
        if !status.success() {
            return Err(format!("tailscale {} exited with {status}", args.join(" ")));
        }
        String::from_utf8(out).map_err(|_| "tailscale output is not UTF-8".to_string())
    }
}

impl Tailscale for CliTailscale {
    fn own_ips(&self) -> Option<Vec<IpAddr>> {
        parse_ips(&self.run(&["ip"]).ok()?)
    }

    fn whois(&self, ip: IpAddr) -> Result<Identity, String> {
        parse_whois(&self.run(&["whois", "--json", &ip.to_string()])?)
    }
}

/// `tailscale ip` prints one address per line. An empty answer or any line that is not an
/// address means "unknown", never "some of them".
pub fn parse_ips(out: &str) -> Option<Vec<IpAddr>> {
    let ips: Option<Vec<IpAddr>> =
        out.lines().map(str::trim).filter(|l| !l.is_empty()).map(|l| l.parse().ok()).collect();
    ips.filter(|v| !v.is_empty())
}

/// Read `UserProfile.LoginName`, `Node.ComputedName` and `Node.Tags` out of `whois --json`.
pub fn parse_whois(out: &str) -> Result<Identity, String> {
    let v: serde_json::Value = serde_json::from_str(out).map_err(|_| "whois output is not JSON".to_string())?;
    let node = v.get("Node").and_then(|n| n.as_object()).ok_or("whois output has no Node")?;
    let login = v.pointer("/UserProfile/LoginName").and_then(|l| l.as_str()).unwrap_or("").to_string();
    let tags: Vec<String> = node
        .get("Tags")
        .and_then(|t| t.as_array())
        .map(|a| a.iter().filter_map(|t| t.as_str().map(str::to_string)).collect())
        .unwrap_or_default();
    if login.is_empty() && tags.is_empty() {
        return Err("whois output names neither a user nor a tag".into());
    }
    let name = node.get("ComputedName").or_else(|| node.get("Name")).and_then(|n| n.as_str()).unwrap_or("");
    Ok(Identity { login, node: name.to_string(), tags })
}

/// Is this identity on the allowlist? A user by login, a tagged node only by an allowed tag.
pub fn allowed(id: &Identity, allow_users: &[String], allow_tags: &[String]) -> bool {
    let by_user = !id.login.is_empty() && allow_users.iter().any(|u| u.eq_ignore_ascii_case(&id.login));
    let by_tag = id.tags.iter().any(|t| allow_tags.iter().any(|a| a == t));
    by_user || by_tag
}

type Answer = (Instant, Result<Identity, String>);

/// Answers kept for 60 seconds per address, refusals included.
pub struct WhoisCache {
    ttl: Duration,
    seen: Mutex<HashMap<IpAddr, Answer>>,
}

impl Default for WhoisCache {
    fn default() -> Self {
        WhoisCache { ttl: Duration::from_secs(60), seen: Mutex::new(HashMap::new()) }
    }
}

impl WhoisCache {
    pub fn lookup(&self, ts: &dyn Tailscale, ip: IpAddr) -> Result<Identity, String> {
        let now = Instant::now();
        if let Some((at, r)) = self.seen.lock().unwrap().get(&ip) {
            if now.duration_since(*at) < self.ttl {
                return r.clone();
            }
        }
        let r = ts.whois(ip);
        let mut seen = self.seen.lock().unwrap();
        seen.retain(|_, (at, _)| now.duration_since(*at) < self.ttl);
        seen.insert(ip, (now, r.clone()));
        r
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ip_output_is_all_or_nothing() {
        assert_eq!(
            parse_ips("100.64.0.10\nfd7a:115c:a1e0::10\n"),
            Some(vec!["100.64.0.10".parse().unwrap(), "fd7a:115c:a1e0::10".parse().unwrap()])
        );
        assert_eq!(parse_ips(""), None);
        assert_eq!(parse_ips("\n\n"), None);
        assert_eq!(parse_ips("100.64.0.10\nnot logged in\n"), None);
    }

    #[test]
    fn whois_reads_login_node_and_tags() {
        let id = parse_whois(
            r#"{"Node":{"ComputedName":"laptop","Tags":null},"UserProfile":{"LoginName":"alice@example.com"}}"#,
        )
        .unwrap();
        assert_eq!(id, Identity { login: "alice@example.com".into(), node: "laptop".into(), tags: vec![] });
        let id =
            parse_whois(r#"{"Node":{"ComputedName":"ci","Tags":["tag:ci"]},"UserProfile":{"LoginName":""}}"#).unwrap();
        assert_eq!(id.tags, vec!["tag:ci".to_string()]);
    }

    /// Seeded red: garbage is a refusal, never an anonymous pass.
    #[test]
    fn unreadable_whois_is_refused() {
        for bad in
            ["", "[]", "{}", r#"{"Node":"x"}"#, r#"{"Node":{}}"#, "not json", r#"{"UserProfile":{"LoginName":"a@b"}}"#]
        {
            assert!(parse_whois(bad).is_err(), "{bad:?}");
        }
    }

    #[test]
    fn allowlist_is_by_login_or_by_tag() {
        let users = vec!["alice@example.com".to_string()];
        let tags = vec!["tag:ops".to_string()];
        let alice = Identity { login: "Alice@example.com".into(), ..Default::default() };
        let mallory = Identity { login: "mallory@example.com".into(), ..Default::default() };
        let ops = Identity { tags: vec!["tag:ops".into()], ..Default::default() };
        let ci = Identity { tags: vec!["tag:ci".into()], ..Default::default() };
        assert!(allowed(&alice, &users, &[]));
        assert!(!allowed(&mallory, &users, &tags));
        assert!(allowed(&ops, &users, &tags));
        assert!(!allowed(&ops, &users, &[]));
        assert!(!allowed(&ci, &users, &tags));
        assert!(!allowed(&alice, &[], &[]));
        assert!(!allowed(&Identity::default(), &users, &tags));
    }

    struct Counting(std::sync::atomic::AtomicUsize);
    impl Tailscale for Counting {
        fn own_ips(&self) -> Option<Vec<IpAddr>> {
            None
        }
        fn whois(&self, _ip: IpAddr) -> Result<Identity, String> {
            self.0.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            Err("down".into())
        }
    }

    #[test]
    fn answers_and_refusals_are_cached() {
        let ts = Counting(Default::default());
        let cache = WhoisCache::default();
        let ip = "100.64.0.11".parse().unwrap();
        assert!(cache.lookup(&ts, ip).is_err());
        assert!(cache.lookup(&ts, ip).is_err());
        assert_eq!(ts.0.load(std::sync::atomic::Ordering::SeqCst), 1);
    }
}
