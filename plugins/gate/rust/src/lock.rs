//! One gate run per pull request. An advisory `flock` on a file named after the repository and
//! the pull request; held until the guard is dropped. A run that cannot prove it is alone must
//! not merge, so a missing or unwritable lock directory is a refusal too.

use std::fs::{File, OpenOptions};
use std::os::fd::AsRawFd;
use std::path::Path;

#[derive(Debug)]
pub struct PrLock {
    _file: File,
}

#[derive(Debug, PartialEq, Eq)]
pub enum LockError {
    /// Another run holds the lock.
    Held,
    /// The lock could not be taken at all.
    Unavailable(String),
}

impl PrLock {
    pub fn acquire(dir: &Path, repo: &str, pr: u64) -> Result<PrLock, LockError> {
        let safe: String = repo
            .chars()
            .map(|c| if c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.') { c } else { '_' })
            .collect();
        let path = dir.join(format!("pr-merge-gate.{safe}.{pr}.lock"));
        let file = OpenOptions::new()
            .create(true)
            .truncate(false)
            .write(true)
            .open(&path)
            .map_err(|e| LockError::Unavailable(format!("{}: {e}", path.display())))?;
        // SAFETY: flock on a file descriptor this function owns; no memory is involved.
        let rc = unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) };
        if rc == 0 {
            return Ok(PrLock { _file: file });
        }
        let err = std::io::Error::last_os_error();
        if err.kind() == std::io::ErrorKind::WouldBlock {
            Err(LockError::Held)
        } else {
            Err(LockError::Unavailable(format!("{}: {err}", path.display())))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn one_holder_per_pull_request() {
        let dir = std::env::temp_dir().join(format!("rita-gate-lock-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let first = PrLock::acquire(&dir, "acme/app", 7).unwrap();
        // Seeded red: a second run for the same pull request is refused while the first holds.
        assert_eq!(PrLock::acquire(&dir, "acme/app", 7).unwrap_err(), LockError::Held);
        assert!(PrLock::acquire(&dir, "acme/app", 8).is_ok(), "another pull request is not affected");
        drop(first);
        assert!(PrLock::acquire(&dir, "acme/app", 7).is_ok());
        // Seeded red: no lock directory means no lock, not "nobody else is running".
        assert!(matches!(PrLock::acquire(&dir.join("missing"), "acme/app", 7), Err(LockError::Unavailable(_))));
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
