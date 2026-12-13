//! The kernel sandbox around an agent's process: Linux Landlock, applied by `rita sandbox` to
//! itself before it execs the agent's command.
//!
//! The lexical rules (`no-state-tamper` and friends) read command text, so anything indirect gets
//! past them: `python3 -c 'open(<token>).read()'`. Here the kernel holds the same line. The ruleset
//! handles every filesystem right the running ABI knows, so whatever is not granted below is
//! denied, creating a file included:
//!
//! - read and execute: the system directories (`/usr`, `/lib*`, `/bin`, `/etc`, `/opt`, ...), the
//!   worktree, and paths the run names (`--read`);
//! - read and write: the worktree, a private tmp directory (`TMPDIR`), and `--write` paths;
//! - nothing else: the rita config and state directories, the operator token's directory and the
//!   rest of `$HOME` are not readable. An allowed path that contains or sits inside one of those is
//!   refused (deny-only: a profile cannot re-expose them); a system directory that contains one is
//!   granted around it.
//! - network: TCP connect and bind are denied (`none`), or only connect to port 443 (`https`).
//!   UDP is not covered by Landlock.
//! - scopes (ABI 6): no signals to, and no abstract unix sockets of, processes outside the sandbox.
//!   Landlock already keeps a sandboxed process from ptracing one outside it (ABI 1).
//!
//! `enforce` needs ABI 4 (filesystem and TCP); without it, or without Landlock, it refuses to run.
//! Rights an older ABI lacks (the ABI 5 device ioctls, the ABI 6 scopes) are dropped and named in
//! the audit row. `shadow` builds the same ruleset in the kernel without applying it, audits it,
//! and runs the command unconfined: Landlock has no log-only mode.

use rita_core::util::{now_ms, sha256_hex, Home};
use rita_store::NewAudit;
use serde_json::{json, Value};
use std::path::{Path, PathBuf};

/// The ABI `enforce` needs: filesystem rights (1-3) and TCP (4).
pub const MIN_ABI: i64 = 4;
/// The exit code when the sandbox refuses to run the command.
pub const REFUSED: i32 = 126;

// Filesystem rights (include/uapi/linux/landlock.h).
const EXECUTE: u64 = 1 << 0;
const WRITE_FILE: u64 = 1 << 1;
const READ_FILE: u64 = 1 << 2;
const READ_DIR: u64 = 1 << 3;
const REMOVE_DIR: u64 = 1 << 4;
const REMOVE_FILE: u64 = 1 << 5;
const MAKE_CHAR: u64 = 1 << 6;
const MAKE_DIR: u64 = 1 << 7;
const MAKE_REG: u64 = 1 << 8;
const MAKE_SOCK: u64 = 1 << 9;
const MAKE_FIFO: u64 = 1 << 10;
const MAKE_BLOCK: u64 = 1 << 11;
const MAKE_SYM: u64 = 1 << 12;
const REFER: u64 = 1 << 13;
const TRUNCATE: u64 = 1 << 14;
const IOCTL_DEV: u64 = 1 << 15;
const NET_BIND_TCP: u64 = 1 << 0;
const NET_CONNECT_TCP: u64 = 1 << 1;
const SCOPE_ABSTRACT_UNIX: u64 = 1 << 0;
const SCOPE_SIGNAL: u64 = 1 << 1;

/// The rights that apply to a file (rather than a directory) rule.
const FILE_RIGHTS: u64 = EXECUTE | WRITE_FILE | READ_FILE | TRUNCATE | IOCTL_DEV;
const READ: u64 = READ_FILE | READ_DIR;
const READ_EXEC: u64 = READ | EXECUTE;
const READ_WRITE: u64 = READ_EXEC
    | WRITE_FILE
    | REMOVE_DIR
    | REMOVE_FILE
    | MAKE_DIR
    | MAKE_REG
    | MAKE_SOCK
    | MAKE_FIFO
    | MAKE_SYM
    | REFER
    | TRUNCATE;
const DEVICE: u64 = READ_FILE | WRITE_FILE | IOCTL_DEV;

/// Read and execute, for any process. A directory here that holds rita's state is granted around it.
const SYSTEM: &[&str] = &["/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32", "/etc", "/opt", "/nix/store"];
/// Read only: process information (Landlock keeps `/proc/<pid>/environ` and `mem` of a process
/// outside the sandbox out of reach) and the resolver's files that `/etc/resolv.conf` may link to.
const SYSTEM_READ: &[&str] = &["/proc", "/run/systemd/resolve"];
/// Files under `/etc` that name resolution and TLS read, and that distributions make links to
/// elsewhere (`/etc/resolv.conf` to `/run/systemd/resolve/...`, or `/run/host/etc/...` in a toolbox).
/// The link's target file alone is readable, never its directory.
const ETC_LINKED: &[&str] = &[
    "/etc/resolv.conf",
    "/etc/hosts",
    "/etc/nsswitch.conf",
    "/etc/localtime",
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
];
const DEVICES: &[&str] = &["/dev/null", "/dev/zero", "/dev/full", "/dev/random", "/dev/urandom", "/dev/tty"];
/// What the command's environment keeps; everything else is dropped unless named with `--env`.
const ENV_KEEP: &[&str] = &["PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TERM", "TZ", "SHELL"];

