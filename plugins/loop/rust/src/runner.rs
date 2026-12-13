//! Running a check. The exit code is the truth: a check is `clean` only when this code started
//! the command itself and saw it exit 0. Everything that is not an observed exit is `skipped` or
//! `errored`, and neither advances a stage.

use crate::machine::CheckState;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

/// Exit code reported for a check that could not be set up.
pub const EXIT_SETUP: i32 = 2;
/// Exit code reported for a check that ran past its deadline.
pub const EXIT_TIMEOUT: i32 = 124;

#[derive(Serialize, Deserialize, Clone, PartialEq, Eq, Debug)]
#[serde(default)]
pub struct Limits {
    pub timeout_secs: u64,
    pub tail_lines: usize,
}

impl Default for Limits {
    fn default() -> Self {
        Limits { timeout_secs: 600, tail_lines: 10 }
    }
}

/// What to run as the verify command. Configuration, never worker output.
#[derive(Serialize, Deserialize, Clone, PartialEq, Eq, Debug, Default)]
#[serde(default)]
pub struct VerifySpec {
    /// An argv list, never a shell string. Empty means "detect", and no detection means errored.
    pub command: Vec<String>,
    /// Set by the operator to skip the check. A skip is recorded as `skipped` and does not advance.
    pub skip_reason: Option<String>,
}

#[derive(Serialize, Deserialize, Clone, PartialEq, Eq, Debug)]
pub struct CheckOutcome {
    pub state: CheckState,
    /// The observed exit code; 2 for a setup failure, 124 for a timeout, absent for a skip.
    pub exit_code: Option<i32>,
    pub argv: Vec<String>,
    pub runner: String,
    pub output_tail: String,
    pub output_sha256: String,
    /// Why the check is skipped or errored. Empty when it ran.
    pub detail: String,
}

impl CheckOutcome {
    pub fn ran(runner: &str, argv: &[String], exit_code: i32, output: &[u8], tail_lines: usize) -> CheckOutcome {
        CheckOutcome {
            state: if exit_code == 0 { CheckState::Clean } else { CheckState::Failed },
            exit_code: Some(exit_code),
            argv: argv.to_vec(),
            runner: runner.to_string(),
            output_tail: tail(output, tail_lines),
            output_sha256: sha256_hex(output),
            detail: String::new(),
        }
    }

    pub fn errored(runner: &str, argv: &[String], exit_code: i32, detail: impl Into<String>) -> CheckOutcome {
        CheckOutcome {
            state: CheckState::Errored,
            exit_code: Some(exit_code),
            argv: argv.to_vec(),
            runner: runner.to_string(),
            output_tail: String::new(),
            output_sha256: sha256_hex(b""),
            detail: detail.into(),
        }
    }

    pub fn skipped(runner: &str, argv: &[String], detail: impl Into<String>) -> CheckOutcome {
        CheckOutcome {
            state: CheckState::Skipped,
            exit_code: None,
            argv: argv.to_vec(),
            runner: runner.to_string(),
            output_tail: String::new(),
            output_sha256: sha256_hex(b""),
            detail: detail.into(),
        }
    }
}

pub fn sha256_hex(bytes: &[u8]) -> String {
    Sha256::digest(bytes).iter().map(|b| format!("{b:02x}")).collect()
}

fn tail(output: &[u8], lines: usize) -> String {
    let text = String::from_utf8_lossy(output);
    let all: Vec<&str> = text.lines().collect();
    all[all.len().saturating_sub(lines)..].join("\n")
}

/// Executes a check in a workspace.
pub trait Runner {
    fn name(&self) -> &str;
    fn run(&mut self, workspace: &Path, argv: &[String], limits: &Limits) -> CheckOutcome;
}

/// Reasons an argv is refused before anything starts.
pub fn argv_problem(argv: &[String]) -> Option<String> {
    match argv.first() {
        None => Some("no verify command is configured and none was detected".into()),
        Some(first) if first.is_empty() => Some("the verify command's program name is empty".into()),
        Some(first) if first.starts_with('-') => {
            Some(format!("the verify command's program name looks like a flag: {first}"))
        }
        _ => None,
    }
}

/// The fallback when the profile names no verify command: a `Makefile` with a `ci:` target.
/// Nothing else is guessed; no command means the check is errored, not clean.
pub fn detect_verify_command(workspace: &Path) -> Vec<String> {
    match std::fs::read_to_string(workspace.join("Makefile")) {
        Ok(text) if text.lines().any(|l| l.starts_with("ci:")) => vec!["make".into(), "ci".into()],
        _ => Vec::new(),
    }
}

