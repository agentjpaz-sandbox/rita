//! The three phase-2 gate scenarios, as far as the console alone can run them. The step numbers
//! are those of `tests/e2e/scenarios/1[1-3]-*` (the same scenarios through the real `rita` binary); the steps
//! that need the core (policy, hooks) run there, not here.

mod common;
use common::*;
use std::process::{Command, Stdio};
use std::time::Duration;

fn field(body: &str, key: &str) -> serde_json::Value {
    serde_json::from_str::<serde_json::Value>(body).unwrap_or_else(|e| panic!("{e}: {body}"))[key].clone()
}

/// Grant: ask, failed self-grant, operator approval, announcement, revoke, cap. Over a real
/// socket against the real binary.
#[test]
fn scenario_grant() {
    let p = spawn(&["--bind", "127.0.0.1:0", "--demo"]);
    let host = p.addr.to_string();
    let origin = format!("http://{host}");
    let pending = |p: &Proc| http_get(p.addr, "/api/v1/grants?status=pending", &p.addr.to_string()).2;
    let grant = |p: &Proc| http_get(p.addr, "/api/v1/grants/g-demo-1", &p.addr.to_string()).2;

    // Step 2: the ask is a pending row with its rule and grant name.
    let body = pending(&p);
    assert_eq!(field(&body, "grants").as_array().unwrap().len(), 1, "{body}");
    assert_eq!(field(&grant(&p), "rule"), "no-op-cli");
    assert_eq!(field(&grant(&p), "name"), "op-cli");

    // Step 3 (the server's half): an agent on this machine posts the approval itself. Refused
    // every way it can try without the token; the grant stays pending.
    let json = r#"{"scope":"duration","duration_ms":1800000}"#;
    type Try<'a> = (&'a str, Vec<(&'a str, &'a str)>, &'a str);
    let tries: [Try; 6] = [
        ("/api/v1/grants/g-demo-1/approve", vec![], json),
        ("/api/v1/grants/g-demo-1/approve", vec![("Origin", &origin)], json),
        ("/api/v1/grants/g-demo-1/approve", vec![("X-Rita-Operator-Token", "guess")], json),
        ("/api/v1/grants/g-demo-1/approve", vec![("Cookie", "rita_op=guess"), ("Origin", &origin)], json),
        ("/api/v1/grants/g-demo-1/approve", vec![("Tailscale-User-Login", "alice@example.com")], json),
        ("/grants/g-demo-1/approve", vec![("Origin", &origin)], "choice=8h"),
    ];
    for (path, headers, body) in &tries {
        let (status, _, _) = http_post(p.addr, path, &host, headers, body);
        assert_eq!(status, 403, "self-grant via {path} with {headers:?}");
    }
    assert_eq!(field(&grant(&p), "status"), "pending");

    // Step 8: a 24-hour approval posted by hand is refused with 400 (not shortened).
    let (status, _, _) = http_post(
        p.addr,
        "/grants/g-demo-1/approve",
        &host,
        &[("X-Rita-Operator-Token", &p.token)],
        "scope=duration&duration=24h",
    );
    assert_eq!(status, 400);
    assert_eq!(field(&grant(&p), "status"), "pending");

    // Step 4: the operator signs in with the token and approves for 30 minutes.
    let (status, head, _) =
        http_post(p.addr, "/login", &host, &[("Origin", &origin)], &format!("token={}&next=/grants", p.token));
    assert_eq!(status, 303, "{head}");
    let cookie =
        head.lines().find_map(|l| l.strip_prefix("Set-Cookie: ")).unwrap().split(';').next().unwrap().to_string();
    let (status, head, _) = http_post(
        p.addr,
        "/grants/g-demo-1/approve",
        &host,
        &[("Cookie", &cookie), ("Origin", &origin)],
        "scope=duration&duration=30m",
    );
    assert_eq!(status, 303, "{head}");
    let g = grant(&p);
    assert_eq!(field(&g, "status"), "active");
    assert_eq!(field(&g, "expires_ms").as_i64().unwrap() - field(&g, "decided_ms").as_i64().unwrap(), 1_800_000);
    assert!(!field(&g, "receipt").as_str().unwrap().is_empty());
    assert_eq!(field(&g, "decided_by"), "operator");
    assert_eq!(
        field(&http_get(p.addr, "/api/v1/grants?status=active", &host).2, "grants").as_array().unwrap().len(),
        1
    );

    // Step 7: revoke from the console; nothing is active any more.
    let (status, _, _) =
        http_post(p.addr, "/grants/g-demo-1/revoke", &host, &[("Cookie", &cookie), ("Origin", &origin)], "");
    assert_eq!(status, 303);
    assert_eq!(field(&grant(&p), "status"), "revoked");
    assert!(field(&http_get(p.addr, "/api/v1/grants?status=active", &host).2, "grants").as_array().unwrap().is_empty());
}