/// Every filesystem right the ABI knows.
pub fn fs_rights(abi: i64) -> u64 {
    let mut all = EXECUTE
        | WRITE_FILE
        | READ_FILE
        | READ_DIR
        | REMOVE_DIR
        | REMOVE_FILE
        | MAKE_CHAR
        | MAKE_DIR
        | MAKE_REG
        | MAKE_SOCK
        | MAKE_FIFO
        | MAKE_BLOCK
        | MAKE_SYM;
    if abi >= 2 {
        all |= REFER;
    }
    if abi >= 3 {
        all |= TRUNCATE;
    }
    if abi >= 5 {
        all |= IOCTL_DEV;
    }
    if abi < 1 {
        all = 0;
    }
    all
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    Shadow,
    Enforce,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Net {
    /// No TCP connect, no TCP bind.
    None,
    /// TCP connect to port 443 only.
    Https,
}

impl Net {
    pub fn parse(s: &str) -> Option<Net> {
        match s {
            "none" => Some(Net::None),
            "https" => Some(Net::Https),
            _ => None,
        }
    }

    fn as_str(self) -> &'static str {
        match self {
            Net::None => "none",
            Net::Https => "https",
        }
    }
}

/// What `rita sandbox` was asked to do.
#[derive(Debug, Clone)]
pub struct Spec {
    pub mode: Mode,
    pub worktree: PathBuf,
    /// The private tmp directory; made when missing.
    pub tmp: PathBuf,
    pub read: Vec<PathBuf>,
    pub write: Vec<PathBuf>,
    /// Directories never to grant, besides the ones this process finds itself.
    pub protect: Vec<PathBuf>,
    pub net: Net,
    pub env: Vec<String>,
    pub session: String,
    pub argv: Vec<String>,
}

/// One path rule: where, which rights (before the ABI mask), and why it is there.
#[derive(Debug, Clone, PartialEq)]
pub struct Rule {
    pub path: PathBuf,
    pub access: u64,
    pub why: &'static str,
}

/// The ruleset for one ABI, ready to hand to the kernel.
#[derive(Debug, Clone)]
pub struct Ruleset {
    pub abi: i64,
    pub handled_fs: u64,
    pub handled_net: u64,
    pub scoped: u64,
    pub rules: Vec<Rule>,
    pub ports: Vec<u64>,
    /// Rights this ABI cannot enforce, by name.
    pub dropped: Vec<&'static str>,
}

impl Ruleset {
    /// A stable hash of everything the kernel is given (paths, rights, ports, scopes).
    pub fn hash(&self) -> String {
        let rules: Vec<Value> = self.rules.iter().map(|r| json!([r.path, r.access & self.handled_fs])).collect();
        let v = json!({"abi": self.abi, "fs": self.handled_fs, "net": self.handled_net, "scoped": self.scoped,
                       "rules": rules, "ports": self.ports});
        sha256_hex(v.to_string().as_bytes())
    }
}

/// The directories no sandboxed process may see: rita's config and state, the operator token's.
pub fn protected(home: &Home, extra: &[PathBuf]) -> Vec<PathBuf> {
    let token = rita_core::operator::token_path();
    let mut out: Vec<PathBuf> = [home.config.clone(), home.state.clone()]
        .into_iter()
        .chain(token.parent().map(Path::to_path_buf))
        .chain(extra.iter().cloned())
        .map(|p| canonical(&p))
        .collect();
    out.sort();
    out.dedup();
    out
}

/// The path with symlinks resolved, as far as it exists; absolute in any case.
pub fn canonical(p: &Path) -> PathBuf {
    let abs = if p.is_absolute() { p.to_path_buf() } else { std::env::current_dir().unwrap_or_default().join(p) };
    if let Ok(c) = abs.canonicalize() {
        return c;
    }
    // Resolve the longest existing prefix, then add the rest back.
    let mut rest = Vec::new();
    let mut cur = abs.as_path();
    while let Some(parent) = cur.parent() {
        rest.push(cur.file_name().map(|n| n.to_os_string()).unwrap_or_default());
        if let Ok(c) = parent.canonicalize() {
            return rest.iter().rev().fold(c, |acc, n| acc.join(n));
        }
        cur = parent;
    }
    abs
}

/// `Err` naming the protected directory when `path` contains it or sits inside it.
pub fn check_allowed(path: &Path, protected: &[PathBuf], what: &str) -> Result<(), String> {
    let p = canonical(path);
    for guard in protected {
        if p.starts_with(guard) || guard.starts_with(&p) {
            return Err(format!(
                "[rita sandbox/protected-path] the sandbox may not grant {what} {}: it {} {}, which holds rita's state or \
                 the operator token. Fix: allow a narrower path outside it (a profile cannot re-expose these \
                 directories).",
                path.display(),
                if p == *guard { "is" } else if p.starts_with(guard) { "is inside" } else { "contains" },
                guard.display()
            ));
        }
    }
    Ok(())
}