/// Resolve the verify spec to a check outcome through a runner, applying the skip and
/// no-command rules in one place so every runner behaves the same.
pub fn run_check(runner: &mut dyn Runner, workspace: &Path, spec: &VerifySpec, limits: &Limits) -> CheckOutcome {
    if let Some(reason) = &spec.skip_reason {
        return CheckOutcome::skipped(runner.name(), &spec.command, format!("skipped by configuration: {reason}"));
    }
    let argv = if spec.command.is_empty() { detect_verify_command(workspace) } else { spec.command.clone() };
    if let Some(problem) = argv_problem(&argv) {
        return CheckOutcome::errored(runner.name(), &argv, EXIT_SETUP, problem);
    }
    runner.run(workspace, &argv, limits)
}

/// Runs the command as a child process in the loop's own workspace. No isolation beyond that.
#[derive(Default)]
pub struct WorktreeRunner;

impl Runner for WorktreeRunner {
    fn name(&self) -> &str {
        "worktree"
    }

    fn run(&mut self, workspace: &Path, argv: &[String], limits: &Limits) -> CheckOutcome {
        if let Some(problem) = argv_problem(argv) {
            return CheckOutcome::errored(self.name(), argv, EXIT_SETUP, problem);
        }
        if !workspace.is_dir() {
            return CheckOutcome::errored(self.name(), argv, EXIT_SETUP, "the workspace does not exist");
        }
        match run_bounded(workspace, argv, &[], limits.timeout_secs) {
            Bounded::Exited(code, output) => CheckOutcome::ran(self.name(), argv, code, &output, limits.tail_lines),
            Bounded::TimedOut(output) => {
                let mut o = CheckOutcome::errored(
                    self.name(),
                    argv,
                    EXIT_TIMEOUT,
                    format!("timed out after {} s", limits.timeout_secs),
                );
                o.output_tail = tail(&output, limits.tail_lines);
                o.output_sha256 = sha256_hex(&output);
                o
            }
            Bounded::NotStarted(e) => {
                CheckOutcome::errored(self.name(), argv, EXIT_SETUP, format!("could not start: {e}"))
            }
        }
    }
}

pub(crate) enum Bounded {
    Exited(i32, Vec<u8>),
    TimedOut(Vec<u8>),
    NotStarted(String),
}

/// Run argv with a wall-clock deadline, stdout and stderr combined, stdin closed. On expiry the
/// whole process group is killed.
pub(crate) fn run_bounded(cwd: &Path, argv: &[String], stdin: &[u8], timeout_secs: u64) -> Bounded {
    use std::os::unix::process::{CommandExt, ExitStatusExt};
    static SEQ: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let n = SEQ.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let capture: PathBuf = std::env::temp_dir().join(format!("rita-loop-{}-{n}.out", std::process::id()));
    let input: PathBuf = std::env::temp_dir().join(format!("rita-loop-{}-{n}.in", std::process::id()));
    let cleanup = |c: &Path, i: &Path| {
        let _ = std::fs::remove_file(c);
        let _ = std::fs::remove_file(i);
    };
    let files = (|| -> std::io::Result<(std::fs::File, std::fs::File, std::fs::File)> {
        std::fs::write(&input, stdin)?;
        let out = std::fs::File::create(&capture)?;
        Ok((std::fs::File::open(&input)?, out.try_clone()?, out))
    })();
    let (fin, fout, ferr) = match files {
        Ok(f) => f,
        Err(e) => {
            cleanup(&capture, &input);
            return Bounded::NotStarted(e.to_string());
        }
    };
    let spawned = Command::new(&argv[0])
        .args(&argv[1..])
        .current_dir(cwd)
        .stdin(Stdio::from(fin))
        .stdout(Stdio::from(fout))
        .stderr(Stdio::from(ferr))
        .process_group(0)
        .spawn();
    let mut child = match spawned {
        Ok(c) => c,
        Err(e) => {
            cleanup(&capture, &input);
            return Bounded::NotStarted(e.to_string());
        }
    };
    let deadline = Instant::now() + Duration::from_secs(timeout_secs);
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Some(status),
            Ok(None) if Instant::now() >= deadline => break None,
            Ok(None) => std::thread::sleep(Duration::from_millis(10)),
            Err(_) => break None,
        }
    };
    if status.is_none() {
        // Kill the group (children of the check included), then the child itself, then reap.
        let _ = Command::new("kill")
            .args(["-KILL", "--", &format!("-{}", child.id())])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
        let _ = child.kill();
        let _ = child.wait();
    }
    let mut output = Vec::new();
    if let Ok(mut f) = std::fs::File::open(&capture) {
        let _ = f.read_to_end(&mut output);
    }
    cleanup(&capture, &input);
    match status {
        // A death by signal has no exit code; report it the way a shell does.
        Some(s) => Bounded::Exited(s.code().unwrap_or_else(|| 128 + s.signal().unwrap_or(0)), output),
        None => Bounded::TimedOut(output),
    }
}

/// Runs the check inside a container with no network, no capabilities and the workspace as the
/// only mount. A missing runtime or image is a setup failure (errored, exit 2), never a pass.
pub struct ContainerRunner {
    /// `docker` or `podman`.
    pub runtime: String,
    pub image: String,
}

