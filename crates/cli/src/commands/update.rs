//! `rita update`: replace this installed rita with the latest release of its channel.
//!
//! An installed release is `<dir>/rita/rita-<target>/bin/rita` (stable) or
//! `<dir>/rita/rita-beta-<target>/bin/rita` (beta), beside `share/rita/install.sh`, as `install.sh`
//! lays it out. `update` runs that installer (download, sha256 check, unpack, relink) for the same
//! channel and directory, then stops the daemon; the next hook starts the new one, and hooks
//! enforce in-process meanwhile. A rita built from a checkout is not touched.
//!
//! The repository the releases come from is the one `install.sh` recorded in `<dir>/rita/source`
//! (`repo=owner/name`), so an install from a fork updates from that fork. `--repo` switches it; an
//! install with no record (older installers) uses the default, as the installer does.

use crate::app;
use clap::{Arg, ArgAction, ArgMatches, Command};
use serde_json::json;
use std::path::{Path, PathBuf};
use std::time::Duration;

pub fn command() -> Command {
    Command::new("update")
        .about("Update this installed rita to the latest release of its channel (or another channel or version)")
        .arg(Arg::new("channel").long("channel").value_parser(["stable", "beta"]).help("Switch channel (default: the installed one)"))
        .arg(Arg::new("version").long("version").value_name("TAG").help("A release tag such as v0.3.0; overrides the channel"))
        .arg(Arg::new("repo").long("repo").value_name("OWNER/NAME").help("Install from this repository's releases, such as a fork (default: the one installed from)"))
        .arg(Arg::new("dry-run").long("dry-run").action(ArgAction::SetTrue).help("Say what would be installed, and change nothing"))
}

/// The installer's directory, the installed channel and the bundled installer, when `exe` is a
/// release laid out by `install.sh`. Anything else is None, so nothing outside an install is
/// ever replaced.
pub fn installed(exe: &Path) -> Option<(PathBuf, &'static str, PathBuf)> {
    let bin = exe.parent()?;
    let pkg = bin.parent()?;
    let base = pkg.parent()?;
    if bin.file_name()? != "bin" || base.file_name()? != "rita" || exe.file_name()? != "rita" {
        return None;
    }
    let name = pkg.file_name()?.to_str()?;
    let channel = if name.starts_with("rita-beta-") {
        "beta"
    } else if name.starts_with("rita-") {
        "stable"
    } else {
        return None;
    };
    let script = pkg.join("share/rita/install.sh");
    if !script.is_file() {
        return None;
    }
    Some((base.parent()?.to_path_buf(), channel, script))
}

/// The repository the installer uses when none is given.
pub const DEFAULT_REPO: &str = "alexjpaz/rita";

/// The repository `install.sh` recorded for the install under `dir` (`<dir>/rita/source`).
pub fn recorded_repo(dir: &Path) -> Option<String> {
    let text = std::fs::read_to_string(dir.join("rita/source")).ok()?;
    text.lines().find_map(|l| l.strip_prefix("repo=")).map(str::trim).filter(|r| valid_repo(r)).map(String::from)
}

/// `owner/name`, each part letters, digits, `-`, `_` or `.`: what GitHub allows, and nothing a URL could be bent with.
pub fn valid_repo(r: &str) -> bool {
    let ok = |p: &str| !p.is_empty() && p != "." && p != ".." && p.chars().all(|c| c.is_ascii_alphanumeric() || "-_.".contains(c));
    matches!(r.split_once('/'), Some((o, n)) if ok(o) && ok(n))
}

