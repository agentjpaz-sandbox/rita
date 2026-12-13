//! Run another plugin's action through the daemon, and ask the review plugin for a verdict.
//!
//! The core offers no api verb for one plugin to call another, and `crates/core` may not grow. So a
//! plugin that needs another one sends the daemon the same request `rita plugin invoke` sends: one
//! `{"op": "invoke", ...}` line on the daemon's socket (`<state>/rita.sock`, found from this
//! plugin's own state directory, `<state>/plugins/<name>`). The call is decided by the same policy,
//! switches and grants as any other invoke and has its own audit row; the review plugin's signing
//! key stays in the core, and the caller checks the signed `receipt/v1` against its own trust store
//! ([`crate::receipt::authenticate`]). With no daemon there is no call: the answer says to start it.
//!
//! A plugin process starts with a cleared environment, so a `rita` child would not find this
//! instance. `rita_command` (an argv list in the plugin's config) replaces the socket with a
//! command that takes `plugin invoke <plugin> <action> --session <s> --args <json>`; the tests use
//! it to stand in for `rita`.
//!
//! Used by the gate's reviewer (`reviewer = "review"` in `[config.gate]`) and by the loop's REVIEW
//! stage (`review_plugin = "review"` in `[config.loop]`).

use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

/// How an invoke reaches the core.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Via {
    /// The daemon's socket.
    Socket(PathBuf),
    /// A command standing in for `rita` (tests, or an operator's wrapper).
    Command(Vec<String>),
}

/// `rita_command` from the config when set, else the daemon socket of the instance whose plugin
/// state directory is `state` (`<state root>/plugins/<name>`).
pub fn via(rita_command: &Value, state: &Path) -> Result<Via, String> {
    let given: Vec<String> = rita_command
        .as_array()
        .map(|a| a.iter().filter_map(|s| s.as_str().map(str::to_string)).collect())
        .unwrap_or_default();
    if !given.is_empty() {
        return Ok(Via::Command(given));
    }
    if !rita_command.is_null() {
        return Err(
            "rita_command must be a list of strings. Fix: set it as an argv list in this plugin's config section"
                .into(),
        );
    }
    match state.parent().and_then(Path::parent) {
        Some(root) if state.parent().is_some_and(|p| p.ends_with("plugins")) => Ok(Via::Socket(root.join("rita.sock"))),
        _ => Err(format!(
            "{} is not a plugin state directory, so the daemon cannot be found. Fix: run this plugin under the rita daemon",
            state.display()
        )),
    }
}

/// Invoke `plugin.action` through the core. `Ok(result)` when the invoke ran and the plugin
/// answered; `Err(why, with the fix)` otherwise.
pub fn invoke(
    via: &Via,
    plugin: &str,
    action: &str,
    args: &Value,
    session: &str,
    timeout: Duration,
) -> Result<Value, String> {
    let reply = match via {
        Via::Socket(path) => over_socket(path, plugin, action, args, session, timeout)?,
        Via::Command(argv) => over_command(argv, plugin, action, args, session, timeout)?,
    };
    if reply["ok"] == true {
        return Ok(reply["result"].clone());
    }
    if reply["decision"] == "ask" {
        return Err(format!(
            "{plugin}.{action} needs an operator grant: {}. Fix: the operator approves it with `rita grant`",
            reply["reason"].as_str().unwrap_or("")
        ));
    }
    let why = reply["error"]["message"].as_str().or(reply["reason"].as_str()).unwrap_or("no reason given");
    Err(format!(
        "{plugin}.{action} failed: {why}. Fix: enable the {plugin} plugin in the profile, with its switch on enforce"
    ))
}