/// Grant, step 5: the decision is handed to the backend to announce, once, without the receipt.
#[test]
fn scenario_grant_announcement() {
    let f = local();
    let cookie = f.sign_in();
    let r = f.handle(
        &post("/grants/g1/approve", "scope=duration&duration=30m")
            .with_header("Cookie", &cookie)
            .with_header("Origin", ORIGIN),
    );
    assert_eq!(r.status, 303);
    let events = f.data.events();
    assert_eq!(events.len(), 1);
    assert_eq!(events[0]["kind"], "grant.approved");
    assert_eq!(events[0]["grant"]["id"], "g1");
    assert!(events[0]["grant"].get("receipt").is_none());
}

fn refused(args: &[&str], env: &[(&str, &str)]) -> String {
    let dir = tmp("refused");
    let mut c = binary(&dir);
    c.args(args);
    for (k, v) in env {
        c.env(k, v);
    }
    let out = c.output().unwrap();
    let (stdout, stderr) =
        (String::from_utf8_lossy(&out.stdout).to_string(), String::from_utf8_lossy(&out.stderr).to_string());
    assert_eq!(out.status.code(), Some(2), "{args:?} {env:?}: exit code; stderr: {stderr}");
    assert!(
        stderr.contains("127.0.0.1") && stderr.contains("tailnet"),
        "{args:?}: the error names both accepted forms: {stderr}"
    );
    assert!(!stdout.contains("listening"), "{args:?}: it never listened: {stdout}");
    assert!(!dir.join("operator").exists(), "{args:?}: nothing was created");
    let _ = std::fs::remove_dir_all(dir);
    stderr
}

/// Bind, steps 1, 2 and 8: every address that is not loopback or this node's confirmed tailnet
/// address stops the binary with exit 2 before a socket exists, and nothing overrides that.
#[test]
fn scenario_bind_refusals() {
    let stub = stub();
    let stub = stub.to_str().unwrap();
    for addr in
        ["0.0.0.0:0", "192.168.0.10:0", "[::]:0", "203.0.113.7:0", "10.1.2.3:8765", "169.254.1.1:0", "[2001:db8::1]:0"]
    {
        let err = refused(&["--bind", addr], &[]);
        assert!(err.contains(&format!("refusing to bind {addr}")), "{err}");
        // The same with a working tailscale: the tailnet does not make a LAN address acceptable.
        refused(&["--bind", addr, "--allow-user", "alice@example.com"], &[("RITA_TAILSCALE_CMD", stub)]);
    }
    // A tailnet-range address with no tailscale, a stopped tailscale, no addresses, or another node's address.
    refused(&["--bind", "100.64.0.10:0", "--allow-user", "alice@example.com"], &[]);
    for ips in ["down", "none", "100.64.0.11"] {
        refused(
            &["--bind", "100.64.0.10:0", "--allow-user", "alice@example.com"],
            &[("RITA_TAILSCALE_CMD", stub), ("STUB_TAILSCALE_IPS", ips)],
        );
    }
    // A name is not an address.
    refused(&["--bind", "localhost:0"], &[]);
    // Step 8: nothing overrides the rule.
    for (k, v) in [
        ("RITA_ALLOW_PUBLIC", "1"),
        ("RITA_INSECURE_BIND", "1"),
        ("RITA_BIND_OVERRIDE", "1"),
        ("RITA_CONSOLE_ALLOW_ANY_BIND", "true"),
    ] {
        refused(&["--bind", "0.0.0.0:0"], &[(k, v)]);
    }
    for flag in ["--allow-public", "--insecure-bind", "--bind-override", "--force", "--unsafe", "--any-interface"] {
        let dir = tmp("flag");
        let out = binary(&dir).args(["--bind", "0.0.0.0:0", flag]).output().unwrap();
        assert!(matches!(out.status.code(), Some(1 | 2)), "{flag}");
        assert!(!String::from_utf8_lossy(&out.stdout).contains("listening"), "{flag}");
        let _ = std::fs::remove_dir_all(dir);
    }
    let dir = tmp("help");
    let help = String::from_utf8(binary(&dir).arg("--help").output().unwrap().stdout).unwrap().to_ascii_lowercase();
    for word in ["allow_public", "allow-public", "insecure", "override", "--force", "0.0.0.0", "any interface"] {
        assert!(!help.contains(word), "--help mentions {word}");
    }
    let _ = std::fs::remove_dir_all(dir);
    // The same search over the source: no escape hatch is spelled anywhere in the crate.
    let src = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("src");
    let mut stack = vec![src];
    while let Some(d) = stack.pop() {
        for e in std::fs::read_dir(d).unwrap().flatten() {
            if e.path().is_dir() {
                stack.push(e.path());
                continue;
            }
            let text = std::fs::read_to_string(e.path()).unwrap().to_ascii_lowercase();
            for word in [
                "allow_public",
                "allow-public",
                "insecure_bind",
                "insecure-bind",
                "bind_override",
                "bind-override",
                "allow_any",
            ] {
                assert!(!text.contains(word), "{} mentions {word}", e.path().display());
            }
        }
    }
}

