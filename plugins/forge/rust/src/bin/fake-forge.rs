//! A fake forge for other plugins' tests, in any language: one JSON object per line on stdin,
//! one answer per line on stdout. State lives in memory, or in a file with `--state FILE` so
//! separate processes share one forge. It opens no socket.
//!
//!   {"op":"seed_pr","args":{"repo":"acme/app","pr":{"head":"feature","head_sha":"abc1234"}}}
//!   {"op":"pr","args":{"repo":"acme/app","n":1}}
//!   {"op":"log"}

use rita_forge::FakeForge;
use std::io::{BufRead, Write};

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let fake = match args.as_slice() {
        [] => FakeForge::new(),
        [flag, path] if flag == "--state" => match FakeForge::at(std::path::Path::new(path)) {
            Ok(f) => f,
            Err(e) => {
                eprintln!("fake-forge: {e}");
                std::process::exit(2);
            }
        },
        _ => {
            eprintln!("usage: fake-forge [--state FILE]");
            std::process::exit(2);
        }
    };
    let stdout = std::io::stdout();
    for line in std::io::stdin().lock().lines() {
        let Ok(line) = line else { break };
        if line.trim().is_empty() {
            continue;
        }
        let mut out = stdout.lock();
        if writeln!(out, "{}", rita_forge::shim::fake_line(&fake, &line)).and_then(|_| out.flush()).is_err() {
            break;
        }
    }
}
