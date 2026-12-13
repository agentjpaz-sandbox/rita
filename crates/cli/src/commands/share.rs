//! `rita share`: one accepted finding becomes `findings/<date>-<slug>/` on a pushed branch
//! `findings/<profile>/<slug>` and a draft pull request. The work is the `share` plugin's `share`
//! action; this file only passes the arguments and the checkout, prints what the plugin says and
//! exits with its code (2 nothing to share, 3 organisation content, 4 leak or deny-list, 5 git,
//! 6 forge). Nothing here, or in the plugin, can merge.

use crate::app;
use clap::{Arg, ArgAction, ArgMatches, Command};
use serde_json::json;

pub fn command() -> Command {
    Command::new("share")
        .about("Share an accepted finding upstream as a draft pull request")
        .arg(Arg::new("from-learn").long("from-learn").value_name("ID").help("The learn proposal to share (default: the newest accepted one)"))
        .arg(Arg::new("latest").long("latest").action(ArgAction::SetTrue).conflicts_with("from-learn").help("The newest accepted proposal (the default)"))
        .arg(Arg::new("repo").long("repo").value_name("DIR").help("The fork's checkout (default: the current directory). It is never modified"))
        .arg(Arg::new("remote").long("remote").value_name("NAME").help("The upstream remote (default: [config.share] remote, else upstream)"))
        .arg(Arg::new("base").long("base").value_name("BRANCH").help("The upstream default branch (default: [config.share] base, else main)"))
        .arg(Arg::new("slug").long("slug").value_name("SLUG").help("Lowercase words joined by dashes"))
        .arg(Arg::new("no-pr").long("no-pr").action(ArgAction::SetTrue).help("Push the branch and stop"))
        .arg(Arg::new("dry-run").long("dry-run").action(ArgAction::SetTrue).help("Run the checks and print what would be shared"))
}

pub fn run(m: &ArgMatches) -> i32 {
    let text = |k: &str| m.get_one::<String>(k).cloned();
    let repo = match std::fs::canonicalize(text("repo").unwrap_or_else(|| ".".into())) {
        Ok(p) => p,
        Err(e) => return app::fail(format!("--repo: {e}")),
    };
    let args = json!({
        "from_learn": text("from-learn"), "repo": repo, "remote": text("remote"), "base": text("base"),
        "slug": text("slug"), "no_pr": m.get_flag("no-pr"), "dry_run": m.get_flag("dry-run"),
    });
    let out = match app::invoke("share", "share", args, "cli") {
        Ok(v) => v,
        Err(e) => return app::fail(e),
    };
    if out["ok"] != true {
        let why = out["error"]["message"].as_str().or(out["reason"].as_str()).unwrap_or("the share plugin did not answer");
        return app::fail(format!("{why} (enable the plugins `learn` and `share` in the active profile)"));
    }
    for line in out["result"]["output"].as_array().into_iter().flatten() {
        println!("{}", line.as_str().unwrap_or_default());
    }
    out["result"]["exit"].as_i64().unwrap_or(1) as i32
}