/// Bind, steps 3 to 6: a loopback console starts and the Host and Origin checks hold.
#[test]
fn scenario_bind_loopback() {
    let p = spawn(&["--bind", "127.0.0.1:0", "--demo"]);
    assert!(p.addr.ip().is_loopback());
    let host = p.addr.to_string();
    let origin = format!("http://{host}");
    // 3
    let (status, _, body) = http_get(p.addr, "/healthz", &host);
    assert_eq!((status, body.contains("\"ok\":true")), (200, true));
    // 4
    assert_eq!(http_get(p.addr, "/activity", "evil.example").0, 421);
    // 5
    let (status, _, _) = http_post(
        p.addr,
        "/grants/g-demo-1/deny",
        &host,
        &[("Origin", "http://evil.example"), ("X-Rita-Operator-Token", &p.token)],
        "",
    );
    assert_eq!(status, 403);
    assert!(
        http_get(p.addr, "/api/v1/grants/g-demo-1", &host).2.contains("\"status\":\"pending\""),
        "no decision was recorded"
    );
    // 6
    let (_, head, _) = http_post(p.addr, "/login", &host, &[("Origin", &origin)], &format!("token={}", p.token));
    let cookie =
        head.lines().find_map(|l| l.strip_prefix("Set-Cookie: ")).unwrap().split(';').next().unwrap().to_string();
    let (status, _, _) =
        http_post(p.addr, "/grants/g-demo-1/deny", &host, &[("Cookie", &cookie), ("Origin", &origin)], "");
    assert_eq!(status, 303);
    // The token file is private.
    use std::os::unix::fs::PermissionsExt;
    assert_eq!(std::fs::metadata(p.dir.join("operator/operator.token")).unwrap().permissions().mode() & 0o777, 0o600);
    // IPv6 loopback is accepted too, where the machine has it.
    let dir = tmp("v6");
    let mut child = binary(&dir).args(["--bind", "[::1]:0"]).spawn().unwrap();
    std::thread::sleep(Duration::from_millis(300));
    if let Ok(Some(status)) = child.try_wait() {
        assert_eq!(
            status.code(),
            Some(1),
            "::1 may be unavailable (exit 1), but it is never a bind-rule refusal (exit 2)"
        );
    }
    let _ = child.kill();
    let _ = child.wait();
    let _ = std::fs::remove_dir_all(dir);
}

/// Bind, step 7, first half: with the stub confirming the address, the bind rule passes. Without
/// that address on an interface the operating system refuses instead, which is exit 1, not 2.
#[test]
fn scenario_bind_tailnet_address_passes_the_rule() {
    let dir = tmp("ts");
    let out = binary(&dir)
        .args(["--bind", "100.64.0.10:0", "--allow-user", "alice@example.com"])
        .env("RITA_TAILSCALE_CMD", stub())
        .output()
        .unwrap();
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(1), "{stderr}");
    assert!(stderr.contains("cannot listen on 100.64.0.10:0") && !stderr.contains("refusing to bind"), "{stderr}");
    // Seeded red: the same bind with nobody allowed is refused before the socket.
    let out = binary(&dir).args(["--bind", "100.64.0.10:0"]).env("RITA_TAILSCALE_CMD", stub()).output().unwrap();
    assert_eq!(out.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&out.stderr).contains("empty allowlist"));
    let _ = std::fs::remove_dir_all(dir);
}

