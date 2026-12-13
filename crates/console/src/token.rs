//! The operator token: the secret every console write must carry.
//!
//! Same file and format as `rita_core::operator` (`RITA_OPERATOR_DIR/operator.token`, default
//! `~/.config/rita-operator/operator.token`, 64 hex characters, mode 0600), so the console and the
//! `rita grant` CLI share one token. The file is refused when others can read it or when it sits
//! inside a workspace an agent works in.

use std::io::{Read, Write};
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};

pub fn default_path() -> PathBuf {
    let dir = std::env::var_os("RITA_OPERATOR_DIR").filter(|v| !v.is_empty()).map(PathBuf::from).unwrap_or_else(|| {
        PathBuf::from(std::env::var_os("HOME").unwrap_or_else(|| "/".into())).join(".config/rita-operator")
    });
    dir.join("operator.token")
}

/// `n` random bytes from the kernel, as hex.
pub fn random_hex(n: usize) -> Result<String, String> {
    let mut buf = vec![0u8; n];
    std::fs::File::open("/dev/urandom")
        .and_then(|mut f| f.read_exact(&mut buf))
        .map_err(|e| format!("/dev/urandom: {e}"))?;
    Ok(buf.iter().map(|b| format!("{b:02x}")).collect())
}

/// Compare without stopping at the first difference.
pub fn ct_eq(a: &str, b: &str) -> bool {
    let (a, b) = (a.as_bytes(), b.as_bytes());
    let mut diff = a.len() ^ b.len();
    for i in 0..a.len().max(b.len()) {
        diff |= (a.get(i).copied().unwrap_or(0) ^ b.get(i).copied().unwrap_or(0)) as usize;
    }
    diff == 0
}

/// The deepest existing ancestor of `p`, with symlinks resolved, plus the part that does not exist yet.
fn resolve(p: &Path) -> PathBuf {
    let mut rest = Vec::new();
    let mut cur = p.to_path_buf();
    loop {
        if let Ok(real) = cur.canonicalize() {
            return rest.iter().rev().fold(real, |acc, part| acc.join(part));
        }
        match (cur.file_name().map(|n| n.to_os_string()), cur.parent().map(Path::to_path_buf)) {
            (Some(name), Some(parent)) => {
                rest.push(name);
                cur = if parent.as_os_str().is_empty() { PathBuf::from(".") } else { parent };
            }
            _ => return p.to_path_buf(),
        }
    }
}

/// The token must not live where an agent reads: not under a listed workspace, and not inside
/// any git checkout.
pub fn check_location(path: &Path, workspaces: &[PathBuf]) -> Result<(), String> {
    let real = resolve(path);
    let fix =
        "Fix: point RITA_OPERATOR_DIR at a directory outside every workspace, for example ~/.config/rita-operator.";
    for ws in workspaces {
        if real.starts_with(resolve(ws)) {
            return Err(format!(
                "the operator token path {} is inside the workspace {}, where an agent can read it. {fix}",
                path.display(),
                ws.display()
            ));
        }
    }
    let mut dir = real.parent();
    while let Some(d) = dir {
        if d.join(".git").exists() {
            return Err(format!(
                "the operator token path {} is inside the git checkout {}, where an agent can read it. {fix}",
                path.display(),
                d.display()
            ));
        }
        dir = d.parent();
    }
    Ok(())
}

/// Read the token, creating it (0600, directory 0700) on first use.
pub fn load_or_create(path: &Path, workspaces: &[PathBuf]) -> Result<String, String> {
    check_location(path, workspaces)?;
    if !path.exists() {
        let dir = path.parent().ok_or("the operator token path has no directory")?;
        std::fs::create_dir_all(dir).map_err(|e| format!("{}: {e}", dir.display()))?;
        let _ = std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700));
        let token = random_hex(32)?;
        match std::fs::OpenOptions::new().write(true).create_new(true).mode(0o600).open(path) {
            Ok(mut f) => f.write_all(token.as_bytes()).map_err(|e| e.to_string())?,
            // Another process made it first: read theirs.
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {}
            Err(e) => return Err(format!("{}: {e}", path.display())),
        }
    }
    let meta = std::fs::metadata(path).map_err(|e| format!("{}: {e}", path.display()))?;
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

#[cfg(test)]
mod tests {
    use super::*;

    fn tmp(name: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("rita-console-token-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    #[test]
    fn token_is_random_private_and_stable() {
        let d = tmp("create");
        let p = d.join("op/operator.token");
        let t = load_or_create(&p, &[]).unwrap();
        assert_eq!(t.len(), 64);
        assert_eq!(std::fs::metadata(&p).unwrap().permissions().mode() & 0o777, 0o600);
        assert_eq!(std::fs::metadata(p.parent().unwrap()).unwrap().permissions().mode() & 0o777, 0o700);
        assert_eq!(load_or_create(&p, &[]).unwrap(), t);
        let other = load_or_create(&d.join("op2/operator.token"), &[]).unwrap();
        assert_ne!(other, t);
        // Seeded red: a token others can read is refused.
        std::fs::set_permissions(&p, std::fs::Permissions::from_mode(0o644)).unwrap();
        assert!(load_or_create(&p, &[]).unwrap_err().contains("readable by others"));
        let _ = std::fs::remove_dir_all(&d);
    }

    /// Seeded red: a token inside a workspace or a git checkout is refused and never created.
    #[test]
    fn token_is_never_kept_in_a_workspace() {
        let d = tmp("ws");
        let ws = d.join("project");
        std::fs::create_dir_all(&ws).unwrap();
        let inside = ws.join("state/operator.token");
        assert!(load_or_create(&inside, std::slice::from_ref(&ws)).unwrap_err().contains("inside the workspace"));
        assert!(!inside.exists());
        let repo = d.join("repo");
        std::fs::create_dir_all(repo.join(".git")).unwrap();
        let in_repo = repo.join("sub/operator.token");
        assert!(load_or_create(&in_repo, &[]).unwrap_err().contains("git checkout"));
        assert!(!in_repo.exists());
        assert!(load_or_create(&d.join("outside/operator.token"), &[ws]).is_ok());
        let _ = std::fs::remove_dir_all(&d);
    }

    #[test]
    fn comparison_is_exact() {
        assert!(ct_eq("abc", "abc"));
        assert!(!ct_eq("abc", "abd"));
        assert!(!ct_eq("abc", "abcd"));
        assert!(!ct_eq("", "a"));
    }
}