pub fn run(m: &ArgMatches) -> i32 {
    let exe = std::env::current_exe().and_then(|p| p.canonicalize());
    let Some((dir, current, script)) = exe.as_deref().ok().and_then(installed) else {
        eprintln!(
            "rita update: this rita was not installed from a release ({}). Fix: in a checkout, `git pull && make build`; \
             otherwise install with the one-line installer in the README.",
            exe.map(|p| p.display().to_string()).unwrap_or_else(|e| e.to_string())
        );
        return 1;
    };
    let version = m.get_one::<String>("version").cloned().unwrap_or_default();
    let channel = m.get_one::<String>("channel").map(String::as_str).unwrap_or(current);
    let repo = match m.get_one::<String>("repo") {
        Some(r) if valid_repo(r) => r.clone(),
        Some(r) => {
            eprintln!("rita update: --repo {r:?} is not owner/name. Fix: e.g. --repo {DEFAULT_REPO}");
            return 1;
        }
        None => recorded_repo(&dir).unwrap_or_else(|| DEFAULT_REPO.to_string()),
    };
    let what = if version.is_empty() { format!("the latest {channel} release") } else { version.clone() };
    println!("rita update: {} -> {what} of {repo}, into {}", env!("RITA_VERSION"), dir.join("rita").display());
    if m.get_flag("dry-run") {
        return 0;
    }
    // The installer replaces the directory it came from: run a copy of it.
    let copy = std::env::temp_dir().join(format!("rita-install-{}.sh", std::process::id()));
    if let Err(e) = std::fs::copy(&script, &copy) {
        eprintln!("rita update: could not copy {}: {e}", script.display());
        return 1;
    }
    let status = std::process::Command::new("bash")
        .arg(&copy)
        .env("CHANNEL", channel)
        .env("VERSION", &version)
        .env("REPO", &repo)
        .env("INSTALL_DIR", &dir)
        .env_remove("GITHUB_PATH")
        .status();
    let _ = std::fs::remove_file(&copy);
    match status {
        Ok(s) if s.success() => {}
        Ok(s) => {
            eprintln!("rita update: the installer failed ({s}); the installed copy may be gone. Fix: rerun `rita update`, or the README's installer.");
            return 1;
        }
        Err(e) => {
            eprintln!("rita update: could not run bash: {e}. Fix: install bash, or use the README's installer.");
            return 1;
        }
    }
    if app::ask_daemon(&app::home(), &json!({"op": "shutdown"}), Duration::from_secs(5)).is_some() {
        println!("rita update: stopped the old daemon; the next hook starts the new one.");
    }
    0
}

#[cfg(test)]
mod tests {
    use super::{installed, recorded_repo, valid_repo};
    use std::fs;

    fn layout(name: &str) -> (tempdir::Dir, std::path::PathBuf) {
        let d = tempdir::Dir::new();
        let pkg = d.0.join("opt/rita").join(name);
        fs::create_dir_all(pkg.join("bin")).unwrap();
        fs::create_dir_all(pkg.join("share/rita")).unwrap();
        fs::write(pkg.join("share/rita/install.sh"), "#!/bin/sh\n").unwrap();
        fs::write(pkg.join("bin/rita"), "").unwrap();
        let exe = pkg.join("bin/rita");
        (d, exe)
    }

    #[test]
    fn a_release_install_is_found_with_its_channel() {
        let (d, exe) = layout("rita-beta-x86_64-unknown-linux-gnu");
        let (dir, channel, _) = installed(&exe).expect("an install");
        assert_eq!((dir, channel), (d.0.join("opt"), "beta"));
        let (_d, exe) = layout("rita-aarch64-apple-darwin");
        assert_eq!(installed(&exe).map(|i| i.1), Some("stable"));
    }

    #[test]
    fn a_checkout_build_is_never_replaced() {
        // target/release/rita in a checkout: not <dir>/rita/<name>/bin/rita.
        let d = tempdir::Dir::new();
        let exe = d.0.join("target/release/rita");
        fs::create_dir_all(exe.parent().unwrap()).unwrap();
        fs::write(&exe, "").unwrap();
        assert!(installed(&exe).is_none());
        // The right shape but no bundled installer: not an install either.
        let (_d, exe) = layout("rita-beta-x86_64-unknown-linux-gnu");
        fs::remove_file(exe.parent().unwrap().parent().unwrap().join("share/rita/install.sh")).unwrap();
        assert!(installed(&exe).is_none());
    }

    #[test]
    fn the_recorded_repository_is_used_and_checked() {
        let d = tempdir::Dir::new();
        assert_eq!(recorded_repo(&d.0), None, "no record: the caller falls back to the default");
        fs::create_dir_all(d.0.join("rita")).unwrap();
        fs::write(d.0.join("rita/source"), "repo=some-org/rita\n").unwrap();
        assert_eq!(recorded_repo(&d.0).as_deref(), Some("some-org/rita"));
        fs::write(d.0.join("rita/source"), "repo=x/../../evil\n").unwrap();
        assert_eq!(recorded_repo(&d.0), None, "a record that is not owner/name is ignored");
    }

    #[test]
    fn only_owner_slash_name_is_a_repository() {
        for ok in ["alexjpaz/rita", "some-org/rita.fork", "a_b/c-d"] {
            assert!(valid_repo(ok), "{ok}");
        }
        for bad in ["rita", "a/b/c", "/rita", "a/", "a/..", "a b/c", "a/c?x=1", "https://x/y"] {
            assert!(!valid_repo(bad), "{bad}");
        }
    }

    mod tempdir {
        pub struct Dir(pub std::path::PathBuf);
        impl Dir {
            pub fn new() -> Dir {
                let p = std::env::temp_dir().join(format!("rita-update-test-{}-{}", std::process::id(), rand()));
                std::fs::create_dir_all(&p).unwrap();
                Dir(p)
            }
        }
        impl Drop for Dir {
            fn drop(&mut self) {
                let _ = std::fs::remove_dir_all(&self.0);
            }
        }
        fn rand() -> u128 {
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_nanos()
        }
    }
}