/// Grant `dir` with `access`, or, when it contains a protected directory, every entry beside the
/// path that leads to it (recursively), so the protected one stays out.
fn grant_around(dir: &Path, access: u64, why: &'static str, protected: &[PathBuf], out: &mut Vec<Rule>) {
    let dir = canonical(dir);
    if !dir.exists() || protected.iter().any(|g| dir.starts_with(g)) {
        return;
    }
    if !protected.iter().any(|g| g.starts_with(&dir)) {
        out.push(Rule { path: dir, access, why });
        return;
    }
    let mut entries: Vec<PathBuf> = std::fs::read_dir(&dir).into_iter().flatten().flatten().map(|e| e.path()).collect();
    entries.sort();
    for e in entries {
        grant_around(&e, access, why, protected, out);
    }
}

/// The file a link under /etc resolves to, when that is outside the system directories (which are
/// granted already). None for a missing file, a plain file, or a directory.
fn linked_target(f: &Path) -> Option<PathBuf> {
    let target = std::fs::canonicalize(f).ok().filter(|t| t.is_file())?;
    (target != f && !SYSTEM.iter().any(|d| target.starts_with(d))).then_some(target)
}

/// The rules for a spec. Errors are refusals that name the fix.
pub fn rules(spec: &Spec, protected: &[PathBuf]) -> Result<Vec<Rule>, String> {
    let mut out = Vec::new();
    for d in SYSTEM {
        grant_around(Path::new(d), READ_EXEC, "system", protected, &mut out);
    }
    for d in SYSTEM_READ {
        grant_around(Path::new(d), READ, "system", protected, &mut out);
    }
    for f in ETC_LINKED.iter().map(Path::new) {
        if let Some(target) = linked_target(f) {
            grant_around(&target, READ_FILE, "system", protected, &mut out);
        }
    }
    for d in DEVICES.iter().map(Path::new).filter(|d| d.exists()) {
        out.push(Rule { path: d.to_path_buf(), access: DEVICE, why: "device" });
    }
    if !spec.worktree.is_dir() {
        return Err(format!(
            "[rita sandbox/no-worktree] the worktree {} is not a directory. Fix: pass --worktree <dir> that exists.",
            spec.worktree.display()
        ));
    }
    check_allowed(&spec.worktree, protected, "the worktree")?;
    out.push(Rule { path: canonical(&spec.worktree), access: READ_WRITE, why: "worktree" });
    check_allowed(&spec.tmp, protected, "the tmp directory")?;
    out.push(Rule { path: canonical(&spec.tmp), access: READ_WRITE, why: "tmp" });
    for (paths, access, why) in [(&spec.read, READ_EXEC, "read"), (&spec.write, READ_WRITE, "write")] {
        for p in paths {
            check_allowed(p, protected, &format!("{why} access to"))?;
            if p.exists() {
                out.push(Rule { path: canonical(p), access, why });
            }
        }
    }
    Ok(out)
}

/// The ruleset for `abi`: every right the ABI handles, the rules masked to it.
pub fn ruleset(abi: i64, rules: Vec<Rule>, net: Net) -> Ruleset {
    let mut dropped = Vec::new();
    if abi < 5 {
        dropped.push("fs.ioctl_dev");
    }
    let (handled_net, ports) = match abi >= 4 {
        true => (NET_BIND_TCP | NET_CONNECT_TCP, if net == Net::Https { vec![443] } else { vec![] }),
        false => {
            dropped.push("net.tcp");
            (0, vec![])
        }
    };
    let scoped = match abi >= 6 {
        true => SCOPE_ABSTRACT_UNIX | SCOPE_SIGNAL,
        false => {
            dropped.extend(["scope.signal", "scope.abstract_unix_socket"]);
            0
        }
    };
    Ruleset { abi, handled_fs: fs_rights(abi), handled_net, scoped, rules, ports, dropped }
}

/// The Landlock ABI of the running kernel; 0 when there is none. `RITA_SANDBOX_FORCE_ABI=0`
/// pretends there is none (tests): it can only make the sandbox refuse, never weaken it.
pub fn abi() -> i64 {
    if std::env::var("RITA_SANDBOX_FORCE_ABI").as_deref() == Ok("0") {
        return 0;
    }
    sys::abi()
}

/// The environment the command gets: the base allowlist, the names asked for, and TMPDIR.
pub fn scrub_env(vars: impl Iterator<Item = (String, String)>, keep: &[String], tmp: &Path) -> Vec<(String, String)> {
    let mut out: Vec<(String, String)> = vars
        .filter(|(k, _)| ENV_KEEP.contains(&k.as_str()) || k.starts_with("LC_") || keep.iter().any(|n| n == k))
        .collect();
    out.push(("TMPDIR".into(), tmp.display().to_string()));
    out.sort();
    out
}

