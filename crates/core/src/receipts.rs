//! Signed receipts (ed25519). A receipt binds a statement to the exact bytes it is about: the
//! subject is the sha256 of those bytes, and the signature covers kind, subject, time and body.

use crate::util::{random_bytes, sha256_hex};
use ed25519_compact::{KeyPair, PublicKey, Seed, Signature};
use rita_store::hex;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::path::Path;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Receipt {
    pub v: u32,
    /// What is attested, for example `grant_approved` or `audit_record`.
    pub kind: String,
    /// sha256 of the exact bytes the receipt is about.
    pub subject: String,
    pub issued_ms: i64,
    pub body: Value,
    /// The signer's public key, hex.
    pub key: String,
    /// ed25519 signature over [`Receipt::signed_bytes`], hex.
    pub sig: String,
}

pub fn unhex(s: &str) -> Option<Vec<u8>> {
    if !s.len().is_multiple_of(2) {
        return None;
    }
    (0..s.len()).step_by(2).map(|i| u8::from_str_radix(s.get(i..i + 2)?, 16).ok()).collect()
}

impl Receipt {
    fn signed_bytes(kind: &str, subject: &str, issued_ms: i64, body: &Value) -> Vec<u8> {
        // serde_json keeps object keys sorted, so the body serialises the same way every time.
        format!("rita-receipt/v1\n{kind}\n{subject}\n{issued_ms}\n{body}").into_bytes()
    }

    /// True when the signature is valid for the receipt's own key and, if given, the subject bytes.
    pub fn verify(&self, subject_bytes: Option<&[u8]>) -> bool {
        if subject_bytes.is_some_and(|b| sha256_hex(b) != self.subject) {
            return false;
        }
        let (Some(key), Some(sig)) = (unhex(&self.key), unhex(&self.sig)) else { return false };
        let (Ok(pk), Ok(sig)) = (PublicKey::from_slice(&key), Signature::from_slice(&sig)) else { return false };
        pk.verify(Self::signed_bytes(&self.kind, &self.subject, self.issued_ms, &self.body), &sig).is_ok()
    }
}

pub struct Signer {
    pair: KeyPair,
}

impl Signer {
    /// Load the instance's key, creating it (mode 0600) on first use.
    pub fn load_or_create(path: &Path) -> std::io::Result<Signer> {
        let seed = match std::fs::read(path) {
            Ok(bytes) if bytes.len() == 32 => bytes.try_into().unwrap(),
            Ok(_) => return Err(std::io::Error::other(format!("{}: not a 32-byte key", path.display()))),
            Err(_) => {
                use std::os::unix::fs::OpenOptionsExt;
                let seed = random_bytes()?;
                if let Some(dir) = path.parent() {
                    std::fs::create_dir_all(dir)?;
                }
                let mut f = std::fs::OpenOptions::new().write(true).create_new(true).mode(0o600).open(path)?;
                std::io::Write::write_all(&mut f, &seed)?;
                seed
            }
        };
        Ok(Signer::from_seed(seed))
    }

    pub fn from_seed(seed: [u8; 32]) -> Signer {
        Signer { pair: KeyPair::from_seed(Seed::new(seed)) }
    }

    pub fn public_key(&self) -> String {
        hex(self.pair.pk.as_ref())
    }

    /// `ed25519:` and the first 16 hex characters of sha256 of the raw public key.
    pub fn key_id(&self) -> String {
        format!("ed25519:{}", &sha256_hex(self.pair.pk.as_ref())[..16])
    }

    /// Plain ed25519 (RFC 8032) over the bytes, hex. For `secrets.sign`: the seed stays here.
    pub fn sign_raw(&self, data: &[u8]) -> String {
        hex(self.pair.sk.sign(data, None).as_ref())
    }

    pub fn sign(&self, kind: &str, subject_bytes: &[u8], body: Value, now_ms: i64) -> Receipt {
        let subject = sha256_hex(subject_bytes);
        let sig = self.pair.sk.sign(Receipt::signed_bytes(kind, &subject, now_ms, &body), None);
        Receipt {
            v: 1,
            kind: kind.into(),
            subject,
            issued_ms: now_ms,
            body,
            key: self.public_key(),
            sig: hex(sig.as_ref()),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn a_receipt_verifies_against_its_bytes() {
        let s = Signer::from_seed([7; 32]);
        let r = s.sign("review", b"diff bytes", json!({"verdict": "pass"}), 42);
        assert!(r.verify(Some(b"diff bytes")));
        assert!(r.verify(None));
        let round: Receipt = serde_json::from_str(&serde_json::to_string(&r).unwrap()).unwrap();
        assert!(round.verify(Some(b"diff bytes")));
    }

    /// Seeded red: any change to the bytes, the body or the signer breaks the receipt.
    #[test]
    fn tampering_is_detected() {
        let s = Signer::from_seed([7; 32]);
        let r = s.sign("review", b"diff bytes", json!({"verdict": "pass"}), 42);
        assert!(!r.verify(Some(b"other bytes")));
        let mut body = r.clone();
        body.body = json!({"verdict": "fail"});
        assert!(!body.verify(None));
        let mut key = r.clone();
        key.key = Signer::from_seed([8; 32]).public_key();
        assert!(!key.verify(None));
        let mut sig = r;
        sig.sig = "zz".into();
        assert!(!sig.verify(None));
    }
}
