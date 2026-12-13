//! HTTPS through the shipped transport, against a TLS stub on 127.0.0.1 with test certificates
//! (`tests/fixtures/tls`). No network. Each red case sits next to the case it must not break.

use rita_forge::http::Config;
use rita_forge::{ErrorKind, Forge, Gitea, Repo};
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, PrivateKeyDer};
use std::io::{Read, Write};
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

const PR: &str = r#"{"number":7,"title":"t","body":"","state":"open","merged":false,
    "head":{"ref":"feature","sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"base":{"ref":"main","sha":null}}"#;

fn fixture(name: &str) -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/tls").join(name)
}

#[derive(Clone, Copy)]
struct Answer {
    /// Send a Content-Length header.
    framed: bool,
    /// End the TLS session with close_notify, or drop the socket without it.
    close_notify: bool,
}

const NORMAL: Answer = Answer { framed: true, close_notify: true };

/// A TLS stub: one request per connection, answers with `PR`. Records the request heads it read,
/// which proves what reached it in decrypted form (and that nothing did, when the handshake fails).
struct Stub {
    port: u16,
    seen: Arc<Mutex<Vec<String>>>,
}

fn stub(leaf: &str, answer: Answer) -> Stub {
    let chain = vec![CertificateDer::from_pem_file(fixture(&format!("{leaf}.pem"))).unwrap()];
    let key = PrivateKeyDer::from_pem_file(fixture(&format!("{leaf}.key"))).unwrap();
    #[allow(deprecated)] // ring's provider, as in the client (see src/http.rs)
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let config = Arc::new(
        rustls::ServerConfig::builder_with_provider(provider)
            .with_safe_default_protocol_versions()
            .unwrap()
            .with_no_client_auth()
            .with_single_cert(chain, key)
            .unwrap(),
    );
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let seen = Arc::new(Mutex::new(Vec::new()));
    let log = seen.clone();
    std::thread::spawn(move || {
        for tcp in listener.incoming() {
            let Ok(tcp) = tcp else { continue };
            let conn = rustls::ServerConnection::new(config.clone()).unwrap();
            let mut tls = rustls::StreamOwned::new(conn, tcp);
            let mut raw = Vec::new();
            let mut buf = [0u8; 4096];
            // The handshake happens inside the first read; a client that rejects the certificate
            // ends here with an error and nothing is recorded.
            while !raw.windows(4).any(|w| w == b"\r\n\r\n") {
                match tls.read(&mut buf) {
                    Ok(0) | Err(_) => break,
                    Ok(n) => raw.extend_from_slice(&buf[..n]),
                }
            }
            if !raw.windows(4).any(|w| w == b"\r\n\r\n") {
                continue;
            }
            log.lock().unwrap().push(String::from_utf8_lossy(&raw).to_string());
            let length = if answer.framed { format!("Content-Length: {}\r\n", PR.len()) } else { String::new() };
            let reply = format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n{length}\r\n{PR}");
            let _ = tls.write_all(reply.as_bytes()).and_then(|_| tls.flush());
            if answer.close_notify {
                tls.conn.send_close_notify();
                let _ = tls.flush();
            }
            // Dropping the stream closes the socket; without close_notify that is an unclean end.
        }
    });
    Stub { port, seen }
}

fn repo() -> Repo {
    Repo::parse("acme/app").unwrap()
}

fn gitea(base: &str, ca_file: Option<&str>) -> Gitea {
    let mut cfg = Config::new(base, Box::new(|| Ok("tok-over-tls".to_string())));
    cfg.ca_file = ca_file.map(fixture);
    Gitea::new(cfg).unwrap()
}

#[test]
fn https_with_a_trusted_ca_works_and_the_token_travels_inside_tls() {
    let s = stub("server", NORMAL);
    let pr = gitea(&format!("https://127.0.0.1:{}", s.port), Some("ca.pem")).pr(&repo(), 7).unwrap();
    assert_eq!((pr.number, pr.head_ref.as_str()), (7, "feature"));
    let seen = s.seen.lock().unwrap().clone();
    assert_eq!(seen.len(), 1, "{seen:?}");
    assert!(seen[0].starts_with("GET /api/v1/repos/acme/app/pulls/7 HTTP/1.1\r\n"), "{}", seen[0]);
    assert!(seen[0].contains("Authorization: token tok-over-tls\r\n"), "{}", seen[0]);
    // The same host by name: the leaf covers DNS:localhost too.
    let pr = gitea(&format!("https://localhost:{}", s.port), Some("ca.pem")).pr(&repo(), 7).unwrap();
    assert_eq!(pr.number, 7);
}

#[test]
fn an_untrusted_certificate_is_refused_and_no_request_is_sent() {
    let s = stub("server", NORMAL);
    let base = format!("https://127.0.0.1:{}", s.port);
    // Seeded red: the bundled public roots alone do not trust the test CA, nor does another CA.
    for ca in [None, Some("other-ca.pem")] {
        let err = gitea(&base, ca).pr(&repo(), 7).unwrap_err();
        assert_eq!(err.kind, ErrorKind::Transport, "{ca:?}: {err:?}");
        assert!(err.message.to_ascii_lowercase().contains("certificate"), "{ca:?}: {}", err.message);
    }
    assert!(s.seen.lock().unwrap().is_empty(), "a request (and the token) reached a server that was not trusted");
    // Next to it, the trusted case still passes on the same server.
    assert_eq!(gitea(&base, Some("ca.pem")).pr(&repo(), 7).unwrap().number, 7);
}

#[test]
fn a_certificate_for_another_name_is_refused() {
    let s = stub("ip-only", NORMAL);
    // Seeded red: the leaf names only 127.0.0.1, so `localhost` must not verify.
    let err = gitea(&format!("https://localhost:{}", s.port), Some("ca.pem")).pr(&repo(), 7).unwrap_err();
    assert_eq!(err.kind, ErrorKind::Transport, "{err:?}");
    assert!(s.seen.lock().unwrap().is_empty());
    assert_eq!(gitea(&format!("https://127.0.0.1:{}", s.port), Some("ca.pem")).pr(&repo(), 7).unwrap().number, 7);
}

#[test]
fn an_unclean_tls_close_is_accepted_only_with_a_framed_answer() {
    // A length-framed answer proves it is complete, so a missing close_notify does not matter.
    let framed = stub("server", Answer { framed: true, close_notify: false });
    let pr = gitea(&format!("https://127.0.0.1:{}", framed.port), Some("ca.pem")).pr(&repo(), 7).unwrap();
    assert_eq!(pr.number, 7);
    // Seeded red: no length and no close_notify, so the answer may have been cut short.
    let unframed = stub("server", Answer { framed: false, close_notify: false });
    let err = gitea(&format!("https://127.0.0.1:{}", unframed.port), Some("ca.pem")).pr(&repo(), 7).unwrap_err();
    assert_eq!(err.kind, ErrorKind::Transport, "{err:?}");
    assert!(err.message.contains("close_notify"), "{}", err.message);
    // An unframed answer with a clean close is complete.
    let clean = stub("server", Answer { framed: false, close_notify: true });
    assert_eq!(gitea(&format!("https://127.0.0.1:{}", clean.port), Some("ca.pem")).pr(&repo(), 7).unwrap().number, 7);
}