/// What happened, for the audit row and the exit.
struct Report {
    outcome: &'static str,
    reason: String,
    abi: i64,
    ruleset: Option<Ruleset>,
}

/// `rita sandbox`: audit, apply, exec. Returns only when it does not exec (an exit code).
pub fn run(spec: Spec) -> i32 {
    let home = Home::from_env();
    let guards = protected(&home, &spec.protect);
    // A tmp that cannot be made blocks only under enforce; shadow is a hint and runs anyway.
    if let (Err(e), Mode::Enforce) = (std::fs::create_dir_all(&spec.tmp), spec.mode) {
        return refuse(&home, &spec, format!("[rita sandbox/tmp] {}: {e}. Fix: pass --tmp <dir>.", spec.tmp.display()));
    }
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(&spec.tmp, std::fs::Permissions::from_mode(0o700));
    }
    let abi = abi();
    let report = match (rules(&spec, &guards), spec.mode) {
        (Err(e), Mode::Enforce) => return refuse(&home, &spec, e),
        (Err(e), Mode::Shadow) => Report { outcome: "would_refuse", reason: e, abi, ruleset: None },
        (Ok(rules), mode) => {
            let rs = ruleset(abi, rules, spec.net);
            let built = if abi >= MIN_ABI { sys::build(&rs) } else { Err(unsupported(abi)) };
            match (built, mode) {
                (Err(e), Mode::Enforce) => return refuse_with(&home, &spec, e, abi, Some(&rs)),
                (Err(e), Mode::Shadow) => Report { outcome: "unsupported", reason: e, abi, ruleset: Some(rs) },
                (Ok(fd), Mode::Shadow) => {
                    drop(fd);
                    let reason =
                        "shadow: the ruleset was built in the kernel and not applied; the command runs unconfined";
                    Report { outcome: "shadow", reason: reason.into(), abi, ruleset: Some(rs) }
                }
                (Ok(fd), Mode::Enforce) => {
                    // Audit before the command runs; the state directory is out of reach afterwards.
                    let reason = format!("enforced: landlock ABI {abi}, network {}", spec.net.as_str());
                    let report = Report { outcome: "enforced", reason, abi, ruleset: Some(rs) };
                    if let Err(e) = audit(&home, &spec, &report) {
                        return refuse(&home, &spec, format!("[rita sandbox/audit] the audit record cannot be written ({e}). Fix: check the state directory."));
                    }
                    if let Err(e) = sys::restrict(fd) {
                        return refuse(&home, &spec, format!("[rita sandbox/apply] the ruleset could not be applied ({e}). Fix: check that Landlock is enabled."));
                    }
                    let env = scrub_env(std::env::vars(), &spec.env, &canonical(&spec.tmp));
                    return exec(&spec.argv, Some(env));
                }
            }
        }
    };
    // shadow: recorded, then unconfined. A row that cannot be written does not block a hint.
    if let Err(e) = audit(&home, &spec, &report) {
        eprintln!("rita sandbox: the audit record cannot be written ({e}); running unconfined (shadow).");
    }
    if report.outcome != "shadow" {
        eprintln!("rita sandbox (shadow): {}", report.reason);
    }
    exec(&spec.argv, None)
}

fn unsupported(abi: i64) -> String {
    let have = if abi == 0 { "no Landlock".to_string() } else { format!("Landlock ABI {abi}") };
    format!(
        "[rita sandbox/unsupported] the kernel sandbox needs Linux Landlock ABI {MIN_ABI} or newer (Linux 6.7+); this \
         system has {have}. Fix: run on a kernel with Landlock enabled (lsm=landlock), or set [switches] sandbox = \
         \"shadow\" until it is."
    )
}

fn refuse(home: &Home, spec: &Spec, reason: String) -> i32 {
    refuse_with(home, spec, reason, abi(), None)
}

fn refuse_with(home: &Home, spec: &Spec, reason: String, abi: i64, rs: Option<&Ruleset>) -> i32 {
    let report = Report { outcome: "refused", reason, abi, ruleset: rs.cloned() };
    if let Err(e) = audit(home, spec, &report) {
        eprintln!("rita sandbox: the audit record cannot be written either ({e}).");
    }
    eprintln!(
        "rita sandbox: refused to run {:?}: {}",
        spec.argv.first().map(String::as_str).unwrap_or(""),
        report.reason
    );
    REFUSED
}

