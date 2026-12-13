//! A small HTTP/1.1 reader and writer over `std::net`. One request per connection, hard limits on
//! everything read, and the same security headers on every response.

use std::io::{Read, Write};
use std::net::IpAddr;

pub const MAX_HEADERS: usize = 64;
pub const MAX_HEADER_BYTES: usize = 8 * 1024;
pub const MAX_BODY_BYTES: usize = 512 * 1024;

#[derive(Debug, Clone)]
pub struct Request {
    pub method: String,
    /// The path without the query string, not percent-decoded.
    pub path: String,
    pub query: Vec<(String, String)>,
    /// Header names are lower-cased.
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
    /// The TCP peer. Identity starts here; headers never override it.
    pub peer: IpAddr,
}

impl Request {
    pub fn new(method: &str, target: &str, peer: IpAddr) -> Request {
        let (path, query) = target.split_once('?').unwrap_or((target, ""));
        Request {
            method: method.into(),
            path: path.into(),
            query: parse_pairs(query),
            headers: Vec::new(),
            body: Vec::new(),
            peer,
        }
    }

    pub fn with_header(mut self, name: &str, value: &str) -> Request {
        self.headers.push((name.to_ascii_lowercase(), value.to_string()));
        self
    }

    pub fn with_body(mut self, body: &str) -> Request {
        self.body = body.as_bytes().to_vec();
        self
    }

    /// The header's value, when it was sent exactly once. A repeated header is ambiguous and reads as absent.
    pub fn header(&self, name: &str) -> Option<&str> {
        let mut found = self.headers.iter().filter(|(k, _)| k == name).map(|(_, v)| v.as_str());
        let first = found.next()?;
        found.next().is_none().then_some(first)
    }

    pub fn sent(&self, name: &str) -> bool {
        self.headers.iter().any(|(k, _)| k == name)
    }

    pub fn query(&self, name: &str) -> Option<&str> {
        self.query.iter().find(|(k, _)| k == name).map(|(_, v)| v.as_str()).filter(|v| !v.is_empty())
    }

    pub fn cookie(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .filter(|(k, _)| k == "cookie")
            .flat_map(|(_, v)| v.split(';'))
            .filter_map(|kv| kv.trim().split_once('='))
            .find(|(k, _)| *k == name)
            .map(|(_, v)| v)
    }
}

#[derive(Debug, Clone)]
pub struct Response {
    pub status: u16,
    pub content_type: &'static str,
    pub headers: Vec<(String, String)>,
    pub body: String,
}

impl Response {
    pub fn html(status: u16, body: String) -> Response {
        Response { status, content_type: "text/html; charset=utf-8", headers: Vec::new(), body }
    }

    pub fn json(status: u16, body: serde_json::Value) -> Response {
        Response { status, content_type: "application/json", headers: Vec::new(), body: body.to_string() }
    }

    pub fn text(status: u16, body: &str) -> Response {
        Response { status, content_type: "text/plain; charset=utf-8", headers: Vec::new(), body: body.to_string() }
    }

    pub fn redirect(to: &str) -> Response {
        Response::text(303, "see other\n").with_header("Location", to)
    }

    pub fn with_header(mut self, name: &str, value: &str) -> Response {
        self.headers.push((name.into(), value.into()));
        self
    }

    pub fn header(&self, name: &str) -> Option<&str> {
        self.headers.iter().find(|(k, _)| k.eq_ignore_ascii_case(name)).map(|(_, v)| v.as_str())
    }
}

/// Sent on every response. No script source is allowed, so an escaping slip cannot run code.
pub const SECURITY_HEADERS: &[(&str, &str)] = &[
    (
        "Content-Security-Policy",
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    ),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    // Not `no-referrer`: under that policy a browser sends `Origin: null` on the console's own form
    // posts, and the Origin check would refuse the operator. `same-origin` tells other sites nothing.
    ("Referrer-Policy", "same-origin"),
    ("Cache-Control", "no-store"),
];

