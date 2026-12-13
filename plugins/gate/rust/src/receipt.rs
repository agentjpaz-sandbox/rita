//! Verification of `receipt/v1` review verdicts.
//!
//! The format is the review plugin's (`plugins/review/README.md`, section `receipt/v1`; a copy of
//! its JSON Schema is in `plugins/gate/schema/receipt.v1.schema.json`). A receipt is
//! `{"body": {...}, "digest": "...", "signature": {...}}`. The Ed25519 signature covers the
//! canonical JSON of `body` and nothing else; keys and signatures are raw bytes in base64.
//!
//! The public key a receipt carries is never used. A receipt is checked against the key the
//! gate's own trust store holds under `body.key_id`.

use ed25519_compact::{KeyPair, PublicKey, Seed, Signature};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::fmt;

pub const SCHEMA: &str = "receipt/v1";
pub const KIND: &str = "review.verdict";

pub fn sha256_hex(bytes: &[u8]) -> String {
    Sha256::digest(bytes).iter().map(|b| format!("{b:02x}")).collect()
}

fn is_hex(s: &str, min: usize, max: usize) -> bool {
    (min..=max).contains(&s.len()) && s.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

const B64: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

/// Base64, standard alphabet, padded.
pub fn base64_encode(bytes: &[u8]) -> String {
    let mut out = String::new();
    for chunk in bytes.chunks(3) {
        let n =
            (chunk[0] as u32) << 16 | (*chunk.get(1).unwrap_or(&0) as u32) << 8 | *chunk.get(2).unwrap_or(&0) as u32;
        for i in 0..4 {
            if i <= chunk.len() {
                out.push(B64[(n >> (18 - 6 * i) & 63) as usize] as char);
            } else {
                out.push('=');
            }
        }
    }
    out
}

/// Strict base64: standard alphabet, required padding, no whitespace, no stray bits.
#[allow(clippy::manual_is_multiple_of)]
pub fn base64_decode(text: &str) -> Option<Vec<u8>> {
    let bytes = text.as_bytes();
    if bytes.len() % 4 != 0 {
        return None;
    }
    let mut out = Vec::new();
    let chunks = bytes.len() / 4;
    for (index, chunk) in bytes.chunks(4).enumerate() {
        let pad = chunk.iter().rev().take_while(|b| **b == b'=').count();
        if pad > 2 || (pad > 0 && index + 1 != chunks) {
            return None;
        }
        let mut n = 0u32;
        for b in &chunk[..4 - pad] {
            n = n << 6 | B64.iter().position(|c| c == b)? as u32;
        }
        n <<= 6 * pad as u32;
        if pad > 0 && n & ((1 << (8 * pad)) - 1) != 0 {
            return None;
        }
        out.extend_from_slice(&n.to_be_bytes()[1..4 - pad]);
    }
    Some(out)
}

/// The id of a public key: `ed25519:` and the first 16 hex digits of the sha256 of its raw bytes.
pub fn key_id_of(public_key: &[u8]) -> String {
    format!("ed25519:{}", &sha256_hex(public_key)[..16])
}

/// Why a receipt was not accepted. Each is a different fact about the receipt.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[serde(tag = "code", content = "detail", rename_all = "snake_case")]
pub enum Reject {
    /// Not a `receipt/v1` review verdict: a missing, extra or mistyped field, an unknown verdict,
    /// a count that contradicts the verdict, a number that is not an integer.
    Malformed(String),
    /// Another schema or another kind of receipt.
    WrongKind(String),
    /// `digest` is not the sha256 of the canonical body: the body was changed.
    BadDigest,
    /// The key id is not in the gate's trust store, or does not belong to the key stored under it.
    UntrustedKey(String),
    /// The signature does not match the body under the trusted key.
    BadSignature,
    /// The review ran on the deterministic test model. Refused unless a test-only setting allows it.
    FakeEngine,
    /// An authentic receipt about another repository or pull request.
    WrongSubject(String),
    /// An authentic receipt about another head commit.
    WrongHead { receipt: String, expected: String },
    /// An authentic receipt about the same head but a different diff.
    WrongDiff { receipt: String, expected: String },
}

impl fmt::Display for Reject {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Reject::Malformed(why) => write!(f, "not a receipt/v1 review verdict: {why}"),
            Reject::WrongKind(kind) => write!(f, "the receipt is {kind:?}, not a {SCHEMA} {KIND}"),
            Reject::BadDigest => write!(f, "the digest does not match the body: the body was changed"),
            Reject::UntrustedKey(why) => write!(f, "the signer is not trusted: {why}"),
            Reject::BadSignature => write!(f, "the signature does not match the body"),
            Reject::FakeEngine => write!(f, "the review ran on the fake test model; it is not a review"),
            Reject::WrongSubject(why) => write!(f, "the receipt is about something else: {why}"),
            Reject::WrongHead { receipt, expected } => {
                write!(f, "the recorded review is for another head ({receipt}), not {expected}")
            }
            Reject::WrongDiff { receipt, expected } => {
                write!(f, "the recorded review is for another diff ({receipt}), not {expected}")
            }
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Verdict {
    Clean,
    Blocking,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Outcome {
    Confirmed,
    Unverified,
    Advisory,
    Refuted,
    Duplicate,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Subject {
    /// The commit that was reviewed.
    pub head_sha: String,
    pub base_sha: String,
    pub repo: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pr: Option<u64>,
}

/// One finding the review judged. `hash` is `sha256("<file>[:<line>]\n<claim>")`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Item {
    pub id: String,
    pub hash: String,
    pub severity: String,
    pub file: String,
    pub line: u64,
    pub outcome: Outcome,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Findings {
    /// `blocking`, `advisory`, `rejected`, `unverified`, `duplicates`, `invalid`.
    pub counts: BTreeMap<String, u64>,
    pub items: Vec<Item>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReviewerInfo {
    /// `child`, or `fake` for the deterministic test model.
    pub engine: String,
    pub isolated: bool,
    pub models: BTreeMap<String, String>,
}

/// The signed part of a receipt.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Body {
    pub schema: String,
    pub kind: String,
    pub subject: Subject,
    /// sha256 of the exact diff bytes that were reviewed.
    pub diff_sha256: String,
    pub lenses: Vec<String>,
    pub tier: String,
    pub verdict: Verdict,
    pub findings: Findings,
    pub reviewer: ReviewerInfo,
    pub inputs: BTreeMap<String, String>,
    /// Digest of the previous verdict receipt for this subject.
    pub parent: Option<String>,
    pub key_id: String,
    /// `YYYY-MM-DDTHH:MM:SSZ`.
    pub issued_at: String,
}

impl Body {
    pub fn blocking(&self) -> u64 {
        self.findings.counts.get("blocking").copied().unwrap_or(0)
    }

    pub fn advisory(&self) -> u64 {
        self.findings.counts.get("advisory").copied().unwrap_or(0)
    }

    /// The hashes this verdict holds against the change: findings confirmed or left unverified.
    pub fn held(&self) -> Vec<&Item> {
        self.findings.items.iter().filter(|i| matches!(i.outcome, Outcome::Confirmed | Outcome::Unverified)).collect()
    }

    fn check(&self) -> Result<i64, Reject> {
        let bad = |why: &str| Err(Reject::Malformed(why.to_string()));
        if self.schema != SCHEMA || self.kind != KIND {
            return Err(Reject::WrongKind(format!("{} {}", self.schema, self.kind)));
        }
        if !is_hex(&self.subject.head_sha, 7, 64) {
            return bad("subject.head_sha must be a lowercase hex commit id");
        }
        if !is_hex(&self.diff_sha256, 64, 64) {
            return bad("diff_sha256 must be a lowercase hex sha256");
        }
        if self.lenses.is_empty() || self.lenses.iter().any(String::is_empty) {
            return bad("lenses must be a non-empty list");
        }
        if !self.findings.counts.contains_key("blocking") {
            return bad("findings.counts has no blocking count");
        }
        if self.findings.items.iter().any(|i| !is_hex(&i.hash, 64, 64)) {
            return bad("a finding's hash is not a sha256");
        }
        if (self.verdict == Verdict::Blocking) != (self.blocking() > 0) {
            return bad("the verdict and the blocking count disagree");
        }
        // The schema's exact shape: seconds, and Z. Anything looser would sort differently.
        let t = self.issued_at.as_bytes();
        if t.len() != 20 || t[19] != b'Z' {
            return bad("issued_at must be YYYY-MM-DDTHH:MM:SSZ");
        }
        rita_forge::parse_time_ms(&self.issued_at).map_err(|_| Reject::Malformed("issued_at is not a time".to_string()))
    }
}

/// JSON with sorted keys, no spaces and integers only: the exact bytes that are hashed and signed.
/// A float is refused, since its text form differs between writers.
pub fn canonical(v: &Value) -> Result<String, Reject> {
    fn write(v: &Value, out: &mut String) -> Result<(), Reject> {
        match v {
            Value::Null => out.push_str("null"),
            Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
            Value::Number(n) if n.is_i64() || n.is_u64() => out.push_str(&n.to_string()),
            Value::Number(n) => return Err(Reject::Malformed(format!("{n} is not an integer"))),
            Value::String(s) => out.push_str(&Value::String(s.clone()).to_string()),
            Value::Array(a) => {
                out.push('[');
                for (i, item) in a.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    write(item, out)?;
                }
                out.push(']');
            }
            Value::Object(o) => {
                let mut keys: Vec<&String> = o.keys().collect();
                keys.sort();
                out.push('{');
                for (i, k) in keys.into_iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    out.push_str(&Value::String(k.clone()).to_string());
                    out.push(':');
                    write(&o[k], out)?;
                }
                out.push('}');
            }
        }
        Ok(())
    }
    let mut out = String::new();
    write(v, &mut out)?;
    Ok(out)
}

/// The gate's trust store: key id to public key (base64 of the 32 raw bytes). It comes from the
/// profile, never from a receipt and never from the workspace under review.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Keyring {
    pub keys: BTreeMap<String, String>,
    /// Test-only: accept receipts whose review ran on the fake model. Off unless a test turns it on.
    pub allow_fake_engine: bool,
}

impl Keyring {
    /// Trust `public_key_b64` under its own key id.
    pub fn with(mut self, public_key_b64: &str) -> Keyring {
        let id = base64_decode(public_key_b64).map(|k| key_id_of(&k)).unwrap_or_default();
        self.keys.insert(id, public_key_b64.to_string());
        self
    }

    pub fn allowing_fake_engine(mut self) -> Keyring {
        self.allow_fake_engine = true;
        self
    }
}

/// A receipt whose signature was checked against a trusted key.
#[derive(Debug, Clone, PartialEq)]
pub struct Verified {
    pub body: Body,
    pub issued_ms: i64,
    /// sha256 of the canonical body. This is how a receipt is named in evidence and by `parent`.
    pub digest: String,
}

impl Verified {
    pub fn head(&self) -> &str {
        &self.body.subject.head_sha
    }
}

/// What the gate has in front of it.
#[derive(Debug, Clone, Copy)]
pub struct Expect<'a> {
    pub repo: &'a str,
    pub pr: u64,
    pub head_sha: &'a str,
    /// sha256 of the diff the forge serves now.
    pub diff_sha256: &'a str,
}

