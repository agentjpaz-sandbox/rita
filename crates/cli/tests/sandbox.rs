//! `rita sandbox` against the real kernel: each guard next to what it lets through. On a machine
//! without Landlock ABI 4 these fail loudly (except the refusal test, which needs none).

use std::path::PathBuf;
use std::process::{Command, Output};

struct Dirs {
    root: PathBuf,
}

impl Dirs {
    fn new(name: &str) -> Dirs {
        let root = std::env::temp_dir().join(format!("rita-sandbox-it-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        for d in ["home", "rita", "operator", "work"] {
            std::fs::create_dir_all(root.join(d)).unwrap();
        }
        std::fs::write(root.join("operator/operator.token"), "t".repeat(64)).unwrap();
        Dirs { root }
    }

    fn p(&self, rel: &str) -> PathBuf {
        self.root.join(rel)
    }

    /// `rita sandbox <args> -- sh -c <script>` with this test's homes.
    fn run(&self, args: &[&str], script: &str, extra_env: &[(&str, &str)]) -> Output {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_rita"));
        cmd.arg("sandbox")
            .args(args)
            .args(["--worktree", self.p("work").to_str().unwrap(), "--tmp", self.p("tmp").to_str().unwrap(), "--"])
            .args(["sh", "-c", script])
            .current_dir(self.p("work"))
            .env("HOME", self.p("home"))
            .env("RITA_HOME", self.p("rita"))
            .env("RITA_OPERATOR_DIR", self.p("operator"))
            .env_remove("RITA_SANDBOX_FORCE_ABI");
        for (k, v) in extra_env {
            cmd.env(k, v);
        }
        cmd.output().unwrap()
    }
}

impl Drop for Dirs {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn require_landlock() {
    let out = Command::new(env!("CARGO_BIN_EXE_rita")).args(["sandbox", "--probe"]).output().unwrap();
    let probe: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(
        probe["enforce"], true,
        "this kernel offers Landlock ABI {}; the sandbox needs 4 or newer. These tests do not skip.",
        probe["abi"]
    );
}

fn text(o: &Output) -> String {
    format!("{}{}", String::from_utf8_lossy(&o.stdout), String::from_utf8_lossy(&o.stderr))
}

#[test]
fn creating_a_file_in_home_fails_and_in_the_worktree_works() {
    require_landlock();
    let d = Dirs::new("create");
    let o =
        d.run(&[], "touch \"$HOME/planted\"; echo home=$?; touch made; echo work=$?; mkdir sub && echo dir=$?", &[]);
    let out = text(&o);
    assert!(out.contains("work=0") && out.contains("dir=0"), "{out}");
    assert!(out.contains("home=1") && !d.p("home/planted").exists(), "a file was created in $HOME: {out}");
    assert!(d.p("work/made").exists());
    // Seeded red: unsandboxed, the same command does create it.
    let plain = Command::new("sh").args(["-c", "touch \"$HOME/planted\""]).env("HOME", d.p("home")).status().unwrap();
    assert!(plain.success() && d.p("home/planted").exists());
}

#[test]
fn the_operator_token_and_rita_home_are_unreadable_whatever_the_command() {
    require_landlock();
    let d = Dirs::new("token");
    std::fs::write(d.p("rita/config.toml"), "profile = \"x\"\n").unwrap();
    std::fs::write(d.p("work/mine.txt"), "mine").unwrap();
    let token = d.p("operator/operator.token");
    let script = format!(
        "python3 -c 'open(\"{}\").read()' 2>/dev/null; echo token=$?; cat \"$RITA_HOME/config.toml\" 2>/dev/null; \
         echo home=$?; cat mine.txt; echo",
        token.display()
    );
    let o = d.run(&["--env", "RITA_HOME"], &script, &[]);
    let out = text(&o);
    assert!(out.contains("token=1") && out.contains("home=1") && out.contains("mine"), "{out}");
}

#[test]
fn an_allowed_path_inside_rita_state_is_refused() {
    let d = Dirs::new("protect");
    for path in [d.p("rita"), d.p("rita/state"), d.p("operator"), d.root.clone()] {
        let o = d.run(&["--read", path.to_str().unwrap()], "echo EXECUTED", &[]);
        let out = text(&o);
        assert_eq!(o.status.code(), Some(126), "{path:?}: {out}");
        assert!(out.contains("protected-path") && out.contains("Fix:") && !out.contains("EXECUTED"), "{out}");
    }
}

#[test]
fn enforce_without_landlock_refuses_and_shadow_runs() {
    let d = Dirs::new("nolandlock");
    let o = d.run(&[], "echo EXECUTED", &[("RITA_SANDBOX_FORCE_ABI", "0")]);
    let out = text(&o);
    assert_eq!(o.status.code(), Some(126), "{out}");
    assert!(out.contains("unsupported") && out.contains("Fix:") && !out.contains("EXECUTED"), "{out}");
    let o = d.run(&["--mode", "shadow"], "echo EXECUTED", &[("RITA_SANDBOX_FORCE_ABI", "0")]);
    assert!(o.status.success() && text(&o).contains("EXECUTED"), "{}", text(&o));
}

#[test]
fn tcp_connect_is_denied_under_none_and_works_unsandboxed() {
    require_landlock();
    let d = Dirs::new("tcp");
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let script = format!(
        "python3 -c 'import socket; socket.create_connection((\"127.0.0.1\", {port}), timeout=3)' 2>/dev/null; echo tcp=$?"
    );
    let out = text(&d.run(&["--net", "none"], &script, &[]));
    assert!(out.contains("tcp=1"), "{out}");
    let out = text(&d.run(&["--mode", "shadow"], &script, &[]));
    assert!(out.contains("tcp=0"), "unconfined, the listener answers: {out}");
}
