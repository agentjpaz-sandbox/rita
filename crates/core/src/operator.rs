//! The operator token: the secret every write that loosens something must present.
//!
//! Approving, denying or revoking a grant (and, later, any console write) needs the token from a
//! file only the operator's tools read: mode 0600, in its own directory outside every workspace
//! and outside the rita config and state directories. The hook path never opens it, core policy
//! denies agent tool calls that name it, and the daemon refuses a write that does not carry it.
//!
//! When the agent runs as the same OS user as the operator, file permissions alone cannot keep
//! the file from it; the core policy rule and the terminal check in `grants::ensure_operator` are
//! what stand in the way. Running agents as a separate user makes the 0600 mode a hard boundary.

use crate::util::{random_bytes, sha256_hex};
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::PathBuf;

/// `RITA_OPERATOR_DIR/operator.token`, default `~/.config/rita-operator/operator.token`.
pub fn token_path() -> PathBuf {
    let dir = std::env::var_os("RITA_OPERATOR_DIR").filter(|v| !v.is_empty()).map(PathBuf::from).unwrap_or_else(|| {
        PathBuf::from(std::env::var_os("HOME").unwrap_or_else(|| "/".into())).join(".config/rita-operator")
    });
    dir.join("operator.token")
}

fn read_checked(path: &std::path::Path) -> Result<String, String> {
    let meta = std::fs::metadata(path).map_err(|_| {
        format!("there is no operator token at {}. The operator creates it by running `rita grant list` in their own terminal.", path.display())
    })?;
    if meta.permissions().mode() & 0o077 != 0 {
        return Err(format!(
            "{} is readable by others. Fix: chmod 600 it, or delete it and let rita make a new one.",
            path.display()
        ));
    }
    let token = std::fs::read_to_string(path).map_err(|e| format!("{}: {e}", path.display()))?.trim().to_string();
    if token.len() < 32 {
        return Err(format!(
            "{} is not a valid operator token. Fix: delete it and let rita make a new one.",
            path.display()
        ));
    }
    Ok(token)
}

/// The operator's token, created on first use. Only operator commands call this.
pub fn load_or_create() -> Result<String, String> {
    let path = token_path();
    if !path.exists() {
        let dir = path.parent().expect("token path has a parent");
        std::fs::create_dir_all(dir).map_err(|e| format!("{}: {e}", dir.display()))?;
        let _ = std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700));
        let token = rita_store::hex(&random_bytes().map_err(|e| e.to_string())?);
        let mut f = std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&path)
            .map_err(|e| format!("{}: {e}", path.display()))?;
        std::io::Write::write_all(&mut f, token.as_bytes()).map_err(|e| e.to_string())?;
    }
    read_checked(&path)
}

/// Check a presented token against the operator's file. Fails closed on every doubt.
pub fn verify(presented: Option<&str>) -> Result<(), String> {
    let refused =
        "this write needs the operator token and none was presented or it does not match. Only the operator's \
                   own terminal has it: run `rita grant ...` there.";
    let expected = read_checked(&token_path())?;
    let presented = presented.filter(|p| !p.is_empty()).ok_or(refused)?;
    // Compare digests so the comparison takes the same time whatever was presented.
    if sha256_hex(presented.as_bytes()) == sha256_hex(expected.as_bytes()) {
        Ok(())
    } else {
        Err(refused.into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// One test, because the directory comes from the process environment.
    #[test]
    fn token_is_created_private_and_only_the_exact_token_verifies() {
        let dir = std::env::temp_dir().join(format!("rita-operator-test-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::env::set_var("RITA_OPERATOR_DIR", &dir);
        assert!(verify(Some("anything")).unwrap_err().contains("no operator token"));
        let token = load_or_create().unwrap();
        assert_eq!(token.len(), 64);
        assert_eq!(std::fs::metadata(token_path()).unwrap().permissions().mode() & 0o777, 0o600);
        assert_eq!(load_or_create().unwrap(), token);
        assert!(verify(Some(&token)).is_ok());
        // Seeded red: no token, a wrong token, and a token file others can read are all refused.
        assert!(verify(None).is_err());
        assert!(verify(Some("")).is_err());
        assert!(verify(Some(&"0".repeat(64))).is_err());
        std::fs::set_permissions(token_path(), std::fs::Permissions::from_mode(0o644)).unwrap();
        assert!(verify(Some(&token)).unwrap_err().contains("readable by others"));
        let _ = std::fs::remove_dir_all(&dir);
    }
}