/// Steps 1 to 6 and 8 of the format's "How to verify", plus the shape checks of step 7. Says
/// nothing yet about which commit the receipt is for.
pub fn authenticate(receipt: &Value, keys: &Keyring) -> Result<Verified, Reject> {
    let malformed = |why: &str| Reject::Malformed(why.to_string());
    // 1. Shape: exactly body, digest, signature.
    let top = receipt.as_object().ok_or_else(|| malformed("not an object"))?;
    if top.len() != 3 || !["body", "digest", "signature"].iter().all(|k| top.contains_key(*k)) {
        return Err(malformed("top-level fields must be exactly body, digest and signature"));
    }
    let sig = top["signature"].as_object().ok_or_else(|| malformed("signature is not an object"))?;
    if sig.keys().any(|k| !["alg", "key_id", "public_key", "value"].contains(&k.as_str())) {
        return Err(malformed("signature has an unknown field"));
    }
    // 2. The digest is the sha256 of the canonical body.
    let message = canonical(&top["body"])?;
    let digest = sha256_hex(message.as_bytes());
    if top["digest"].as_str() != Some(&digest) {
        return Err(Reject::BadDigest);
    }
    // 3. Algorithm and key id.
    let body_key_id = top["body"]["key_id"].as_str().ok_or_else(|| malformed("body.key_id is missing"))?;
    if sig.get("alg").and_then(Value::as_str) != Some("ed25519") {
        return Err(malformed("signature.alg is not ed25519"));
    }
    if sig.get("key_id").and_then(Value::as_str) != Some(body_key_id) {
        return Err(malformed("signature.key_id and body.key_id differ"));
    }
    // 4. The key comes from the trust store. signature.public_key is not read.
    let trusted = keys
        .keys
        .get(body_key_id)
        .ok_or_else(|| Reject::UntrustedKey(format!("no key {body_key_id:?} in the trust store")))?;
    let key = base64_decode(trusted)
        .filter(|k| k.len() == 32)
        .ok_or_else(|| Reject::UntrustedKey(format!("the stored key {body_key_id:?} is not 32 bytes of base64")))?;
    // 5. The key id belongs to the key.
    if key_id_of(&key) != body_key_id {
        return Err(Reject::UntrustedKey(format!("the stored key is not the one {body_key_id:?} names")));
    }
    // 6. The signature, over the canonical body only.
    let value = sig.get("value").and_then(Value::as_str).and_then(base64_decode).ok_or(Reject::BadSignature)?;
    let (Ok(key), Ok(signature)) = (PublicKey::from_slice(&key), Signature::from_slice(&value)) else {
        return Err(Reject::BadSignature);
    };
    key.verify(message.as_bytes(), &signature).map_err(|_| Reject::BadSignature)?;
    // 7 (shape). Schema, kind, and a verdict that agrees with its counts.
    let body: Body = serde_json::from_value(top["body"].clone()).map_err(|e| Reject::Malformed(e.to_string()))?;
    let issued_ms = body.check()?;
    // 8. A fake-model review is not a review.
    if body.reviewer.engine == "fake" && !keys.allow_fake_engine {
        return Err(Reject::FakeEngine);
    }
    Ok(Verified { body, issued_ms, digest })
}

