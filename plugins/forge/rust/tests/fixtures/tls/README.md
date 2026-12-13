# TLS test fixtures

Test-only certificates for `tests/tls.rs`. Nothing here is a real credential, and nothing outside the
tests trusts these CAs. Valid for 100 years so the tests never expire.

| File | What |
| --- | --- |
| `ca.pem` | The test CA the tests trust through `ca_file` (its key was deleted after signing) |
| `other-ca.pem` | A second CA nobody signs with: a `ca_file` that trusts the wrong CA |
| `server.pem`, `server.key` | Leaf for `IP:127.0.0.1` and `DNS:localhost`, signed by `ca.pem` |
| `ip-only.pem`, `ip-only.key` | Leaf for `IP:127.0.0.1` only, for the name-mismatch test |

Made with `openssl` (P-256): a self-signed CA with `CA:TRUE`, leaves with `CA:FALSE`,
`extendedKeyUsage=serverAuth` and the subject alternative names above.