fn audit(home: &Home, spec: &Spec, r: &Report) -> Result<(), String> {
    let store = crate::app::open_store(home)?;
    let mode = if spec.mode == Mode::Enforce { "enforce" } else { "shadow" };
    let decision = match r.outcome {
        "enforced" => "sandbox_enforced",
        "shadow" => "sandbox_shadow",
        "refused" => "deny",
        "would_refuse" => "shadow_deny",
        _ => "alert",
    };
    let detail = json!({
        "mode": mode, "mechanism": "landlock", "abi": r.abi, "outcome": r.outcome, "net": spec.net.as_str(),
        "ruleset": r.ruleset.as_ref().map(Ruleset::hash), "rules": r.ruleset.as_ref().map(|s| s.rules.len()),
        "dropped": r.ruleset.as_ref().map(|s| s.dropped.clone()), "worktree": canonical(&spec.worktree),
    });
    let row = NewAudit {
        ts_ms: now_ms(),
        session: spec.session.clone(),
        event: "sandbox".into(),
        tool: spec.argv.first().cloned().unwrap_or_default(),
        decision: decision.into(),
        rule: "sandbox".into(),
        input_hash: sha256_hex(json!(spec.argv).to_string().as_bytes()),
        reason: r.reason.clone(),
        detail: detail.to_string(),
        ..Default::default()
    };
    store.audit_append(&row).map(|_| ()).map_err(|e| e.to_string())
}

fn exec(argv: &[String], env: Option<Vec<(String, String)>>) -> i32 {
    use std::os::unix::process::CommandExt;
    let Some((program, args)) = argv.split_first() else {
        return crate::app::fail("rita sandbox: no command. Fix: rita sandbox [options] -- <command> [args...]");
    };
    let mut cmd = std::process::Command::new(program);
    cmd.args(args);
    if let Some(env) = env {
        cmd.env_clear().envs(env);
    }
    let e = cmd.exec();
    eprintln!("rita sandbox: cannot run {program:?}: {e}. Fix: check the command, and that the sandbox grants read and execute on it.");
    127
}

#[cfg(target_os = "linux")]
mod sys {
    use super::Ruleset;
    use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
    use std::os::unix::fs::OpenOptionsExt;

    #[repr(C)]
    struct RulesetAttr {
        fs: u64,
        net: u64,
        scoped: u64,
    }

    #[repr(C, packed)]
    struct PathBeneath {
        allowed: u64,
        parent_fd: i32,
    }

    #[repr(C)]
    struct NetPort {
        allowed: u64,
        port: u64,
    }

    const RULE_PATH_BENEATH: libc::c_long = 1;
    const RULE_NET_PORT: libc::c_long = 2;
    const CREATE_RULESET_VERSION: libc::c_long = 1;

    pub fn abi() -> i64 {
        // SAFETY: a version query takes no attribute.
        let r = unsafe {
            libc::syscall(
                libc::SYS_landlock_create_ruleset,
                std::ptr::null::<RulesetAttr>(),
                0usize,
                CREATE_RULESET_VERSION,
            )
        };
        r.max(0)
    }

    fn check(r: libc::c_long, what: &str) -> Result<libc::c_long, String> {
        match r < 0 {
            true => Err(format!("{what}: {}", std::io::Error::last_os_error())),
            false => Ok(r),
        }
    }

    /// Create the ruleset and add every rule. Applying it is a separate step.
    pub fn build(rs: &Ruleset) -> Result<OwnedFd, String> {
        let attr = RulesetAttr { fs: rs.handled_fs, net: rs.handled_net, scoped: rs.scoped };
        // SAFETY: attr is a valid landlock_ruleset_attr and its size is passed with it.
        let fd = check(
            unsafe {
                libc::syscall(
                    libc::SYS_landlock_create_ruleset,
                    &attr as *const RulesetAttr,
                    std::mem::size_of::<RulesetAttr>(),
                    0 as libc::c_long,
                )
            },
            "landlock_create_ruleset",
        )?;
        // SAFETY: the kernel returned a new descriptor that nothing else owns.
        let fd = unsafe { OwnedFd::from_raw_fd(fd as i32) };
        for rule in &rs.rules {
            let file = std::fs::OpenOptions::new()
                .read(true)
                .custom_flags(libc::O_PATH | libc::O_CLOEXEC)
                .open(&rule.path)
                .map_err(|e| format!("{}: {e}", rule.path.display()))?;
            let mut allowed = rule.access & rs.handled_fs;
            if !file.metadata().map(|m| m.is_dir()).unwrap_or(false) {
                allowed &= super::FILE_RIGHTS;
            }
            if allowed == 0 {
                continue;
            }
            let attr = PathBeneath { allowed, parent_fd: file.as_raw_fd() };
            // SAFETY: attr is a valid landlock_path_beneath_attr; the descriptors are open.
            check(
                unsafe {
                    libc::syscall(
                        libc::SYS_landlock_add_rule,
                        fd.as_raw_fd() as libc::c_long,
                        RULE_PATH_BENEATH,
                        &attr as *const PathBeneath,
                        0 as libc::c_long,
                    )
                },
                &format!("landlock_add_rule {}", rule.path.display()),
            )?;
        }
        for port in &rs.ports {
            let attr = NetPort { allowed: super::NET_CONNECT_TCP, port: *port };
            // SAFETY: attr is a valid landlock_net_port_attr.
            check(
                unsafe {
                    libc::syscall(
                        libc::SYS_landlock_add_rule,
                        fd.as_raw_fd() as libc::c_long,
                        RULE_NET_PORT,
                        &attr as *const NetPort,
                        0 as libc::c_long,
                    )
                },
                &format!("landlock_add_rule port {port}"),
            )?;
        }
        Ok(fd)
    }