pub fn reason(status: u16) -> &'static str {
    match status {
        200 => "OK",
        303 => "See Other",
        400 => "Bad Request",
        403 => "Forbidden",
        404 => "Not Found",
        405 => "Method Not Allowed",
        408 => "Request Timeout",
        409 => "Conflict",
        413 => "Content Too Large",
        421 => "Misdirected Request",
        431 => "Request Header Fields Too Large",
        503 => "Service Unavailable",
        _ => "Error",
    }
}

pub fn percent_decode(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        let hex = |c: u8| (c as char).to_digit(16).map(|d| d as u8);
        match b[i] {
            b'+' => out.push(b' '),
            b'%' if i + 2 < b.len() && hex(b[i + 1]).is_some() && hex(b[i + 2]).is_some() => {
                out.push(hex(b[i + 1]).unwrap() * 16 + hex(b[i + 2]).unwrap());
                i += 2;
            }
            c => out.push(c),
        }
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

pub fn percent_encode(s: &str) -> String {
    s.bytes()
        .map(|b| match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => (b as char).to_string(),
            _ => format!("%{b:02X}"),
        })
        .collect()
}

/// `a=1&b=two` as pairs, percent-decoded. Used for query strings and form bodies.
pub fn parse_pairs(s: &str) -> Vec<(String, String)> {
    s.split('&')
        .filter(|kv| !kv.is_empty())
        .map(|kv| {
            let (k, v) = kv.split_once('=').unwrap_or((kv, ""));
            (percent_decode(k), percent_decode(v))
        })
        .collect()
}

/// Read one request. `Err` is the status to answer with.
pub fn read_request(stream: &mut impl Read, peer: IpAddr) -> Result<Request, u16> {
    let mut buf = Vec::new();
    let mut chunk = [0u8; 2048];
    let head_end = loop {
        if let Some(i) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            break i;
        }
        if buf.len() > MAX_HEADER_BYTES {
            return Err(431);
        }
        match stream.read(&mut chunk) {
            Ok(0) => return Err(400),
            Ok(n) => buf.extend_from_slice(&chunk[..n]),
            Err(_) => return Err(408),
        }
    };
    if head_end > MAX_HEADER_BYTES {
        return Err(431);
    }
    let head = std::str::from_utf8(&buf[..head_end]).map_err(|_| 400u16)?;
    let mut lines = head.split("\r\n");
    let mut first = lines.next().unwrap_or("").split(' ');
    let (method, target, version) =
        (first.next().unwrap_or(""), first.next().unwrap_or(""), first.next().unwrap_or(""));
    if method.is_empty() || !target.starts_with('/') || !version.starts_with("HTTP/1.") || first.next().is_some() {
        return Err(400);
    }
    let mut req = Request::new(method, target, peer);
    for line in lines {
        let (k, v) = line.split_once(':').ok_or(400u16)?;
        if k.is_empty() || k.contains(' ') || req.headers.len() >= MAX_HEADERS {
            return Err(if k.is_empty() || k.contains(' ') { 400 } else { 431 });
        }
        req.headers.push((k.to_ascii_lowercase(), v.trim().to_string()));
    }
    if req.sent("transfer-encoding") {
        return Err(400);
    }
    let len: usize = match (req.sent("content-length"), req.header("content-length")) {
        (false, _) => 0,
        (true, Some(v)) => v.parse().map_err(|_| 400u16)?,
        (true, None) => return Err(400),
    };
    if len > MAX_BODY_BYTES {
        return Err(413);
    }
    let mut body = buf[head_end + 4..].to_vec();
    if body.len() > len {
        return Err(400);
    }
    while body.len() < len {
        match stream.read(&mut chunk) {
            Ok(0) => return Err(400),
            Ok(n) => body.extend_from_slice(&chunk[..n]),
            Err(_) => return Err(408),
        }
        if body.len() > len {
            return Err(400);
        }
    }
    req.body = body;
    Ok(req)
}

