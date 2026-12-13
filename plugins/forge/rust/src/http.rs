//! A minimal blocking HTTP client and the helpers the REST adapters share.
//!
//! [`StdTransport`] speaks HTTP/1.1 over `std::net`: `https://` through rustls (ring), `http://` in
//! the clear. An `https://` URL is never downgraded: a certificate that does not verify is an
//! error. The trust store is the bundled Mozilla root set, plus the certificates in `ca_file` for a
//! forge behind a private CA.

use crate::types::*;
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, ServerName};
use serde_json::Value;
use std::io::{ErrorKind as IoKind, Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

const MAX_BODY: usize = 64 * 1024 * 1024;
const MAX_PAGES: u32 = 500;

pub struct Request {
    pub method: &'static str,
    pub url: String,
    pub headers: Vec<(String, String)>,
    pub body: Option<Vec<u8>>,
}

pub struct Response {
    pub status: u16,
    pub body: Vec<u8>,
}

pub trait Transport: Send + Sync {
    fn send(&self, req: &Request) -> Result<Response>;
}

fn transport_err(e: impl std::fmt::Display) -> ForgeError {
    ForgeError::new(ErrorKind::Transport, e.to_string())
}

/// HTTP/1.1, one connection per request: TLS for `https://`, the clear for `http://`.
pub struct StdTransport {
    pub timeout: Duration,
    tls: Arc<rustls::ClientConfig>,
}

impl StdTransport {
    /// Trusts the bundled Mozilla roots, and also every certificate in `ca_file` (PEM) when given.
    /// A `ca_file` that cannot be read or holds no certificate is an error, never ignored.
    pub fn new(timeout: Duration, ca_file: Option<&Path>) -> Result<StdTransport> {
        let mut roots = rustls::RootCertStore { roots: webpki_roots::TLS_SERVER_ROOTS.to_vec() };
        if let Some(path) = ca_file {
            let bad = |e: &dyn std::fmt::Display| {
                ForgeError::new(
                    ErrorKind::Invalid,
                    format!("ca_file {}: {e}. Fix: point it at a PEM file of CA certificates.", path.display()),
                )
            };
            let mut added = 0;
            for cert in CertificateDer::pem_file_iter(path).map_err(|e| bad(&e))? {
                roots.add(cert.map_err(|e| bad(&e))?).map_err(|e| bad(&e))?;
                added += 1;
            }
            if added == 0 {
                return Err(bad(&"no certificate in it"));
            }
        }
        // ring, not aws-lc-rs: far fewer crates and no cmake. rustls marks ring's provider deprecated
        // because it has no post-quantum key exchange; classical TLS 1.2/1.3 is unaffected.
        #[allow(deprecated)]
        let provider = Arc::new(rustls::crypto::ring::default_provider());
        let tls = rustls::ClientConfig::builder_with_provider(provider)
            .with_safe_default_protocol_versions()
            .map_err(transport_err)?
            .with_root_certificates(roots)
            .with_no_client_auth();
        Ok(StdTransport { timeout, tls: Arc::new(tls) })
    }
}

impl Transport for StdTransport {
    fn send(&self, req: &Request) -> Result<Response> {
        let (tls, rest) = match (req.url.strip_prefix("https://"), req.url.strip_prefix("http://")) {
            (Some(rest), _) => (true, rest),
            (None, Some(rest)) => (false, rest),
            _ => return invalid("the forge URL must start with https:// or http://"),
        };
        let (authority, path) = match rest.find('/') {
            Some(i) => (&rest[..i], &rest[i..]),
            None => (rest, "/"),
        };
        if authority.is_empty() || authority.contains('@') {
            return invalid("the forge URL must be http(s)://host[:port] with no credentials in it");
        }
        let (host, target) = match authority.rsplit_once(':') {
            Some((host, _)) => (host, authority.to_string()),
            None => (authority, format!("{authority}:{}", if tls { 443 } else { 80 })),
        };
        // Every address the name resolves to, in order (a host often has IPv6 and IPv4).
        let mut last = transport_err(format!("{target} resolves to no address"));
        let mut connected = None;
        for addr in target.to_socket_addrs().map_err(transport_err)? {
            match TcpStream::connect_timeout(&addr, self.timeout) {
                Ok(s) => {
                    connected = Some(s);
                    break;
                }
                Err(e) => last = transport_err(format!("{addr}: {e}")),
            }
        }
        let mut stream = connected.ok_or(last)?;
        stream.set_read_timeout(Some(self.timeout)).map_err(transport_err)?;
        stream.set_write_timeout(Some(self.timeout)).map_err(transport_err)?;

        let body = req.body.as_deref().unwrap_or_default();
        let mut head = format!("{} {} HTTP/1.1\r\nHost: {}\r\nConnection: close\r\n", req.method, path, authority);
        for (name, value) in &req.headers {
            if name.contains(['\r', '\n', ':']) || value.contains(['\r', '\n']) {
                return invalid(format!("header {name:?} has a line break in it"));
            }
            head.push_str(&format!("{name}: {value}\r\n"));
        }
        head.push_str(&format!("Content-Length: {}\r\n\r\n", body.len()));
        let mut message = head.into_bytes();
        message.extend_from_slice(body);

        if !tls {
            return exchange(&mut stream, &message, false);
        }
        let name = ServerName::try_from(host.trim_start_matches('[').trim_end_matches(']').to_string())
            .map_err(|_| ForgeError::new(ErrorKind::Invalid, format!("{host:?} is not a host name or address")))?;
        let conn = rustls::ClientConnection::new(self.tls.clone(), name).map_err(transport_err)?;
        exchange(&mut rustls::StreamOwned::new(conn, stream), &message, true)
    }
}

/// Write one request and read the whole answer. Over TLS a peer that closes without close_notify
/// is accepted only when the answer's own framing (a length or chunks) shows it is complete.
fn exchange(stream: &mut (impl Read + Write), message: &[u8], tls: bool) -> Result<Response> {
    stream.write_all(message).and_then(|_| stream.flush()).map_err(transport_err)?;
    let mut raw = Vec::new();
    let unclean = match stream.take(MAX_BODY as u64 + 1).read_to_end(&mut raw) {
        Ok(_) => false,
        Err(e) if tls && e.kind() == IoKind::UnexpectedEof && !raw.is_empty() => true,
        Err(e) => return Err(transport_err(e)),
    };
    if raw.len() > MAX_BODY {
        return Err(transport_err("the answer is larger than 64 MiB"));
    }
    let (response, framed) = parse_response(&raw)?;
    if unclean && !framed {
        return Err(transport_err(
            "the TLS connection ended without close_notify and the answer has no length, so it may be cut short",
        ));
    }
    Ok(response)
}

/// The answer, and whether its framing (a length or chunks) says where it ends.
fn parse_response(raw: &[u8]) -> Result<(Response, bool)> {
    let split =
        raw.windows(4).position(|w| w == b"\r\n\r\n").ok_or_else(|| transport_err("the answer has no header end"))?;
    let head = String::from_utf8_lossy(&raw[..split]);
    let mut lines = head.split("\r\n");
    let status: u16 = lines
        .next()
        .and_then(|l| l.split_whitespace().nth(1))
        .and_then(|c| c.parse().ok())
        .ok_or_else(|| transport_err("the answer has no status line"))?;
    let mut length = None;
    let mut chunked = false;
    for line in lines {
        if let Some((name, value)) = line.split_once(':') {
            match name.trim().to_ascii_lowercase().as_str() {
                "content-length" => length = value.trim().parse::<usize>().ok(),
                "transfer-encoding" => chunked = value.to_ascii_lowercase().contains("chunked"),
                _ => {}
            }
        }
    }
    let rest = &raw[split + 4..];
    let framed = chunked || length.is_some();
    let body = if chunked {
        unchunk(rest)?
    } else if let Some(n) = length {
        // A body shorter than promised is a broken answer, not a short one.
        rest.get(..n).ok_or_else(|| transport_err("the answer ended before its content length"))?.to_vec()
    } else {
        rest.to_vec()
    };
    Ok((Response { status, body }, framed))
}

fn unchunk(mut rest: &[u8]) -> Result<Vec<u8>> {
    let cut = || transport_err("the chunked answer ended early");
    let mut out = Vec::new();
    loop {
        let eol = rest.windows(2).position(|w| w == b"\r\n").ok_or_else(cut)?;
        let size_text = String::from_utf8_lossy(&rest[..eol]);
        let size = usize::from_str_radix(size_text.split(';').next().unwrap_or("").trim(), 16).map_err(|_| cut())?;
        rest = &rest[eol + 2..];
        if size == 0 {
            return Ok(out);
        }
        out.extend_from_slice(rest.get(..size).ok_or_else(cut)?);
        rest = rest.get(size + 2..).ok_or_else(cut)?;
    }
}

/// The transport this crate ships: HTTPS (rustls) and plain HTTP. A caller can still pass its own
/// [`Transport`] to `Gitea::with_transport` or `GitHub::with_transport`.
pub fn default_transport(timeout: Duration, ca_file: Option<&Path>) -> Result<Box<dyn Transport>> {
    Ok(Box::new(StdTransport::new(timeout, ca_file)?))
}

/// Produces the token when a request needs it. The adapters never store or print the value.
pub type Token = Box<dyn Fn() -> Result<String> + Send + Sync>;

/// Where a REST forge lives and how to authenticate. Both come from the caller's configuration.
pub struct Config {
    /// For Gitea the site root (the adapter appends `/api/v1`); for GitHub the API root.
    pub base_url: String,
    pub token: Token,
    pub timeout: Duration,
    /// Extra CA certificates (PEM) to trust besides the bundled roots, for a forge behind a private CA.
    pub ca_file: Option<PathBuf>,
}

impl Config {
    pub fn new(base_url: &str, token: Token) -> Config {
        Config { base_url: base_url.to_string(), token, timeout: Duration::from_secs(30), ca_file: None }
    }
}

/// Percent-encode one path segment (a branch name with `/` in it becomes one segment).
pub(crate) fn enc(segment: &str) -> String {
    let mut out = String::new();
    for b in segment.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

pub(crate) fn decode_err(what: &str) -> ForgeError {
    ForgeError::new(ErrorKind::Decode, format!("the forge's answer has no usable {what}"))
}

pub(crate) fn text(v: &Value, pointer: &str) -> String {
    v.pointer(pointer).and_then(Value::as_str).unwrap_or_default().to_string()
}

pub(crate) fn need_text(v: &Value, pointer: &str) -> Result<String> {
    match v.pointer(pointer).and_then(Value::as_str) {
        Some(s) if !s.is_empty() => Ok(s.to_string()),
        _ => Err(decode_err(pointer)),
    }
}

pub(crate) fn need_u64(v: &Value, pointer: &str) -> Result<u64> {
    v.pointer(pointer).and_then(Value::as_u64).ok_or_else(|| decode_err(pointer))
}

/// An optional timestamp: absent or null is `None`; present but unreadable is an error.
pub(crate) fn opt_time(v: &Value, pointers: &[&str]) -> Result<Option<i64>> {
    for p in pointers {
        if let Some(s) = v.pointer(p).and_then(Value::as_str) {
            return parse_time_ms(s).map(Some);
        }
    }
    Ok(None)
}

pub(crate) fn truncate(s: &str, max_chars: usize) -> String {
    s.chars().take(max_chars).collect()
}

/// A pull request from the JSON both forges share. `draft_from_title` adds Gitea's title prefixes.
pub(crate) fn decode_pr(v: &Value, draft_from_title: bool) -> Result<Pr> {
    let title = text(v, "/title");
    let merged = v["merged"].as_bool().unwrap_or(false) || v["merged_at"].is_string();
    Ok(Pr {
        number: need_u64(v, "/number")?,
        draft: v["draft"].as_bool().unwrap_or(false) || (draft_from_title && draft_prefix(&title).is_some()),
        title,
        body: text(v, "/body"),
        state: match v["state"].as_str() {
            Some("open") => PrState::Open,
            Some("closed") => PrState::Closed,
            _ => return Err(decode_err("state")),
        },
        merged,
        head_ref: need_text(v, "/head/ref")?,
        head_sha: need_text(v, "/head/sha")?,
        base_ref: need_text(v, "/base/ref")?,
        base_sha: v.pointer("/base/sha").and_then(Value::as_str).map(str::to_string),
        changed_files: v["changed_files"].as_u64(),
    })
}

/// The length of a work-in-progress prefix on a title (`Draft:`, `WIP:`, `[WIP]`, `[Draft]`).
pub(crate) fn draft_prefix(title: &str) -> Option<usize> {
    let lower = title.to_ascii_lowercase();
    ["draft:", "wip:", "[wip]", "[draft]"].iter().find(|p| lower.starts_with(**p)).map(|p| p.len())
}

pub(crate) fn decode_comment(v: &Value) -> Result<Comment> {
    Ok(Comment {
        id: need_u64(v, "/id")?,
        body: text(v, "/body"),
        author: text(v, "/user/login"),
        created_ms: parse_time_ms(&need_text(v, "/created_at")?)?,
    })
}

/// The shared REST plumbing: base URL, auth header, status mapping, paging.
pub(crate) struct Rest {
    base: String,
    auth_scheme: &'static str,
    token: Token,
    transport: Box<dyn Transport>,
    headers: Vec<(String, String)>,
}

impl Rest {
    pub(crate) fn new(
        base: &str,
        auth_scheme: &'static str,
        cfg: Config,
        transport: Option<Box<dyn Transport>>,
    ) -> Result<Rest> {
        let base = base.trim_end_matches('/').to_string();
        if !(base.starts_with("http://") || base.starts_with("https://")) || base.contains(['?', '#', '@', ' ']) {
            return invalid("the forge base URL must be http(s)://host[:port][/path] with no credentials or query");
        }
        let transport = match transport {
            Some(t) => t,
            None => default_transport(cfg.timeout, cfg.ca_file.as_deref())?,
        };
        Ok(Rest { base, auth_scheme, token: cfg.token, transport, headers: Vec::new() })
    }

    pub(crate) fn header(mut self, name: &str, value: &str) -> Rest {
        self.headers.push((name.to_string(), value.to_string()));
        self
    }

    pub(crate) fn base(&self) -> &str {
        &self.base
    }

    /// Send one request to `url` (absolute) and return whatever the forge answered.
    pub(crate) fn raw(
        &self,
        method: &'static str,
        url: String,
        body: Option<&Value>,
        accept: Option<&str>,
    ) -> Result<Response> {
        let token = (self.token)()?;
        if token.is_empty() || token.contains(['\r', '\n']) {
            return invalid("the forge token is empty or malformed");
        }
        let mut headers = vec![("Authorization".to_string(), format!("{} {}", self.auth_scheme, token))];
        headers.extend(
            self.headers.iter().filter(|(n, _)| accept.is_none() || !n.eq_ignore_ascii_case("accept")).cloned(),
        );
        if let Some(a) = accept {
            headers.push(("Accept".to_string(), a.to_string()));
        }
        if body.is_some() {
            headers.push(("Content-Type".to_string(), "application/json".to_string()));
        }
        self.transport.send(&Request { method, url, headers, body: body.map(|b| b.to_string().into_bytes()) })
    }

    pub(crate) fn send(&self, method: &'static str, path: &str, body: Option<&Value>) -> Result<Response> {
        self.raw(method, format!("{}{}", self.base, path), body, None)
    }

    /// Send and require one of `ok` statuses; decode the body as JSON (an empty body is `null`).
    pub(crate) fn json(&self, method: &'static str, path: &str, body: Option<&Value>, ok: &[u16]) -> Result<Value> {
        let resp = self.send(method, path, body)?;
        if !ok.contains(&resp.status) {
            return Err(status_error(method, path, &resp));
        }
        parse_json(&resp.body)
    }

    /// `GET` that maps 404 to `None`.
    pub(crate) fn get_opt(&self, path: &str) -> Result<Option<Value>> {
        let resp = self.send("GET", path, None)?;
        match resp.status {
            200 => parse_json(&resp.body).map(Some),
            404 => Ok(None),
            _ => Err(status_error("GET", path, &resp)),
        }
    }

    /// Read every page of a list. The list ends at the first empty page; any failure on the way
    /// is an error, so the caller never sees a short list.
    pub(crate) fn pages(&self, path: &str, size_param: &str, size: u32) -> Result<Vec<Value>> {
        let join = if path.contains('?') { '&' } else { '?' };
        let mut out = Vec::new();
        for page in 1..=MAX_PAGES {
            let url = format!("{path}{join}{size_param}={size}&page={page}");
            let items = match self.json("GET", &url, None, &[200]) {
                Ok(Value::Array(items)) => items,
                Ok(_) => return Err(ForgeError::new(ErrorKind::Decode, format!("GET {path}: expected a list"))),
                Err(e) if page == 1 => return Err(e),
                Err(e) => {
                    return Err(ForgeError::new(ErrorKind::Partial, format!("page {page} of {path} failed: {e}")))
                }
            };
            if items.is_empty() {
                return Ok(out);
            }
            out.extend(items);
        }
        Err(ForgeError::new(ErrorKind::Partial, format!("{path} has more than {MAX_PAGES} pages")))
    }
}

pub(crate) fn parse_json(body: &[u8]) -> Result<Value> {
    if body.iter().all(u8::is_ascii_whitespace) {
        return Ok(Value::Null);
    }
    serde_json::from_slice(body)
        .map_err(|e| ForgeError::new(ErrorKind::Decode, format!("the forge's answer is not JSON: {e}")))
}

pub(crate) fn status_error(method: &str, path: &str, resp: &Response) -> ForgeError {
    let kind = match resp.status {
        401 | 403 => ErrorKind::Denied,
        404 => ErrorKind::NotFound,
        405 | 409 | 422 => ErrorKind::Refused,
        _ => ErrorKind::Http,
    };
    let detail = truncate(String::from_utf8_lossy(&resp.body).trim(), 200);
    ForgeError::new(kind, format!("{method} {path} answered {}: {detail}", resp.status))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn responses_parse_and_truncation_is_an_error() {
        let (r, framed) = parse_response(b"HTTP/1.1 201 Created\r\nContent-Length: 2\r\n\r\n{}").unwrap();
        assert_eq!((r.status, r.body.as_slice(), framed), (201, b"{}".as_slice(), true));
        let (r, framed) =
            parse_response(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n")
                .unwrap();
        assert_eq!((r.body.as_slice(), framed), (b"abcde".as_slice(), true));
        // No length and no chunks: the body runs to the close, and the answer says it is unframed.
        assert!(!parse_response(b"HTTP/1.1 200 OK\r\n\r\n[1]").unwrap().1);
        // Seeded red: a body cut short is refused, in both framings.
        assert!(parse_response(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n[1,2").is_err());
        assert!(parse_response(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n").is_err());
    }

    #[test]
    fn other_schemes_and_a_bad_ca_file_are_refused() {
        let t = StdTransport::new(Duration::from_millis(50), None).unwrap();
        let req = Request { method: "GET", url: "ftp://127.0.0.1:1/x".into(), headers: vec![], body: None };
        assert_eq!(t.send(&req).err().unwrap().kind, ErrorKind::Invalid);
        let empty = std::env::temp_dir().join(format!("rita-forge-empty-ca-{}.pem", std::process::id()));
        std::fs::write(&empty, "not a certificate\n").unwrap();
        let err = StdTransport::new(Duration::from_millis(50), Some(&empty)).err().unwrap();
        assert_eq!(err.kind, ErrorKind::Invalid);
        assert!(err.message.contains("no certificate"), "{}", err.message);
        let _ = std::fs::remove_file(empty);
        assert!(StdTransport::new(Duration::from_millis(50), Some(Path::new("/nonexistent/ca.pem"))).is_err());
    }

    #[test]
    fn path_segments_are_encoded() {
        assert_eq!(enc("feature/a b"), "feature%2Fa%20b");
        assert_eq!(draft_prefix("Draft: x"), Some(6));
        assert_eq!(draft_prefix("Drafting notes"), None);
    }
}
