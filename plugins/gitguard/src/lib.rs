//! gitguard: protects shared git history.
//!
//! - `force-push`: no force-push (or branch delete) to a protected branch.
//! - `commit-on-protected`: no commit straight onto a protected branch, when the profile sets
//!   `no_commit_on_protected = true`.
//!
//! ```toml
//! [config.gitguard]
//! protected_branches = ["main", "master"]   # the default
//! force_push = "protected"                  # or "all": deny every force-push
//! no_commit_on_protected = true             # default false
//! ```
//!
//! The current branch is read with `git` in the command's directory (the call's `cwd`, then any
//! `cd` or `git -C` in the command). A force-push whose target cannot be told is denied; a commit
//! whose branch cannot be told is allowed.

use rita_sdk::{shell, Api, Plugin, Reply, Request};
use std::path::{Path, PathBuf};

pub struct GitGuard;

pub fn plugin() -> GitGuard {
    GitGuard
}

struct Git<'a> {
    dir: PathBuf,
    sub: &'a str,
    args: Vec<&'a str>,
}

/// Each git invocation in a command line, with the directory it runs in.
fn git_calls<'a>(commands: &'a [Vec<String>], cwd: &str) -> Vec<Git<'a>> {
    let mut dir = PathBuf::from(cwd);
    let mut out = Vec::new();
    for words in commands {
        let Some((prog, args)) = shell::program(words) else { continue };
        if prog == "cd" {
            if let Some(to) = args.first().filter(|t| *t != "-") {
                dir = dir.join(to);
            }
            continue;
        }
        if prog != "git" {
            continue;
        }
        let mut gdir = dir.clone();
        let mut i = 0;
        while i < args.len() && args[i].starts_with('-') {
            match args[i].as_str() {
                "-C" => {
                    if let Some(to) = args.get(i + 1) {
                        gdir = gdir.join(to);
                    }
                    i += 1;
                }
                "-c" | "--git-dir" | "--work-tree" | "--namespace" => i += 1,
                _ => {}
            }
            i += 1;
        }
        if let Some(sub) = args.get(i) {
            out.push(Git { dir: gdir, sub, args: args[i + 1..].iter().map(String::as_str).collect() });
        }
    }
    out
}

fn current_branch(dir: &Path) -> Option<String> {
    let out = std::process::Command::new("git")
        .arg("-C")
        .arg(dir)
        .args(["symbolic-ref", "--quiet", "--short", "HEAD"])
        .stderr(std::process::Stdio::null())
        .output()
        .ok()?;
    let name = String::from_utf8(out.stdout).ok()?.trim().to_string();
    (out.status.success() && !name.is_empty()).then_some(name)
}

/// The branches a `git push` would rewrite or delete, or `None` when it is not a forced push.
/// `Some(vec![])` means forced, target unknown.
fn forced_targets(g: &Git) -> Option<Vec<String>> {
    let flag_force = g.args.iter().any(|a| {
        *a == "--force" || a.starts_with("--force-with-lease") || *a == "--force-if-includes" || *a == "--mirror"
            || *a == "--delete" || (a.starts_with('-') && !a.starts_with("--") && (a.contains('f') || a.contains('d')))
    });
    let positional: Vec<&str> = g.args.iter().filter(|a| !a.starts_with('-')).copied().collect();
    let refspecs = positional.get(1..).unwrap_or(&[]);
    let mut targets = Vec::new();
    let mut forced = flag_force;
    for spec in refspecs {
        let plus = spec.starts_with('+');
        let spec = spec.trim_start_matches('+');
        let (src, dst) = spec.split_once(':').unwrap_or((spec, spec));
        let deletes = src.is_empty();
        if flag_force || plus || deletes {
            forced = true;
            let dst = dst.trim_start_matches("refs/heads/");
            match dst {
                "HEAD" | "" => targets.extend(current_branch(&g.dir)),
                _ => targets.push(dst.to_string()),
            }
        }
    }
    if !forced {
        return None;
    }
    if refspecs.is_empty() {
        targets.extend(current_branch(&g.dir));
    }
    Some(targets)
}

impl Plugin for GitGuard {
    fn name(&self) -> &str {
        "gitguard"
    }

