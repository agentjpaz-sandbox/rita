//! `rita dev`: run the daemon on this checkout, in the foreground.
//!
//! Profiles, policy and plugins are read from the working tree and reloaded on save, so the loop
//! is: edit, save, send the next prompt. State goes to `./.rita-dev` unless `RITA_HOME` is set.

use crate::{app, daemon};
use clap::{ArgMatches, Command};

pub fn command() -> Command {
    Command::new("dev").about("Run the daemon on this checkout; profiles, policy and plugins reload on save")
}

pub fn run(_m: &ArgMatches) -> i32 {
    let cwd = std::env::current_dir().unwrap_or_default();
    if !cwd.join("proto/README.md").is_file() {
        return app::fail("run `rita dev` from the root of a rita checkout.");
    }
    std::env::set_var("RITA_ROOT", &cwd);
    if std::env::var_os("RITA_HOME").is_none() {
        std::env::set_var("RITA_HOME", cwd.join(".rita-dev"));
    }
    if std::env::var_os("RITA_PROFILE").is_none() {
        std::env::set_var("RITA_PROFILE", "default");
    }
    let home = app::home();
    eprintln!("rita dev: state in {}", home.config.display());
    eprintln!("rita dev: in another terminal, point a session at this daemon:");
    eprintln!("  export RITA_HOME={} RITA_ROOT={}", home.config.display(), cwd.display());
    eprintln!("  claude --plugin-dir {}", cwd.join("plugins/claude-code").display());
    eprintln!("rita dev: edit a profile, a policy file or a plugin and save; the next event uses it.");
    eprintln!("rita dev: a saved change that loosens the policy waits for `rita policy approve`.");
    match daemon::serve(home) {
        Ok(()) => 0,
        Err(e) => app::fail(e),
    }
}
