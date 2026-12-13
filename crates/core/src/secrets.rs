//! Secrets as handles. A plugin asks for a secret by name and gets `secret://name`; the value
//! stays in the core and is revealed only to a plugin whose manifest declares that name.

use std::path::PathBuf;

/// A secret value. It never appears in `Debug` output or logs.
#[derive(Clone, PartialEq)]
pub struct Secret(String);

impl Secret {
    pub fn new(value: String) -> Secret {
        Secret(value)
    }

    /// The value itself. Call this only at the point of use.
    pub fn expose(&self) -> &str {
        &self.0
    }
}

impl std::fmt::Debug for Secret {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("Secret(<redacted>)")
    }
}

pub fn handle(name: &str) -> String {
    format!("secret://{name}")
}

pub fn name_of(handle: &str) -> Option<&str> {
    handle.strip_prefix("secret://")
}

/// The 32-byte ed25519 seed in a secret: an unencrypted PKCS#8 PEM (`openssl genpkey -algorithm
/// ed25519`) or 64 hex characters. Used by `secrets.sign`, so the seed never leaves the core.
pub fn signing_seed(secret: &Secret) -> Option<[u8; 32]> {
    let text = secret.expose().trim();
    if text.len() == 64 && text.is_ascii() {
        let bytes: Option<Vec<u8>> = (0..64).step_by(2).map(|i| u8::from_str_radix(&text[i..i + 2], 16).ok()).collect();
        return bytes?.try_into().ok();
    }
    let body: String = text
        .strip_prefix("-----BEGIN PRIVATE KEY-----")?
        .strip_suffix("-----END PRIVATE KEY-----")?
        .split_whitespace()
        .collect();
    let der = base64(&body)?;
    let prefix: &[u8] =
        &[0x30, 0x2e, 0x02, 0x01, 0x00, 0x30, 0x05, 0x06, 0x03, 0x2b, 0x65, 0x70, 0x04, 0x22, 0x04, 0x20];
    der.strip_prefix(prefix)?.try_into().ok()
}

/// Strict standard base64 (with padding) to bytes.
fn base64(text: &str) -> Option<Vec<u8>> {
    const ABC: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let (mut out, mut acc, mut bits) = (Vec::new(), 0u32, 0);
    let data = text.trim_end_matches('=');
    if !text.len().is_multiple_of(4) || text.len() - data.len() > 2 {
        return None;
    }
    for c in data.bytes() {
        acc = (acc << 6) | ABC.iter().position(|&a| a == c)? as u32;
        bits += 6;
        if bits >= 8 {
            bits -= 8;
            out.push((acc >> bits) as u8);
        }
    }
    Some(out)
}

/// Where secret values come from.
pub trait SecretBackend: Send + Sync {
    fn name(&self) -> &'static str;
    fn resolve(&self, name: &str) -> Option<Secret>;
}

/// `RITA_SECRET_<NAME>`, with every character outside `[A-Za-z0-9]` turned into `_`.
pub struct EnvBackend;

impl EnvBackend {
    pub fn var(name: &str) -> String {
        let norm: String =
            name.chars().map(|c| if c.is_ascii_alphanumeric() { c.to_ascii_uppercase() } else { '_' }).collect();
        format!("RITA_SECRET_{norm}")
    }
}

impl SecretBackend for EnvBackend {
    fn name(&self) -> &'static str {
        "env"
    }

    fn resolve(&self, name: &str) -> Option<Secret> {
        std::env::var(Self::var(name)).ok().filter(|v| !v.is_empty()).map(Secret::new)
    }
}

/// One file per secret in a directory; the file name is the secret's name with `/` and `:` as `_`.
pub struct FileBackend {
    pub dir: PathBuf,
}

impl SecretBackend for FileBackend {
    fn name(&self) -> &'static str {
        "file"
    }

    fn resolve(&self, name: &str) -> Option<Secret> {
        let file: String = name.chars().map(|c| if matches!(c, '/' | ':' | '.') { '_' } else { c }).collect();
        let text = std::fs::read_to_string(self.dir.join(file)).ok()?;
        Some(Secret::new(text.trim_end_matches(['\n', '\r']).to_string()))
    }
}

/// `pass show -- <name>`, first line. Off unless the operator sets `RITA_SECRETS_PASS=1`. Tested
/// against a fake `pass` on PATH (`tests/secrets_pass.rs`), never a real gpg store.
pub struct PassBackend;

impl SecretBackend for PassBackend {
    fn name(&self) -> &'static str {
        "pass"
    }

    fn resolve(&self, name: &str) -> Option<Secret> {
        let out = std::process::Command::new("pass")
            .args(["show", "--", name])
            .stderr(std::process::Stdio::null())
            .output()
            .ok()?;
        let text = String::from_utf8(out.stdout).ok().filter(|_| out.status.success())?;
        text.lines().next().filter(|l| !l.is_empty()).map(|l| Secret::new(l.to_string()))
    }
}

/// Backends in order; the first one that has the secret wins.
pub struct Secrets {
    backends: Vec<Box<dyn SecretBackend>>,
}

impl Secrets {
    pub fn new(backends: Vec<Box<dyn SecretBackend>>) -> Secrets {
        Secrets { backends }
    }

    pub fn standard(config_dir: &std::path::Path) -> Secrets {
        let mut backends: Vec<Box<dyn SecretBackend>> =
            vec![Box::new(EnvBackend), Box::new(FileBackend { dir: config_dir.join("secrets") })];
        if std::env::var_os("RITA_SECRETS_PASS").is_some() {
            backends.push(Box::new(PassBackend));
        }
        Secrets::new(backends)
    }

    pub fn resolve(&self, name: &str) -> Option<Secret> {
        self.backends.iter().find_map(|b| b.resolve(name))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn file_backend_and_handles() {
        let dir = std::env::temp_dir().join(format!("rita-secrets-test-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("kubeconfig_lab"), "s3cret\n").unwrap();
        let s = Secrets::new(vec![Box::new(FileBackend { dir: dir.clone() })]);
        let v = s.resolve("kubeconfig:lab").unwrap();
        assert_eq!(v.expose(), "s3cret");
        assert_eq!(format!("{v:?}"), "Secret(<redacted>)");
        assert!(s.resolve("missing").is_none());
        assert_eq!(name_of(&handle("kubeconfig:lab")), Some("kubeconfig:lab"));
        assert_eq!(EnvBackend::var("kubeconfig:lab"), "RITA_SECRET_KUBECONFIG_LAB");
        // The RFC 8032 TEST 3 seed, as a PKCS#8 PEM and as hex; anything else is not a signing key.
        let seed = "c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7";
        let pem = "-----BEGIN PRIVATE KEY-----\nMC4CAQAwBQYDK2VwBCIEIMWqjfQ/n4N77bdELzHct7Fm04U1B28JS4XOOi4LRFj3\n-----END PRIVATE KEY-----\n";
        let want = signing_seed(&Secret::new(seed.into())).unwrap();
        assert_eq!(rita_store::hex(&want), seed);
        assert_eq!(signing_seed(&Secret::new(pem.into())), Some(want));
        for bad in ["s3cret", "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----", &seed[2..]] {
            assert!(signing_seed(&Secret::new(bad.into())).is_none(), "{bad}");
        }
        let _ = std::fs::remove_dir_all(dir);
    }
}
