//! Shared fixtures: a console state over in-memory data, request builders, and a tiny HTTP client.
#![allow(dead_code)]

use rita_console::data::{self, ActivityRecord, Grant, MemoryData};
use rita_console::tailnet::{CliTailscale, NoTailscale, Tailscale};
use rita_console::{Config, Request, Response, State};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicI64, AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::Duration;

pub const PORT: u16 = 7482;
pub const T0: i64 = 1_797_095_045_000;
pub const HOST: &str = "127.0.0.1:7482";
pub const ORIGIN: &str = "http://127.0.0.1:7482";

static N: AtomicUsize = AtomicUsize::new(0);

/// A fresh directory outside every checkout.
pub fn tmp(name: &str) -> PathBuf {
    let d = std::env::temp_dir().join(format!(
        "rita-console-it-{name}-{}-{}",
        std::process::id(),
        N.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    d
}

pub fn scenarios_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../tests/e2e/fixtures")
}

/// The stub `tailscale` script.
pub fn stub() -> PathBuf {
    scenarios_dir().join("tailscale-stub/tailscale")
}

pub fn stub_cli() -> Arc<dyn Tailscale> {
    Arc::new(CliTailscale { cmd: stub(), timeout: Duration::from_millis(1500) })
}

pub struct Fixture {
    pub st: State,
    pub data: Arc<MemoryData>,
    pub token: String,
    pub clock: Arc<AtomicI64>,
    pub dir: PathBuf,
}

impl Fixture {
    pub fn handle(&self, req: &Request) -> Response {
        rita_console::handle(&self.st, req)
    }

    pub fn advance(&self, ms: i64) {
        self.clock.fetch_add(ms, Ordering::SeqCst);
    }

    /// Sign in with the operator token and return the `Cookie` header value.
    pub fn sign_in(&self) -> String {
        let r = self.handle(&post("/login", &format!("token={}&next=/grants", self.token)));
        assert_eq!(r.status, 303, "{}", r.body);
        let cookie = r.header("Set-Cookie").expect("a session cookie");
        cookie.split(';').next().unwrap().to_string()
    }

    pub fn grant(&self, id: &str) -> Grant {
        use rita_console::ConsoleData;
        self.data.grant(id).unwrap().unwrap()
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

pub fn pending(id: &str) -> Grant {
    Grant {
        id: id.into(),
        name: "op-cli".into(),
        session: Some("s-1".into()),
        status: "pending".into(),
        rule: "no-op-cli".into(),
        reason: "Bash ran op whoami".into(),
        requested_ms: T0 - 120_000,
        requested_scope: "duration".into(),
        requested_duration_ms: Some(1_800_000),
        ..Default::default()
    }
}

fn fixture(cfg: Config, ts: Arc<dyn Tailscale>, dir: PathBuf) -> Fixture {
    let data = Arc::new(data::demo(T0));
    data.put_grant(pending("g1"));
    let mut st = State::new(cfg.clone(), data.clone(), ts).expect("state");
    let clock = Arc::new(AtomicI64::new(T0));
    let c = clock.clone();
    st.clock = Box::new(move || c.load(Ordering::SeqCst));
    let token = std::fs::read_to_string(&cfg.token_path).unwrap();
    Fixture { st, data, token, clock, dir }
}

pub fn config(bind: &str, dir: &std::path::Path) -> Config {
    let mut cfg = Config::new(bind.parse().unwrap());
    cfg.token_path = dir.join("operator/operator.token");
    cfg
}

/// A console on loopback with no tailscale.
pub fn local() -> Fixture {
    let dir = tmp("local");
    fixture(config(HOST, &dir), Arc::new(NoTailscale), dir)
}

/// A console on the stub's tailnet address, with alice on the allowlist.
pub fn tailnet(tags: &[&str]) -> Fixture {
    let dir = tmp("tailnet");
    let mut cfg = config("100.64.0.10:7482", &dir);
    cfg.allow_users = vec!["alice@example.com".into()];
    cfg.allow_tags = tags.iter().map(|t| t.to_string()).collect();
    fixture(cfg, stub_cli(), dir)
}

pub fn get(target: &str) -> Request {
    Request::new("GET", target, "127.0.0.1".parse().unwrap()).with_header("Host", HOST)
}

/// A POST from loopback with the right Host and no Origin, the way `curl` sends it.
pub fn post(target: &str, body: &str) -> Request {
    Request::new("POST", target, "127.0.0.1".parse().unwrap()).with_header("Host", HOST).with_body(body)
}

pub fn from(mut req: Request, peer: &str, host: &str) -> Request {
    req.peer = peer.parse().unwrap();
    req.headers.retain(|(k, _)| k != "host");
    req.with_header("Host", host)
}

pub fn json(r: &Response) -> serde_json::Value {
    serde_json::from_str(&r.body).unwrap_or_else(|e| panic!("not JSON ({e}): {}", r.body))
}

pub fn record(decision: &str, reason: &str) -> ActivityRecord {
    ActivityRecord {
        ts_ms: T0 - 1000,
        session: "s-1".into(),
        device: "laptop".into(),
        repo: "example/app".into(),
        event: "pre_tool".into(),
        tool: "Bash".into(),
        decision: decision.into(),
        reason: reason.into(),
        ..Default::default()
    }
}

/// One raw HTTP exchange. Returns the status line's code, the header block and the body.
pub fn http(addr: SocketAddr, raw: &str) -> (u16, String, String) {
    let mut s = TcpStream::connect(addr).expect("connect");
    s.set_read_timeout(Some(Duration::from_secs(10))).unwrap();
    s.write_all(raw.as_bytes()).unwrap();
    let mut out = String::new();
    let _ = s.read_to_string(&mut out);
    let (head, body) = out.split_once("\r\n\r\n").unwrap_or((&out, ""));
    let status = head.split(' ').nth(1).and_then(|c| c.parse().ok()).unwrap_or(0);
    (status, head.to_string(), body.to_string())
}

pub fn http_get(addr: SocketAddr, path: &str, host: &str) -> (u16, String, String) {
    http(addr, &format!("GET {path} HTTP/1.1\r\nHost: {host}\r\n\r\n"))
}

pub fn http_post(
    addr: SocketAddr,
    path: &str,
    host: &str,
    extra: &[(&str, &str)],
    body: &str,
) -> (u16, String, String) {
    let extra: String = extra.iter().map(|(k, v)| format!("{k}: {v}\r\n")).collect();
    http(
        addr,
        &format!(
            "POST {path} HTTP/1.1\r\nHost: {host}\r\nContent-Type: application/x-www-form-urlencoded\r\n{extra}Content-Length: {}\r\n\r\n{body}",
            body.len()
        ),
    )
}

/// The `rita-console` binary as a child process.
pub struct Proc {
    pub child: Child,
    pub addr: SocketAddr,
    pub dir: PathBuf,
    pub token: String,
}

impl Drop for Proc {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

/// A command for the binary with a private operator directory and no real tailscale in reach.
pub fn binary(dir: &std::path::Path) -> Command {
    let mut c = Command::new(env!("CARGO_BIN_EXE_rita-console"));
    c.env("RITA_OPERATOR_DIR", dir.join("operator"))
        .env("RITA_TAILSCALE_CMD", dir.join("no-such-tailscale"))
        .env_remove("STUB_TAILSCALE_IPS")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    c
}

/// Start the binary and wait for its readiness line.
pub fn spawn(args: &[&str]) -> Proc {
    let dir = tmp("proc");
    let mut child = binary(&dir).args(args).spawn().expect("spawn rita-console");
    let mut line = String::new();
    BufReader::new(child.stdout.take().unwrap()).read_line(&mut line).unwrap();
    let addr = line
        .trim()
        .rsplit_once("http://")
        .and_then(|(_, a)| a.parse().ok())
        .unwrap_or_else(|| panic!("no readiness line, got {line:?}"));
    let token = std::fs::read_to_string(dir.join("operator/operator.token")).unwrap();
    Proc { child, addr, dir, token }
}