impl ContainerRunner {
    pub fn container_argv(&self, workspace: &Path, argv: &[String]) -> Vec<String> {
        let mut out: Vec<String> = [
            self.runtime.as_str(),
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--env",
            "HOME=/tmp/loop-home",
            "--tmpfs",
            "/tmp",
            "--workdir",
            "/workspace",
            "--mount",
        ]
        .iter()
        .map(|s| s.to_string())
        .collect();
        out.push(format!("type=bind,src={},dst=/workspace", workspace.display()));
        out.push("--entrypoint".into());
        out.push(argv[0].clone());
        out.push(self.image.clone());
        out.extend(argv[1..].iter().cloned());
        out
    }
}

impl Runner for ContainerRunner {
    fn name(&self) -> &str {
        "container"
    }

    fn run(&mut self, workspace: &Path, argv: &[String], limits: &Limits) -> CheckOutcome {
        if let Some(problem) = argv_problem(argv) {
            return CheckOutcome::errored(self.name(), argv, EXIT_SETUP, problem);
        }
        for value in [&self.runtime, &self.image] {
            if value.is_empty() || value.starts_with('-') {
                return CheckOutcome::errored(
                    self.name(),
                    argv,
                    EXIT_SETUP,
                    "runtime and image must be set and may not start with '-'",
                );
            }
        }
        if workspace.to_string_lossy().contains(',') {
            return CheckOutcome::errored(self.name(), argv, EXIT_SETUP, "the workspace path contains a comma");
        }
        // The image must already be present; its absence fails before the check starts. The
        // inspect output is discarded so it cannot be mistaken for check output.
        let inspect: Vec<String> =
            [self.runtime.as_str(), "image", "inspect", self.image.as_str()].iter().map(|s| s.to_string()).collect();
        match run_bounded(workspace, &inspect, &[], 30) {
            Bounded::Exited(0, _) => {}
            Bounded::Exited(code, _) => {
                return CheckOutcome::errored(
                    self.name(),
                    argv,
                    EXIT_SETUP,
                    format!("image {} is not present (inspect exit {code})", self.image),
                )
            }
            Bounded::TimedOut(_) => {
                return CheckOutcome::errored(self.name(), argv, EXIT_SETUP, "image inspect timed out")
            }
            Bounded::NotStarted(e) => {
                return CheckOutcome::errored(
                    self.name(),
                    argv,
                    EXIT_SETUP,
                    format!("container runtime {} unavailable: {e}", self.runtime),
                )
            }
        }
        let full = self.container_argv(workspace, argv);
        match run_bounded(workspace, &full, &[], limits.timeout_secs) {
            Bounded::Exited(code, output) => {
                let mut o = CheckOutcome::ran(self.name(), argv, code, &output, limits.tail_lines);
                // 125..127 are the runtime's own failures (could not create or start), not the check's.
                if (125..=127).contains(&code) {
                    o.state = CheckState::Errored;
                    o.detail = format!("the container runtime exited {code} before or instead of the check");
                }
                o
            }
            Bounded::TimedOut(_) => CheckOutcome::errored(
                self.name(),
                argv,
                EXIT_TIMEOUT,
                format!("timed out after {} s", limits.timeout_secs),
            ),
            Bounded::NotStarted(e) => {
                CheckOutcome::errored(self.name(), argv, EXIT_SETUP, format!("could not start: {e}"))
            }
        }
    }
}

/// A scripted runner for tests: returns the queued outcomes in order and records every call.
#[derive(Default)]
pub struct FakeRunner {
    pub script: std::collections::VecDeque<FakeExit>,
    pub calls: Vec<Vec<String>>,
}

#[derive(Clone, Debug)]
pub enum FakeExit {
    Exit(i32),
    Timeout,
    SetupError(String),
}

impl FakeRunner {
    pub fn with(script: impl IntoIterator<Item = FakeExit>) -> FakeRunner {
        FakeRunner { script: script.into_iter().collect(), calls: Vec::new() }
    }
}

impl Runner for FakeRunner {
    fn name(&self) -> &str {
        "fake"
    }

    fn run(&mut self, _workspace: &Path, argv: &[String], limits: &Limits) -> CheckOutcome {
        self.calls.push(argv.to_vec());
        match self.script.pop_front() {
            Some(FakeExit::Exit(code)) => {
                CheckOutcome::ran("fake", argv, code, format!("fake exit {code}\n").as_bytes(), limits.tail_lines)
            }
            Some(FakeExit::Timeout) => CheckOutcome::errored("fake", argv, EXIT_TIMEOUT, "timed out"),
            Some(FakeExit::SetupError(e)) => CheckOutcome::errored("fake", argv, EXIT_SETUP, e),
            // An unscripted call is an error, so a test can never pass by accident.
            None => CheckOutcome::errored("fake", argv, EXIT_SETUP, "the fake runner has no scripted result left"),
        }
    }
}
