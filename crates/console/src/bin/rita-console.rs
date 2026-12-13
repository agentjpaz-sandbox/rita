//! `rita-console`: run the console on its own. `rita console` in the CLI is the usual way in;
//! this binary exists so the console can be started, tested and demonstrated without the core.

use rita_console::{data, discover_tailscale, start, Config, MemoryData, DEFAULT_BIND};
use std::io::Write;
use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::Arc;

const HELP: &str = "\
rita-console: the rita console (activity, grants, rules, usage, dials, evals, plugins)

Usage: rita-console [options]

  --bind <ip:port>       Address to listen on. Default 127.0.0.1:7482. Only 127.0.0.1, ::1 or this
                         node's tailnet address (as `tailscale ip` reports it) is accepted; any
                         other address stops the console from starting. Port 0 picks a free port.
  --allow-user <login>   Tailnet login that may use the console from another node. Repeatable.
                         Required when binding the tailnet address.
  --allow-tag <tag>      Tailnet tag that may use the console from a tagged node. Repeatable.
  --host <name[:port]>   Extra Host name to answer to, for example the name `tailscale serve`
                         publishes. Repeatable. It changes names only, never the listening address.
  --workspace <dir>      A directory agents work in; the operator token is refused inside it. Repeatable.
  --demo                 Serve a small synthetic data set instead of an empty console.
  --help                 Show this help.

Environment:
  RITA_OPERATOR_DIR      Directory of the operator token (default ~/.config/rita-operator).
  RITA_TAILSCALE_CMD     The tailscale binary to ask (default: `tailscale` on PATH).

Writes (approve, deny, revoke a grant; move a dial) need the operator token: sign in at /login,
or send it in the X-Rita-Operator-Token header.
";

fn fail(code: i32, message: &str) -> ! {
    eprintln!("rita-console: {message}");
    std::process::exit(code)
}

fn main() {
    let mut bind = DEFAULT_BIND.to_string();
    let (mut users, mut tags, mut hosts, mut workspaces, mut demo) =
        (Vec::new(), Vec::new(), Vec::new(), Vec::new(), false);
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        let mut value =
            |name: &str| args.next().unwrap_or_else(|| fail(1, &format!("{name} needs a value. Fix: see --help.")));
        match arg.as_str() {
            "--help" | "-h" => {
                print!("{HELP}");
                return;
            }
            "--bind" => bind = value("--bind"),
            "--allow-user" => users.push(value("--allow-user")),
            "--allow-tag" => tags.push(value("--allow-tag")),
            "--host" => hosts.push(value("--host")),
            "--workspace" => workspaces.push(PathBuf::from(value("--workspace"))),
            "--demo" => demo = true,
            other => fail(1, &format!("unknown argument {other:?}. Fix: see --help.")),
        }
    }
    // An address only, never a name: a name could resolve to something else later.
    let addr: SocketAddr = bind.parse().unwrap_or_else(|_| {
        fail(2, &format!("--bind {bind:?} is not an IP address and port. Fix: use 127.0.0.1:<port> or this node's tailnet address."))
    });
    let mut cfg = Config::new(addr);
    cfg.allow_users = users;
    cfg.allow_tags = tags;
    cfg.extra_hosts = hosts;
    cfg.workspaces = workspaces;
    let store: Arc<MemoryData> =
        Arc::new(if demo { data::demo(rita_console::now_ms()) } else { MemoryData::default() });
    let running = match start(cfg, store, discover_tailscale()) {
        Ok(r) => r,
        Err(e) => fail(e.exit_code(), &e.to_string()),
    };
    // The readiness line: printed only once the socket is listening.
    println!("rita console: listening on http://{}", running.addr);
    let _ = std::io::stdout().flush();
    eprintln!("operator token: {}", running.state.cfg.token_path.display());
    running.wait();
}