fn over_socket(
    path: &Path,
    plugin: &str,
    action: &str,
    args: &Value,
    session: &str,
    timeout: Duration,
) -> Result<Value, String> {
    let down = |e: std::io::Error| {
        format!("the rita daemon is not reachable at {} ({e}). Fix: start it with `rita up`; one plugin reaches another only through the daemon", path.display())
    };
    let mut stream = std::os::unix::net::UnixStream::connect(path).map_err(down)?;
    stream.set_read_timeout(Some(timeout)).map_err(down)?;
    stream.set_write_timeout(Some(Duration::from_secs(10))).map_err(down)?;
    let request = json!({"op": "invoke", "plugin": plugin, "action": action, "args": args, "session": session});
    writeln!(stream, "{request}").map_err(down)?;
    let mut line = String::new();
    BufReader::new(stream).read_line(&mut line).map_err(|e| format!("{plugin}.{action} did not answer: {e}"))?;
    let reply: Value =
        serde_json::from_str(&line).map_err(|_| format!("{plugin}.{action}: the daemon gave no answer"))?;
    if reply["ok"] != true {
        return Err(format!(
            "{plugin}.{action}: the daemon refused the request: {}",
            reply["error"].as_str().unwrap_or("no reason given")
        ));
    }
    Ok(reply["invoke"].clone())
}

fn over_command(
    argv: &[String],
    plugin: &str,
    action: &str,
    args: &Value,
    session: &str,
    timeout: Duration,
) -> Result<Value, String> {
    let (program, pre) = argv.split_first().expect("not empty");
    let mut child = Command::new(program)
        .args(pre)
        .args(["plugin", "invoke", plugin, action, "--session", session, "--args", &args.to_string()])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| {
            format!("{program} could not start: {e}. Fix: correct rita_command in this plugin's config section")
        })?;
    let mut stdout = child.stdout.take().expect("piped");
    let mut stderr = child.stderr.take().expect("piped");
    let out = std::thread::spawn(move || {
        let mut buf = Vec::new();
        let _ = stdout.read_to_end(&mut buf);
        buf
    });
    let err = std::thread::spawn(move || {
        let mut buf = Vec::new();
        let _ = stderr.read_to_end(&mut buf);
        buf
    });
    let deadline = Instant::now() + timeout;
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(20)),
            Ok(None) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!("{plugin}.{action} did not answer within {} s", timeout.as_secs()));
            }
            Err(e) => return Err(format!("{plugin}.{action}: {e}")),
        }
    }
    let (out, err) = (out.join().unwrap_or_default(), err.join().unwrap_or_default());
    let text = String::from_utf8_lossy(&out);
    text.find('{')
        .and_then(|i| serde_json::from_str(&text[i..]).ok())
        .ok_or_else(|| format!("{plugin}.{action} gave no answer: {}", String::from_utf8_lossy(&err).trim()))
}

/// One request to the review plugin. The diff goes in a file (`diff_path`), not in the request.
pub struct ReviewCall<'a> {
    pub plugin: &'a str,
    pub diff: &'a [u8],
    /// Where to write the diff file. Created if absent.
    pub scratch: &'a Path,
    pub head_sha: &'a str,
    pub base_sha: &'a str,
    pub repo: &'a str,
    pub pr: Option<u64>,
    pub tier: &'a str,
    /// The session that wrote the change; recorded, and refused as the reviewer's own.
    pub author_session: &'a str,
}

/// What the review plugin answered: its exit code (0 clean, 10 blocking; see
/// `plugins/review/README.md`), the receipt when it reached a verdict, and the blocking findings
/// as one line each.
#[derive(Debug, Clone, Default)]
pub struct ReviewAnswer {
    pub exit_code: i32,
    pub receipt: Option<Value>,
    pub blocking: Vec<String>,
    pub error: String,
}