pub fn write_response(out: &mut impl Write, r: &Response) -> std::io::Result<()> {
    let mut head = format!(
        "HTTP/1.1 {} {}\r\nContent-Type: {}\r\nContent-Length: {}\r\nConnection: close\r\n",
        r.status,
        reason(r.status),
        r.content_type,
        r.body.len()
    );
    for (k, v) in
        SECURITY_HEADERS.iter().map(|(k, v)| (*k, *v)).chain(r.headers.iter().map(|(k, v)| (k.as_str(), v.as_str())))
    {
        // A header value never carries a line break, whatever was interpolated into it.
        let v: String = v.chars().filter(|c| *c != '\r' && *c != '\n').collect();
        head += &format!("{k}: {v}\r\n");
    }
    head += "\r\n";
    out.write_all(head.as_bytes())?;
    out.write_all(r.body.as_bytes())?;
    out.flush()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn read(raw: &[u8]) -> Result<Request, u16> {
        read_request(&mut &raw[..], "127.0.0.1".parse().unwrap())
    }

    #[test]
    fn reads_a_get_and_a_post() {
        let r =
            read(b"GET /activity?session=s%201&x HTTP/1.1\r\nHost: 127.0.0.1:1\r\nCookie: a=1; rita_op=abc\r\n\r\n")
                .unwrap();
        assert_eq!((r.method.as_str(), r.path.as_str()), ("GET", "/activity"));
        assert_eq!(r.query("session"), Some("s 1"));
        assert_eq!(r.header("host"), Some("127.0.0.1:1"));
        assert_eq!(r.cookie("rita_op"), Some("abc"));
        let r = read(b"POST /x HTTP/1.1\r\nHost: h\r\nContent-Length: 9\r\n\r\nscope=ses").unwrap();
        assert_eq!(r.body, b"scope=ses");
    }

    /// Seeded red: the limits hold, and ambiguous framing is refused.
    #[test]
    fn limits_and_framing() {
        let big = format!("GET / HTTP/1.1\r\nX: {}\r\n\r\n", "a".repeat(MAX_HEADER_BYTES));
        assert_eq!(read(big.as_bytes()).unwrap_err(), 431);
        let many: String = (0..=MAX_HEADERS).map(|i| format!("X-{i}: 1\r\n")).collect();
        assert_eq!(read(format!("GET / HTTP/1.1\r\n{many}\r\n").as_bytes()).unwrap_err(), 431);
        let huge = format!("POST / HTTP/1.1\r\nContent-Length: {}\r\n\r\n", MAX_BODY_BYTES + 1);
        assert_eq!(read(huge.as_bytes()).unwrap_err(), 413);
        assert_eq!(read(b"POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n").unwrap_err(), 400);
        assert_eq!(read(b"POST / HTTP/1.1\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\nab").unwrap_err(), 400);
        assert_eq!(read(b"POST / HTTP/1.1\r\nContent-Length: 1\r\n\r\nab").unwrap_err(), 400);
        assert_eq!(read(b"GET http://evil.example/ HTTP/1.1\r\n\r\n").unwrap_err(), 400);
        assert_eq!(read(b"garbage\r\n\r\n").unwrap_err(), 400);
        assert_eq!(read(b"GET / HTTP/1.1\r\nHost").unwrap_err(), 400);
    }

    #[test]
    fn a_repeated_header_reads_as_absent() {
        let r = read(b"GET / HTTP/1.1\r\nHost: a\r\nHost: b\r\n\r\n").unwrap();
        assert_eq!(r.header("host"), None);
        assert!(r.sent("host"));
    }

    #[test]
    fn every_response_carries_the_security_headers_and_no_injected_line() {
        let mut out = Vec::new();
        write_response(&mut out, &Response::redirect("/grants?msg=a\r\nSet-Cookie: x=1")).unwrap();
        let s = String::from_utf8(out).unwrap();
        assert!(s.starts_with("HTTP/1.1 303 See Other\r\n"));
        assert!(s.contains("Content-Security-Policy: default-src 'none'"));
        assert!(s.contains("Cache-Control: no-store"));
        assert!(!s.contains("\r\nSet-Cookie"));
    }

    #[test]
    fn percent_coding_round_trips() {
        let s = "a b&c=d/é\"<";
        assert_eq!(percent_decode(&percent_encode(s)), s);
        assert_eq!(percent_decode("%zz%4"), "%zz%4");
    }
}
