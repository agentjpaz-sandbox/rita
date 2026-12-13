//! The `pass` secrets backend against a fake `pass` on PATH: no gpg, no password store. One test,
//! because it changes this process's PATH and environment.

use rita_core::secrets::{PassBackend, SecretBackend, Secrets};
use std::os::unix::fs::PermissionsExt;

/// Answers only `pass show -- <name>`, like the real one for these names, and logs every argv.
const FAKE_PASS: &str = r#"#!/bin/sh
printf '%s\n' "$*" >> "$FAKE_PASS_LOG"
if [ "$1" != show ] || [ "$2" != -- ] || [ $# -ne 3 ]; then
  echo "fake pass: expected show -- <name>, got: $*" >&2
  exit 2
fi
case "$3" in
  api-token) printf 'tok-123\nlogin: bot\nurl: https://example.invalid\n' ;;
  blank-first) printf '\nsecond line\n' ;;
  --clip) printf 'value-of-a-name-that-looks-like-a-flag\n' ;;
  *) echo "Error: $3 is not in the password store." >&2; exit 1 ;;
esac
"#;

#[test]
fn pass_backend_against_a_fake_pass_on_path() {
    let dir = std::env::temp_dir().join(format!("rita-pass-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    let bin = dir.join("bin");
    std::fs::create_dir_all(&bin).unwrap();
    let fake = bin.join("pass");
    std::fs::write(&fake, FAKE_PASS).unwrap();
    std::fs::set_permissions(&fake, std::fs::Permissions::from_mode(0o755)).unwrap();
    let log = dir.join("argv.log");
    let path = std::env::var("PATH").unwrap_or_default();
    std::env::set_var("PATH", format!("{}:{path}", bin.display()));
    std::env::set_var("FAKE_PASS_LOG", &log);
    std::env::remove_var("RITA_SECRETS_PASS");
    std::env::remove_var("RITA_SECRET_API_TOKEN");

    // The first line of the entry is the secret; the rest (login, url) is not.
    let pass = PassBackend;
    let v = pass.resolve("api-token").expect("the fake store has api-token");
    assert_eq!(v.expose(), "tok-123");
    assert_eq!(format!("{v:?}"), "Secret(<redacted>)");
    // Seeded red: a missing entry, and an entry whose first line is empty, are no secret.
    assert!(pass.resolve("no-such-entry").is_none());
    assert!(pass.resolve("blank-first").is_none());
    // A name that looks like an option is still a name: it comes after `--`.
    assert_eq!(
        pass.resolve("--clip").map(|s| s.expose().to_string()).as_deref(),
        Some("value-of-a-name-that-looks-like-a-flag")
    );
    let calls = std::fs::read_to_string(&log).unwrap();
    assert_eq!(
        calls.lines().collect::<Vec<_>>(),
        ["show -- api-token", "show -- no-such-entry", "show -- blank-first", "show -- --clip"]
    );

    // Off unless the operator turns it on; then after the environment and the secrets directory.
    let config = dir.join("config");
    assert!(Secrets::standard(&config).resolve("api-token").is_none(), "pass is off by default");
    std::env::set_var("RITA_SECRETS_PASS", "1");
    assert_eq!(Secrets::standard(&config).resolve("api-token").unwrap().expose(), "tok-123");
    std::env::set_var("RITA_SECRET_API_TOKEN", "from-env");
    assert_eq!(Secrets::standard(&config).resolve("api-token").unwrap().expose(), "from-env");
    std::env::remove_var("RITA_SECRET_API_TOKEN");

    // No `pass` installed: no secret, no panic.
    std::env::set_var("PATH", dir.join("empty").display().to_string());
    assert!(PassBackend.resolve("api-token").is_none());

    std::env::set_var("PATH", path);
    std::env::remove_var("RITA_SECRETS_PASS");
    let _ = std::fs::remove_dir_all(dir);
}