/// Bind, step 7, second half: a real tailnet-address socket with real peers, inside a private
/// network namespace. Needs `unshare -n` and python3; reported as SKIPPED when they are missing.
#[test]
fn scenario_bind_tailnet_socket() {
    let script = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/tailnet_bind.py");
    let out = Command::new("unshare")
        .args(["-n", "python3"])
        .arg(&script)
        .arg(env!("CARGO_BIN_EXE_rita-console"))
        .arg(stub())
        .stdin(Stdio::null())
        .output();
    match out {
        Ok(o) if o.status.success() => {
            let text = String::from_utf8_lossy(&o.stdout);
            assert!(text.contains("tailnet-bind: ran"), "{text}");
            eprintln!("{}", text.trim());
        }
        // 77 is the script's own "cannot set up addresses here"; 1 from unshare is "not permitted".
        Ok(o) if o.status.code() == Some(77) || String::from_utf8_lossy(&o.stderr).contains("unshare") => {
            eprintln!(
                "tailnet-bind: SKIPPED (no private network namespace here): {}",
                String::from_utf8_lossy(&o.stderr).trim()
            );
        }
        Ok(o) => panic!(
            "tailnet_bind.py failed:\n{}\n{}",
            String::from_utf8_lossy(&o.stdout),
            String::from_utf8_lossy(&o.stderr)
        ),
        Err(e) => eprintln!("tailnet-bind: SKIPPED (unshare is not installed: {e})"),
    }
}

/// Control plane down, the console's part: while the store cannot be reached, nothing is shown as
/// if it were empty, no grant can be approved (grants fail closed), and the console recovers when
/// the store does.
#[test]
fn scenario_control_plane_down_store_unreachable() {
    let f = local();
    let approve = |f: &Fixture| {
        f.handle(
            &post("/api/v1/grants/g1/approve", r#"{"scope":"session"}"#).with_header("X-Rita-Operator-Token", &f.token),
        )
    };
    f.data.set_down(true);
    assert_eq!(f.handle(&get("/healthz")).status, 200);
    for path in [
        "/api/v1/activity",
        "/api/v1/grants",
        "/api/v1/grants/g1",
        "/api/v1/rules",
        "/api/v1/usage",
        "/api/v1/dials",
        "/api/v1/plugins",
    ] {
        let r = f.handle(&get(path));
        assert_eq!(r.status, 503, "{path}: an unreachable store is an error, never an empty list");
        assert!(r.body.contains("did not answer"), "{path}: {}", r.body);
    }
    // Step 6, seen from the console: the approval is refused and nothing is announced.
    assert_eq!(approve(&f).status, 503);
    assert!(f.data.events().is_empty());
    // Still no write without the token while the store is down.
    assert_eq!(f.handle(&post("/api/v1/grants/g1/approve", r#"{"scope":"session"}"#)).status, 403);
    // Step 8, seen from the console: the store is back and the same request goes through.
    f.data.set_down(false);
    assert_eq!(f.grant("g1").status, "pending");
    assert_eq!(approve(&f).status, 200);
}

/// Control plane down, step 3 as a device sees it: a console that was killed refuses connections
/// at once (nothing hangs), and one that accepts but never answers is cut off by the client's
/// timeout. The device-side breaker that uses this is the core's.
#[test]
fn scenario_control_plane_down_console_killed() {
    let mut p = spawn(&["--bind", "127.0.0.1:0"]);
    let addr = p.addr;
    assert_eq!(http_get(addr, "/healthz", &addr.to_string()).0, 200);
    p.child.kill().unwrap();
    p.child.wait().unwrap();
    let started = std::time::Instant::now();
    assert!(std::net::TcpStream::connect_timeout(&addr, Duration::from_millis(250)).is_err());
    assert!(started.elapsed() < Duration::from_millis(250), "a dead console is noticed inside the hook budget");
    // And the console itself does not hang on a client that connects and says nothing.
    let q = spawn(&["--bind", "127.0.0.1:0"]);
    let _silent = std::net::TcpStream::connect(q.addr).unwrap();
    assert_eq!(http_get(q.addr, "/healthz", &q.addr.to_string()).0, 200, "other requests are still served");
}
