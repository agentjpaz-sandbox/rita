//! `rita setup`: choose, on the operator's own terminal, how asks are answered on this machine.
//!
//! It explains each approval mode in one line, recommends one, and writes the choice as `default`
//! in the operator's approvals file (see `commands::approvals`). It needs what every operator
//! write needs: a terminal, no agent marker, and the operator token (created here if missing).

use crate::app;
use crate::commands::approvals;
use clap::{Arg, ArgMatches, Command};
use std::io::BufRead;

const CHOICES: &[(&str, &str)] = &[
    ("chat", "approve in the Claude Code conversation: its own permission prompt asks you. Recommended for a personal laptop."),
    ("token", "approve with `rita grant approve` or the console, using the operator token. Recommended for shared or production machines."),
    ("channel", "approve with a coded reply in Slack or Discord (the channel plugin must be enabled), or with the token."),
    ("auto", "allow and record, with no approval. Only for a throwaway sandbox."),
    ("deny", "no approvals at all: a rule that asks is a plain deny."),
];

pub fn command() -> Command {
    Command::new("setup")
        .about("Choose how asks are answered on this machine (operator terminal only)")
        .arg(Arg::new("mode").long("mode").value_name("MODE").help("Skip the question: chat, token, channel, auto or deny"))
}

fn ask() -> Option<String> {
    println!("How do you want to approve what rita asks about?\n");
    for (i, (name, line)) in CHOICES.iter().enumerate() {
        println!("  {}. {name:<8} {line}", i + 1);
    }
    println!("\nThe operator token always works too, unless you choose deny.");
    print!("Choose 1-{} or a name [token]: ", CHOICES.len());
    let _ = std::io::Write::flush(&mut std::io::stdout());
    let mut line = String::new();
    std::io::stdin().lock().read_line(&mut line).ok()?;
    let answer = line.trim();
    if answer.is_empty() {
        return Some("token".into());
    }
    match answer.parse::<usize>() {
        Ok(n) if (1..=CHOICES.len()).contains(&n) => Some(CHOICES[n - 1].0.into()),
        _ => CHOICES.iter().find(|(name, _)| *name == answer).map(|(name, _)| name.to_string()),
    }
}

pub fn run(m: &ArgMatches) -> i32 {
    let env = |k: &str| std::env::var(k).ok();
    // Refuse before asking anything: an agent's process never gets to the question.
    if let Err(e) = rita_core::grants::ensure_operator(std::io::IsTerminal::is_terminal(&std::io::stdin()), &env) {
        return app::fail(e);
    }
    let mode = match m.get_one::<String>("mode") {
        Some(mode) => mode.clone(),
        None => match ask() {
            Some(mode) => mode,
            None => return app::fail("that is not one of the choices. Nothing was changed; run `rita setup` again."),
        },
    };
    let values = match mode.as_str() {
        "chat" => vec!["chat".to_string(), "token".to_string()],
        "channel" => vec!["channel".to_string(), "token".to_string()],
        other => vec![other.to_string()],
    };
    if let Err(e) = approvals::operator_write(|t| approvals::set(t, "default", &values)) {
        return app::fail(e);
    }
    println!("\nSaved: default = {} in {}", values.join(", "), approvals::operator_file().display());
    if mode == "chat" {
        println!("Trade-off: anyone at the keyboard in that Claude Code session can approve. Fine for a personal machine.");
        println!("Headless agents never get chat on production-tagged targets, and policy changes still need the token.");
    }
    println!("See every context: rita approvals show");
    println!("Change it later:   rita setup, or rita approvals set default token   (also rule:<id>, tag:<tag>, agent:headless)");
    0
}