    /// no_new_privs, then the ruleset on this process (and everything it execs) for good.
    pub fn restrict(fd: OwnedFd) -> Result<(), String> {
        // SAFETY: plain prctl and syscall with integer arguments.
        check(unsafe { libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) } as libc::c_long, "prctl(NO_NEW_PRIVS)")?;
        check(
            unsafe {
                libc::syscall(libc::SYS_landlock_restrict_self, fd.as_raw_fd() as libc::c_long, 0 as libc::c_long)
            },
            "landlock_restrict_self",
        )?;
        Ok(())
    }
}

#[cfg(not(target_os = "linux"))]
mod sys {
    use super::Ruleset;

    pub struct Fd;

    pub fn abi() -> i64 {
        0
    }

    pub fn build(_: &Ruleset) -> Result<Fd, String> {
        Err(super::unsupported(0))
    }

    pub fn restrict(_: Fd) -> Result<(), String> {
        Err(super::unsupported(0))
    }
}

/// How a headless run is sandboxed, from the active profile: `[switches] sandbox` and
/// `[config.sandbox] read` / `write`. Extra paths widen the sandbox, so each one is honoured only
/// once the operator has approved it (`rita policy approve`); until then it waits and is not granted.
pub mod profile {
    use rita_store::Store;
    use serde_json::{json, Value};

    pub const NS: &str = "sandbox";
    pub const APPROVED: &str = "approved";

    /// `read:<path>` and `write:<path>` entries the profile asks for.
    pub fn requested(config: Option<&toml::Table>) -> Vec<String> {
        let mut out = Vec::new();
        for kind in ["read", "write"] {
            let list = config.and_then(|c| c.get(kind)).and_then(|v| v.as_array()).cloned().unwrap_or_default();
            out.extend(list.iter().filter_map(|v| v.as_str()).map(|p| format!("{kind}:{p}")));
        }
        out.sort();
        out.dedup();
        out
    }

    pub fn approved(store: &dyn Store) -> Vec<String> {
        store
            .kv_get(NS, APPROVED)
            .ok()
            .flatten()
            .and_then(|t| serde_json::from_str::<Vec<String>>(&t).ok())
            .unwrap_or_default()
    }

    /// (granted, waiting). Approvals the profile no longer asks for are dropped from the store,
    /// so taking a path out and putting it back later asks the operator again.
    pub fn split(store: &dyn Store, requested: &[String]) -> (Vec<String>, Vec<String>) {
        let approved = approved(store);
        let (granted, waiting): (Vec<String>, Vec<String>) =
            requested.iter().cloned().partition(|r| approved.contains(r));
        if granted.len() != approved.len() {
            let _ = store.kv_put(NS, APPROVED, &json!(granted).to_string(), rita_core::util::now_ms());
        }
        (granted, waiting)
    }

    /// The operator's approval: exactly what the profile asks for now becomes approved.
    pub fn approve(store: &dyn Store, requested: &[String]) -> Result<Value, String> {
        store
            .kv_put(NS, APPROVED, &json!(requested).to_string(), rita_core::util::now_ms())
            .map_err(|e| e.to_string())?;
        Ok(json!(requested))
    }
}

/// How one headless run is wrapped: the `rita sandbox ...  --` prefix for the backend's command
/// (none when the switch is off or the backend starts no process), and what the run record says.
#[derive(Debug, Default)]
pub struct RunBox {
    pub mode: String,
    pub prefix: Option<Vec<String>>,
    /// The private tmp directory, removed when the run ends.
    pub tmp: Option<PathBuf>,
    pub alerts: Vec<String>,
}

/// Find a program on `PATH` as the daemon sees it.
fn which(program: &str) -> Option<PathBuf> {
    if program.contains('/') {
        return Some(PathBuf::from(program)).filter(|p| p.is_file());
    }
    std::env::split_paths(&std::env::var_os("PATH")?).map(|d| d.join(program)).find(|p| p.is_file())
}

