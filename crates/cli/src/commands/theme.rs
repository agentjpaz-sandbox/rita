//! `rita theme`: name themes, a display-only vocabulary. `use` writes `[display] theme` in the
//! operator's own `local.toml` and nothing else; no theme changes a command, a file name, a config
//! key, a protocol field or a stored record. The work is the `themes` plugin's actions.

use crate::app;
use clap::{Arg, ArgAction, ArgMatches, Command};
use serde_json::{json, Value};

pub fn command() -> Command {
    let json_flag = || Arg::new("json").long("json").action(ArgAction::SetTrue).help("Machine output: canonical names, no theme applied");
    Command::new("theme")
        .about("Name themes: pick, list and explain the display vocabulary")
        .subcommand_required(true)
        .arg_required_else_help(true)
        .subcommand(Command::new("list").about("Every theme found; the active one is marked").arg(json_flag()))
        .subcommand(Command::new("use").about("Set the display theme in your own local file (`plain` turns it off)")
            .arg(Arg::new("name").required(true)).arg(json_flag()))
        .subcommand(Command::new("explain").about("A word's canonical name, origin, meaning and acronym")
            .arg(Arg::new("word").required(true)).arg(json_flag()))
        .subcommand(Command::new("check").about("Validate theme files").arg(Arg::new("files").num_args(0..)))
}

fn call(action: &str, mut args: Value) -> Result<Value, String> {
    args["local_file"] = json!(app::home().config.join("local.toml"));
    args["plain"] = json!(std::env::var("RITA_THEME").is_ok_and(|t| t == "plain"));
    let out = app::invoke("themes", action, args, "cli")?;
    if out["ok"] == true {
        return Ok(out["result"].clone());
    }
    let message = out["error"]["message"].as_str().unwrap_or("the themes plugin did not answer").to_string();
    Err(if out["error"]["code"] == "not_enabled" { format!("{message} (add \"themes\" to [plugins] enable)") } else { message })
}

fn s(v: &Value) -> &str {
    v.as_str().unwrap_or_default()
}

pub fn run(m: &ArgMatches) -> i32 {
    let (name, sub) = m.subcommand().expect("clap checks the subcommand");
    let as_json = sub.try_get_one::<bool>("json").ok().flatten().copied().unwrap_or(false);
    let args = match name {
        "use" => json!({"name": sub.get_one::<String>("name")}),
        "explain" => json!({"word": sub.get_one::<String>("word")}),
        "check" => {
            let files: Vec<String> = sub
                .get_many::<String>("files")
                .into_iter()
                .flatten()
                .filter_map(|f| std::fs::canonicalize(f).ok().map(|p| p.display().to_string()))
                .collect();
            if files.is_empty() { json!({}) } else { json!({"files": files}) }
        }
        _ => json!({}),
    };
    let result = match call(name, args) {
        Ok(r) => r,
        Err(e) => return app::fail(e),
    };
    if as_json {
        println!("{result}");
        return 0;
    }
    match name {
        "list" => {
            for t in result["themes"].as_array().into_iter().flatten() {
                println!("{} {:<12} {}", if t["active"] == true { "*" } else { " " }, s(&t["name"]), s(&t["path"]));
            }
        }
        "use" => {
            println!("theme: {}", s(&result["theme"]));
            for t in result["mapping"].as_array().into_iter().flatten() {
                println!("  {:<9} {}", s(&t["canonical"]), t["label"].as_str().unwrap_or(s(&t["word"])));
            }
        }
        "explain" => {
            for r in result["readings"].as_array().into_iter().flatten() {
                let theme = r["theme"].as_str().map(|t| format!(" [{t}]")).unwrap_or_default();
                println!("{} ({}){theme}: {}", r["label"].as_str().unwrap_or(s(&r["word"])), s(&r["canonical"]), s(&r["what"]));
                for (key, title) in [("origin", "origin"), ("meaning", "meaning"), ("acronym", "acronym"), ("acronym_recursive", "also")] {
                    if let Some(v) = r[key].as_str() {
                        println!("  {title}: {v}");
                    }
                }
            }
        }
        _ => {
            for (file, problems) in result["problems"].as_object().into_iter().flatten() {
                for p in problems.as_array().into_iter().flatten() {
                    println!("{file}: {}", s(p));
                }
            }
            if result["ok"] != true {
                return 1;
            }
        }
    }
    0
}