impl Verified {
    /// Step 7: is this receipt about the pull request, head commit and diff in front of the gate?
    pub fn applies(&self, expect: &Expect) -> Result<(), Reject> {
        let s = &self.body.subject;
        if s.repo != expect.repo || s.pr != Some(expect.pr) {
            let pr = s.pr.map_or("no pull request".to_string(), |n| format!("#{n}"));
            return Err(Reject::WrongSubject(format!("{} {pr}", s.repo)));
        }
        if s.head_sha != expect.head_sha {
            return Err(Reject::WrongHead { receipt: s.head_sha.clone(), expected: expect.head_sha.to_string() });
        }
        if self.body.diff_sha256 != expect.diff_sha256 {
            return Err(Reject::WrongDiff {
                receipt: self.body.diff_sha256.clone(),
                expected: expect.diff_sha256.to_string(),
            });
        }
        Ok(())
    }
}

/// Authenticate, then require the receipt to be about exactly `expect`.
pub fn verify(receipt: &Value, keys: &Keyring, expect: &Expect) -> Result<Verified, Reject> {
    let v = authenticate(receipt, keys)?;
    v.applies(expect)?;
    Ok(v)
}

/// `YYYY-MM-DDTHH:MM:SSZ` for milliseconds since the Unix epoch.
pub fn rfc3339(ms: i64) -> String {
    let secs = ms.div_euclid(1000);
    let (days, rem) = (secs.div_euclid(86_400), secs.rem_euclid(86_400));
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let (d, m) = (doy - (153 * mp + 2) / 5 + 1, if mp < 10 { mp + 3 } else { mp - 9 });
    let y = yoe + era * 400 + i64::from(m <= 2);
    format!("{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}Z", rem / 3600, rem % 3600 / 60, rem % 60)
}

