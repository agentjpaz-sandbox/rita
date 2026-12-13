//! One run per subject. A claim is a lease in the store: an owner and an expiry. A live lease
//! held by someone else refuses the fire; an expired one (its holder crashed) can be taken over.

use serde::{Deserialize, Serialize};

#[derive(Serialize, Deserialize, Clone, PartialEq, Eq, Debug)]
pub struct Lease {
    pub key: String,
    pub owner: String,
    /// Unix seconds. The lease is live while `now < expires_at`.
    pub expires_at: u64,
}

#[derive(Clone, PartialEq, Eq, Debug)]
pub enum ClaimError {
    /// Another owner holds a live lease.
    AlreadyRunning {
        owner: String,
        expires_at: u64,
    },
    Invalid(String),
    Store(String),
}

impl std::fmt::Display for ClaimError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            ClaimError::AlreadyRunning { owner, expires_at } => {
                write!(f, "already claimed by {owner} until {expires_at}")
            }
            ClaimError::Invalid(m) => write!(f, "invalid claim: {m}"),
            ClaimError::Store(m) => write!(f, "claim store: {m}"),
        }
    }
}

/// The whole claim rule, shared by every store. The store's only job is to run this and write
/// the result back atomically.
pub fn decide(existing: Option<&Lease>, key: &str, owner: &str, now: u64, ttl: u64) -> Result<Lease, ClaimError> {
    if key.is_empty() || key != key.trim() {
        return Err(ClaimError::Invalid("the key must be non-empty with no surrounding whitespace".into()));
    }
    if owner.is_empty() {
        return Err(ClaimError::Invalid("the owner must be non-empty".into()));
    }
    if ttl == 0 {
        return Err(ClaimError::Invalid("the ttl must be positive".into()));
    }
    if let Some(lease) = existing {
        if lease.owner != owner && lease.expires_at > now {
            return Err(ClaimError::AlreadyRunning { owner: lease.owner.clone(), expires_at: lease.expires_at });
        }
    }
    Ok(Lease { key: key.to_string(), owner: owner.to_string(), expires_at: now.saturating_add(ttl) })
}