pub fn review(via: &Via, call: &ReviewCall, timeout: Duration) -> Result<ReviewAnswer, String> {
    std::fs::create_dir_all(call.scratch).map_err(|e| format!("{}: {e}", call.scratch.display()))?;
    // Unique per call: two reviews of the same head may run at once.
    static SEQ: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let n = SEQ.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let path: PathBuf = call.scratch.join(format!("review-{}-{}-{n}.patch", call.head_sha, std::process::id()));
    std::fs::write(&path, call.diff).map_err(|e| format!("{}: {e}", path.display()))?;
    let mut args = json!({
        "diff_path": path, "head_sha": call.head_sha, "repo": call.repo, "tier": call.tier,
        "author_session": call.author_session,
    });
    if !call.base_sha.is_empty() {
        args["base_sha"] = json!(call.base_sha);
    }
    if let Some(pr) = call.pr {
        args["pr"] = json!(pr);
    }
    let result = invoke(via, call.plugin, "run", &args, call.author_session, timeout);
    let _ = std::fs::remove_file(&path);
    let result = result?;
    let blocking = result["summary"]["blocking"]
        .as_array()
        .into_iter()
        .flatten()
        .map(|f| {
            format!(
                "{}:{} {}",
                f["file"].as_str().unwrap_or("?"),
                f["line"].as_u64().unwrap_or(0),
                f["claim"].as_str().unwrap_or("")
            )
        })
        .collect();
    Ok(ReviewAnswer {
        exit_code: result["exit_code"].as_i64().unwrap_or(5) as i32,
        receipt: result["receipt"].as_object().map(|_| result["receipt"].clone()),
        blocking,
        error: result["error"].as_str().unwrap_or_default().to_string(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_daemon_socket_is_found_from_the_plugin_state_directory() {
        let state = Path::new("/home/u/.local/state/rita/plugins/gate");
        assert_eq!(via(&Value::Null, state), Ok(Via::Socket(PathBuf::from("/home/u/.local/state/rita/rita.sock"))));
        assert_eq!(via(&json!(["rita", "-q"]), state), Ok(Via::Command(vec!["rita".into(), "-q".into()])));
        // Seeded red: not a plugin state directory, or a command that is not an argv list.
        assert!(via(&Value::Null, Path::new("/tmp/x")).unwrap_err().contains("Fix:"));
        assert!(via(&json!("rita plugin"), state).unwrap_err().contains("argv list"));
    }

    #[test]
    fn no_daemon_is_an_error_that_says_to_start_it() {
        let dir = std::env::temp_dir().join(format!("rita-invoke-{}", std::process::id()));
        let err = invoke(&Via::Socket(dir.join("rita.sock")), "review", "run", &json!({}), "s", Duration::from_secs(1))
            .unwrap_err();
        assert!(err.contains("rita up"), "{err}");
    }

    #[test]
    fn the_daemons_answer_is_the_engines() {
        let dir = std::env::temp_dir().join(format!("rita-invoke-sock-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("rita.sock");
        let listener = std::os::unix::net::UnixListener::bind(&path).unwrap();
        let server = std::thread::spawn(move || {
            for answer in [
                json!({"ok": true, "invoke": {"ok": true, "result": {"verdict": "clean"}}}),
                json!({"ok": true, "invoke": {"ok": false, "decision": "ask", "reason": "needs forge:merge"}}),
                json!({"ok": true, "invoke": {"ok": false, "error": {"code": "unknown_plugin", "message": "not enabled"}}}),
            ] {
                let (stream, _) = listener.accept().unwrap();
                let mut line = String::new();
                BufReader::new(stream.try_clone().unwrap()).read_line(&mut line).unwrap();
                let req: Value = serde_json::from_str(&line).unwrap();
                assert_eq!(
                    (req["op"].as_str(), req["plugin"].as_str(), req["session"].as_str()),
                    (Some("invoke"), Some("review"), Some("s"))
                );
                writeln!(&stream, "{answer}").unwrap();
            }
        });
        let via = Via::Socket(path);
        let call = |a| invoke(&via, "review", a, &json!({"x": 1}), "s", Duration::from_secs(5));
        assert_eq!(call("run").unwrap()["verdict"], "clean");
        assert!(call("run").unwrap_err().contains("needs an operator grant"));
        assert!(call("run").unwrap_err().contains("enable the review plugin"));
        server.join().unwrap();
        let _ = std::fs::remove_dir_all(&dir);
    }
}