    fn handle(&self, req: &Request, api: &dyn Api) -> Reply {
        let cmd = req.command();
        if !cmd.contains("git") {
            return Reply::none();
        }
        let commands = shell::simple_commands(cmd);
        let calls = git_calls(&commands, req.cwd());
        if calls.is_empty() {
            return Reply::none();
        }
        let configured = api.config("protected_branches");
        let protected: Vec<&str> = match configured.as_array() {
            Some(list) => list.iter().filter_map(|v| v.as_str()).collect(),
            None => vec!["main", "master"],
        };
        let deny_all_force = api.config("force_push").as_str() == Some("all");
        let no_commit = api.config("no_commit_on_protected").as_bool() == Some(true);
        for g in &calls {
            match g.sub {
                "push" => {
                    let Some(targets) = forced_targets(g) else { continue };
                    let hit = targets.iter().find(|t| protected.contains(&t.as_str()));
                    let fix = "bring the branch up to date with a merge (`git merge <base>`) and push normally; if history \
                               really must be rewritten, the operator does it by hand.";
                    if let Some(branch) = hit {
                        return Reply::deny(format!("Force-pushing or deleting the protected branch {branch:?} rewrites shared history."))
                            .rule("force-push")
                            .fix(fix);
                    }
                    if deny_all_force {
                        return Reply::deny("Force-pushing rewrites shared history, and this profile denies every force-push.")
                            .rule("force-push")
                            .fix(fix);
                    }
                    if targets.is_empty() {
                        return Reply::deny("This is a forced push and the branch it rewrites cannot be told.")
                            .rule("force-push")
                            .fix("name the branch explicitly (`git push --force-with-lease origin <branch>`); protected branches stay denied.");
                    }
                }
                "commit" if no_commit => {
                    if let Some(branch) = current_branch(&g.dir).filter(|b| protected.contains(&b.as_str())) {
                        return Reply::deny(format!("This profile does not allow commits straight onto the protected branch {branch:?}."))
                            .rule("commit-on-protected")
                            .fix("create a branch first (`git switch -c <name>`), commit there and open a pull request.");
                    }
                }
                _ => {}
            }
        }
        Reply::none()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use rita_sdk::{simulate_with, EventKind, MockApi};
    use serde_json::json;

    fn repo(branch: &str) -> PathBuf {
        static N: std::sync::atomic::AtomicU32 = std::sync::atomic::AtomicU32::new(0);
        let n = N.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        let dir = std::env::temp_dir().join(format!("rita-gitguard-{}-{n}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let ok = std::process::Command::new("git").arg("-C").arg(&dir).args(["init", "-q", "-b", branch]).status().unwrap();
        assert!(ok.success());
        dir
    }

    fn run(cmd: &str, cwd: &Path, api: &MockApi) -> Reply {
        let input = json!({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd});
        simulate_with(&plugin(), EventKind::PreTool, input, api)
    }

    /// Seeded red: each way of forcing a protected branch is seen denied.
    #[test]
    fn denies_force_push_to_a_protected_branch() {
        let api = MockApi::default();
        let on_main = repo("main");
        for cmd in [
            "git push --force origin main",
            "git push -f origin main",
            "git push origin +main",
            "git push --force-with-lease origin HEAD:main",
            "git push origin :main",
            "git push --delete origin master",
            "git -c user.name=x push -f origin refs/heads/main",
            "bash -c 'git push --force origin main'",
            "git push --force",
            "git push -f origin HEAD",
        ] {
            let r = run(cmd, &on_main, &api);
            assert_eq!(r.rule.as_deref(), Some("force-push"), "{cmd}");
            assert!(r.fix.as_deref().unwrap().contains("merge"), "{cmd}");
        }
        let _ = std::fs::remove_dir_all(on_main);
    }

    #[test]
    fn allows_ordinary_pushes_and_forcing_your_own_branch() {
        let api = MockApi::default();
        let on_feature = repo("feature/x");
        for cmd in [
            "git push origin main",
            "git push -u origin feature/x",
            "git push --force-with-lease origin feature/x",
            "git push --force",
            "git commit -m 'never git push --force origin main'",
            "echo 'git push --force origin main' >> notes.md",
            "git status",
        ] {
            assert!(run(cmd, &on_feature, &api).is_none(), "{cmd}");
        }
        // A profile can deny every force-push.
        let strict = MockApi::with_config(&[("force_push", json!("all"))]);
        assert!(run("git push --force origin feature/x", &on_feature, &strict).is_deny());
        // Outside a repository the target of a bare forced push cannot be told: denied.
        let nowhere = std::env::temp_dir();
        assert!(run("git push --force", &nowhere.join("rita-no-such-repo"), &api).is_deny());
        let _ = std::fs::remove_dir_all(on_feature);
    }

    #[test]
    fn commit_on_protected_follows_the_profile() {
        let on_main = repo("main");
        let on_feature = repo("topic");
        let off = MockApi::default();
        let on = MockApi::with_config(&[("no_commit_on_protected", json!(true)), ("protected_branches", json!(["main", "release"]))]);
        assert!(run("git commit -m x", &on_main, &off).is_none(), "off unless the profile says so");
        let r = run("git add -A && git commit -m x", &on_main, &on);
        assert_eq!(r.rule.as_deref(), Some("commit-on-protected"));
        assert!(r.fix.as_deref().unwrap().contains("git switch -c"));
        assert!(run("git commit -m x", &on_feature, &on).is_none());
        // `cd` and `-C` are followed.
        let parent = on_main.parent().unwrap();
        let name = on_main.file_name().unwrap().to_str().unwrap();
        assert!(run(&format!("cd {name} && git commit -m x"), parent, &on).is_deny());
        assert!(run(&format!("git -C {name} commit -m x"), parent, &on).is_deny());
        let _ = std::fs::remove_dir_all(on_main);
        let _ = std::fs::remove_dir_all(on_feature);
    }
}