/// Seals a body in the review plugin's format. The review plugin is the signer in a running
/// system; this exists so the gate's tests can make receipts without it. Never give a plugin a seed.
pub struct Signer {
    pair: KeyPair,
}

impl Signer {
    pub fn from_seed(seed: [u8; 32]) -> Signer {
        Signer { pair: KeyPair::from_seed(Seed::new(seed)) }
    }

    /// The public key as the trust store holds it.
    pub fn public_key(&self) -> String {
        base64_encode(self.pair.pk.as_ref())
    }

    pub fn key_id(&self) -> String {
        key_id_of(self.pair.pk.as_ref())
    }

    /// Sign `body` under this signer's key id.
    pub fn seal(&self, body: &Body) -> Result<Value, Reject> {
        let body = Body { key_id: self.key_id(), ..body.clone() };
        let body = serde_json::to_value(&body).map_err(|e| Reject::Malformed(e.to_string()))?;
        let message = canonical(&body)?;
        let signature = self.pair.sk.sign(message.as_bytes(), None);
        Ok(serde_json::json!({
            "body": body,
            "digest": sha256_hex(message.as_bytes()),
            "signature": {"alg": "ed25519", "key_id": self.key_id(), "public_key": self.public_key(), "value": base64_encode(signature.as_ref())},
        }))
    }
}