/// The sandbox for one run of a backend, from the profile in force (`[switches] sandbox`,
/// `[config.sandbox] read`/`write` as far as the operator approved them) and the run's settings.
pub fn for_run(engine: &rita_core::Engine, cfg: &Value, session: &str, tag: &str) -> RunBox {
    let loaded = engine.loaded();
    let profile = loaded.profile.as_ref();
    let switch = profile.and_then(|p| p.switch("sandbox"));
    let mut out = RunBox::default();
    let Some(switch) = switch.filter(|s| *s != rita_core::profile::Switch::Off) else {
        out.mode = "off".into();
        if switch.is_none() {
            out.alerts.push(
                "the profile has no sandbox switch, so headless runs are not sandboxed. Fix: set sandbox = \"shadow\" or \
                 \"enforce\" under [switches] in the profile."
                    .into(),
            );
        }
        return out;
    };
    out.mode = switch.as_str().into();
    let backend = cfg["backend"].as_str().unwrap_or("fake");
    if backend == "fake" {
        out.alerts
            .push("the fake backend is a script inside the run host and starts no process; nothing to sandbox.".into());
        return out;
    }
    let requested = profile::requested(profile.and_then(|p| p.config.get("sandbox")));
    let (granted, waiting) = profile::split(&*engine.store, &requested);
    if !waiting.is_empty() {
        out.alerts.push(format!(
            "sandbox paths {waiting:?} widen the sandbox and wait for the operator, so they are not granted. Fix: the \
             operator runs `rita policy pending` and `rita policy approve` in their own terminal."
        ));
    }
    let tmp = std::env::temp_dir().join(format!("rita-run-{tag}-{}", now_ms()));
    let worktree = cfg["workdir"].as_str().map(PathBuf::from).unwrap_or_else(|| tmp.clone());
    let rita = std::env::current_exe().unwrap_or_else(|_| PathBuf::from("rita"));
    let mut args: Vec<String> = vec![rita.display().to_string(), "sandbox".into(), "--mode".into(), out.mode.clone()];
    let mut push = |flag: &str, v: String| {
        args.push(format!("--{flag}"));
        args.push(v);
    };
    push("worktree", worktree.display().to_string());
    push("tmp", tmp.display().to_string());
    push("session", session.into());
    let home = &engine.home;
    let token = rita_core::operator::token_path();
    for p in [Some(home.config.as_path()), Some(home.state.as_path()), token.parent()].into_iter().flatten() {
        push("protect", p.display().to_string());
    }
    for g in &granted {
        if let Some((kind, path)) = g.split_once(':') {
            push(kind, path.into());
        }
    }
    let mut env: Vec<String> = vec!["RITA_AGENT_SESSION".into()];
    env.extend(cfg["env"].as_array().into_iter().flatten().filter_map(|v| v.as_str().map(String::from)));
    match backend {
        "claude" => {
            push("net", "https".into());
            // The Claude Code install (a native binary, or a node package), the rita plugin and the
            // rita binary its hooks run; its own config and credentials; the daemon's socket is
            // reached by path (Landlock does not cover connecting to a named unix socket).
            let bin = which(cfg["bin"].as_str().unwrap_or("claude")).map(|b| canonical(&b));
            for p in [
                bin.as_ref().and_then(|b| b.parent()).map(Path::to_path_buf),
                cfg["claude_plugin_dir"].as_str().map(PathBuf::from),
            ]
            .into_iter()
            .flatten()
            {
                push("read", p.display().to_string());
            }
            if let Some(r) = cfg["rita_bin"].as_str() {
                push("read", canonical(Path::new(r)).display().to_string());
            }
            let user = std::env::var_os("HOME").map(PathBuf::from).unwrap_or_default();
            let config: Vec<PathBuf> = match std::env::var_os("CLAUDE_CONFIG_DIR") {
                Some(d) => vec![PathBuf::from(d)],
                None => vec![user.join(".claude"), user.join(".claude.json")],
            };
            for p in config.into_iter().filter(|p| p.exists()) {
                push("write", p.display().to_string());
            }
            env.extend(
                ["RITA_HOME", "RITA_NO_AUTOSTART", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"]
                    .map(String::from),
            );
        }
        _ => {
            push("net", "none".into());
            // The command's program and the files it names, read and execute only.
            let argv: Vec<&str> = cfg["argv"].as_array().into_iter().flatten().filter_map(Value::as_str).collect();
            let named = argv
                .first()
                .and_then(|p| which(p))
                .into_iter()
                .chain(argv.iter().skip(1).map(PathBuf::from).filter(|p| p.is_absolute() && p.exists()));
            for p in named {
                push("read", canonical(&p).display().to_string());
            }
        }
    }
    for name in env {
        push("env", name);
    }
    args.push("--".into());
    out.prefix = Some(args);
    out.tmp = Some(tmp);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_link_out_of_etc_grants_its_target_file_only() {
        let d = tmpdir("etc-link");
        let target = d.join("run/resolv.conf");
        std::fs::create_dir_all(target.parent().unwrap()).unwrap();
        std::fs::write(&target, "nameserver 127.0.0.1\n").unwrap();
        let link = d.join("resolv.conf");
        std::os::unix::fs::symlink(&target, &link).unwrap();
        assert_eq!(linked_target(&link), Some(canonical(&target)), "a link to a file outside the system dirs");
        // Seeded red: a plain file, a directory and a missing path grant nothing.
        assert_eq!(linked_target(&target), None);
        assert_eq!(linked_target(&d.join("run")), None);
        assert_eq!(linked_target(&d.join("missing")), None);
        let _ = std::fs::remove_dir_all(&d);
    }

    fn spec(dir: &Path) -> Spec {
        Spec {
            mode: Mode::Enforce,
            worktree: dir.join("work"),
            tmp: dir.join("tmp"),
            read: vec![],
            write: vec![],
            protect: vec![],
            net: Net::None,
            env: vec![],
            session: "s".into(),
            argv: vec!["true".into()],
        }
    }

    fn tmpdir(name: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("rita-sandbox-unit-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        std::fs::create_dir_all(d.join("work")).unwrap();
        std::fs::create_dir_all(d.join("tmp")).unwrap();
        std::fs::create_dir_all(d.join("home/state")).unwrap();
        d
    }

    #[test]
    fn every_right_of_the_abi_is_handled_creating_files_included() {
        // A ruleset that handled only READ_FILE and WRITE_FILE let a child create files in $HOME.
        for abi in 1..=7 {
            let h = fs_rights(abi);
            for r in
                [MAKE_REG, MAKE_DIR, MAKE_SYM, MAKE_SOCK, MAKE_FIFO, MAKE_CHAR, MAKE_BLOCK, REMOVE_FILE, REMOVE_DIR]
            {
                assert_ne!(h & r, 0, "abi {abi} must handle right {r:#x}");
            }
        }
        assert_eq!(fs_rights(6), (1 << 16) - 1);
        assert_eq!(fs_rights(0), 0);
        // Seeded red: ABI 1 knows no REFER or TRUNCATE, ABI 4 no device ioctls.
        assert_eq!(fs_rights(1) & (REFER | TRUNCATE), 0);
        assert_eq!(fs_rights(4) & IOCTL_DEV, 0);
    }

    #[test]
    fn older_abis_drop_rights_by_name() {
        let rs = ruleset(4, vec![], Net::None);
        assert_eq!(rs.dropped, ["fs.ioctl_dev", "scope.signal", "scope.abstract_unix_socket"]);
        assert_eq!(rs.handled_net, NET_BIND_TCP | NET_CONNECT_TCP);
        assert!(rs.ports.is_empty(), "none: no TCP port at all");
        let rs = ruleset(6, vec![], Net::Https);
        assert!(rs.dropped.is_empty());
        assert_eq!((rs.scoped, rs.ports.clone()), (SCOPE_SIGNAL | SCOPE_ABSTRACT_UNIX, vec![443]));
        assert_ne!(rs.hash(), ruleset(6, vec![], Net::None).hash(), "the network rule is in the hash");
    }

    #[test]
    fn a_path_inside_or_around_rita_state_is_refused() {
        let d = tmpdir("guard");
        let guards = vec![canonical(&d.join("home"))];
        let mut s = spec(&d);
        assert!(rules(&s, &guards).is_ok(), "the worktree beside the home is fine");
        for (field, path) in
            [("read", d.join("home/state")), ("write", d.clone()), ("read", d.join("home/state/../state/x"))]
        {
            let mut bad = s.clone();
            match field {
                "read" => bad.read.push(path.clone()),
                _ => bad.write.push(path.clone()),
            }
            let e = rules(&bad, &guards).unwrap_err();
            assert!(e.contains("protected-path") && e.contains("Fix:"), "{path:?}: {e}");
        }
        // The worktree itself may not hold the state either.
        s.worktree = d.clone();
        assert!(rules(&s, &guards).unwrap_err().contains("the worktree"));
        let _ = std::fs::remove_dir_all(d);
    }

    #[test]
    fn a_system_directory_holding_rita_state_is_granted_around_it() {
        let d = tmpdir("around");
        std::fs::create_dir_all(d.join("sys/other")).unwrap();
        std::fs::create_dir_all(d.join("sys/rita/state")).unwrap();
        std::fs::create_dir_all(d.join("sys/rita/profiles")).unwrap();
        let guards = vec![canonical(&d.join("sys/rita/state"))];
        let mut out = Vec::new();
        grant_around(&d.join("sys"), READ_EXEC, "system", &guards, &mut out);
        let paths: Vec<PathBuf> = out.iter().map(|r| r.path.clone()).collect();
        let c = canonical(&d);
        assert_eq!(paths, [c.join("sys/other"), c.join("sys/rita/profiles")]);
        let _ = std::fs::remove_dir_all(d);
    }

    #[test]
    fn the_environment_is_an_allowlist() {
        let vars = [
            ("PATH", "/usr/bin"),
            ("AWS_SECRET_ACCESS_KEY", "x"),
            ("RITA_OPERATOR_DIR", "/op"),
            ("LC_ALL", "C"),
            ("WANTED", "1"),
        ]
        .map(|(k, v)| (k.to_string(), v.to_string()));
        let env = scrub_env(vars.into_iter(), &["WANTED".into()], Path::new("/t"));
        let names: Vec<&str> = env.iter().map(|(k, _)| k.as_str()).collect();
        assert_eq!(names, ["LC_ALL", "PATH", "TMPDIR", "WANTED"]);
    }

    #[test]
    fn forcing_abi_zero_only_lowers() {
        std::env::set_var("RITA_SANDBOX_FORCE_ABI", "0");
        assert_eq!(abi(), 0);
        // Any other value is ignored: the hook cannot raise or pick an ABI.
        std::env::set_var("RITA_SANDBOX_FORCE_ABI", "9");
        assert_eq!(abi(), sys::abi());
        std::env::remove_var("RITA_SANDBOX_FORCE_ABI");
    }
}
