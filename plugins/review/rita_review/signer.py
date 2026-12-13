"""Ed25519 signing behind one interface, with two implementations.

- `OpenSSLSigner`: shells out to `openssl pkeyutl` (keys made with
  `openssl genpkey -algorithm ed25519`). Used when `openssl` is on PATH.
- `PurePythonSigner`: the labelled fallback in ed25519_ref.py.

Both read the same key file (PKCS#8 PEM, what `openssl genpkey` writes) and produce the same
bytes: Ed25519 signatures are deterministic. Everything that leaves this module is raw: a 32-byte
public key and a 64-byte signature, base64-encoded (standard alphabet, with padding) at the edge.

Key id: `ed25519:` + the first 16 hex characters of sha256(raw public key).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import shutil
import subprocess
import tempfile
from typing import Protocol

from . import ed25519_ref

# DER prefixes for Ed25519 (RFC 8410). A PKCS#8 private key is the prefix plus the 32-byte seed;
# a SubjectPublicKeyInfo is the prefix plus the 32-byte public key.
PKCS8_PREFIX = bytes.fromhex("302e020100300506032b657004220420")
SPKI_PREFIX = bytes.fromhex("302a300506032b6570032100")


class SignerError(Exception):
    """Signing or key handling failed. The message says what to fix."""


class Signer(Protocol):
    backend: str

    def public_key(self) -> bytes: ...

    def sign(self, message: bytes) -> bytes: ...


def key_id(public_key: bytes) -> str:
    return "ed25519:" + hashlib.sha256(public_key).hexdigest()[:16]


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def unb64(text: object, length: int) -> bytes | None:
    """Decode strict base64 of an exact length; None for anything else."""
    if not isinstance(text, str):
        return None
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None
    return raw if len(raw) == length else None


def openssl_path() -> str | None:
    return shutil.which("openssl")


def _pem(label: str, der: bytes) -> str:
    body = base64.encodebytes(der).decode("ascii")
    return f"-----BEGIN {label}-----\n{body}-----END {label}-----\n"


def seed_to_pem(seed: bytes) -> str:
    if len(seed) != 32:
        raise SignerError("an Ed25519 seed is 32 bytes")
    return _pem("PRIVATE KEY", PKCS8_PREFIX + seed)


def public_to_pem(public_key: bytes) -> str:
    if len(public_key) != 32:
        raise SignerError("an Ed25519 public key is 32 bytes")
    return _pem("PUBLIC KEY", SPKI_PREFIX + public_key)


def pem_to_seed(pem: str) -> bytes:
    """The 32-byte seed inside an unencrypted PKCS#8 Ed25519 PEM."""
    lines = [ln.strip() for ln in pem.strip().splitlines()]
    if len(lines) < 3 or lines[0] != "-----BEGIN PRIVATE KEY-----" or lines[-1] != "-----END PRIVATE KEY-----":
        raise SignerError("signing key is not an unencrypted PKCS#8 PEM (make one with: openssl genpkey -algorithm ed25519)")
    try:
        der = base64.b64decode("".join(lines[1:-1]), validate=True)
    except (binascii.Error, ValueError) as e:
        raise SignerError(f"signing key PEM is not valid base64: {e}") from e
    if len(der) != 48 or not der.startswith(PKCS8_PREFIX):
        raise SignerError("signing key is not an Ed25519 private key")
    return der[16:]


def _run(argv: list[str], stdin: bytes | None = None) -> subprocess.CompletedProcess:
    # No shell, a fixed argv, and an environment that carries nothing but PATH.
    return subprocess.run(argv, input=stdin, capture_output=True, timeout=30, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")}, check=False)


class PurePythonSigner:
    """The fallback. See the warning at the top of ed25519_ref.py."""

    backend = "pure-python"

    def __init__(self, seed: bytes):
        self._seed = seed
        self._public = ed25519_ref.public_key(seed)

    @classmethod
    def from_pem(cls, pem: str) -> "PurePythonSigner":
        return cls(pem_to_seed(pem))

    def public_key(self) -> bytes:
        return self._public

    def sign(self, message: bytes) -> bytes:
        return ed25519_ref.sign(self._seed, message)


class OpenSSLSigner:
    """Signs with `openssl pkeyutl -sign -rawin`. The key stays in its file; only its path is passed."""

    backend = "openssl"

    def __init__(self, key_path: str, openssl: str | None = None):
        self._openssl = openssl or openssl_path()
        if not self._openssl:
            raise SignerError("openssl is not on PATH")
        if not os.path.isfile(key_path):
            raise SignerError(f"signing key file not found: {key_path}")
        self._key_path = key_path
        r = _run([self._openssl, "pkey", "-in", key_path, "-pubout", "-outform", "DER"])
        if r.returncode != 0 or len(r.stdout) != 44 or not r.stdout.startswith(SPKI_PREFIX):
            raise SignerError(f"openssl could not read an Ed25519 key from {key_path}: {r.stderr.decode(errors='replace').strip()[:200]}")
        self._public = r.stdout[12:]

    def public_key(self) -> bytes:
        return self._public

    def sign(self, message: bytes) -> bytes:
        if not message:
            # `openssl pkeyutl` (3.0) cannot allocate a zero-length one-shot buffer. A receipt body is never empty.
            raise SignerError("openssl pkeyutl cannot sign an empty message")
        with tempfile.TemporaryDirectory(prefix="rita-review-sign-") as tmp:
            msg, sig = os.path.join(tmp, "msg"), os.path.join(tmp, "sig")
            with open(msg, "wb") as fh:
                fh.write(message)
            r = _run([self._openssl, "pkeyutl", "-sign", "-inkey", self._key_path, "-rawin", "-in", msg, "-out", sig])
            if r.returncode != 0:
                raise SignerError(f"openssl pkeyutl -sign failed: {r.stderr.decode(errors='replace').strip()[:200]}")
            with open(sig, "rb") as fh:
                out = fh.read()
        if len(out) != 64:
            raise SignerError(f"openssl returned a {len(out)}-byte signature; expected 64")
        return out


def load_signer(key_path: str, backend: str = "auto") -> Signer:
    """A signer for a PKCS#8 PEM key file. `auto` uses OpenSSL when present, else the fallback."""
    if backend not in ("auto", "openssl", "pure-python"):
        raise SignerError(f"unknown signer backend {backend!r}; one of auto, openssl, pure-python")
    if backend == "openssl" or (backend == "auto" and openssl_path()):
        return OpenSSLSigner(key_path)
    try:
        with open(key_path, encoding="ascii") as fh:
            return PurePythonSigner.from_pem(fh.read())
    except OSError as e:
        raise SignerError(f"cannot read signing key {key_path}: {e}") from e


class _PemFileSigner:
    """An OpenSSL signer for a key held as text: the PEM lives in a private 0600 file for the life
    of this object and is removed with it."""

    backend = "openssl"

    def __init__(self, pem: str):
        self._dir = tempfile.TemporaryDirectory(prefix="rita-review-key-")
        path = os.path.join(self._dir.name, "key.pem")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(pem)
        try:
            self._inner = OpenSSLSigner(path)
        except SignerError:
            self._dir.cleanup()
            raise

    def public_key(self) -> bytes:
        return self._inner.public_key()

    def sign(self, message: bytes) -> bytes:
        return self._inner.sign(message)


def load_signer_from_pem(pem: str, backend: str = "auto") -> Signer:
    """A signer for a PKCS#8 PEM held as text (a revealed secret). Same backends as load_signer."""
    if backend not in ("auto", "openssl", "pure-python"):
        raise SignerError(f"unknown signer backend {backend!r}; one of auto, openssl, pure-python")
    pem_to_seed(pem)  # refuse anything that is not an Ed25519 key before it touches the disk
    if backend == "openssl" or (backend == "auto" and openssl_path()):
        return _PemFileSigner(pem)
    return PurePythonSigner.from_pem(pem)


def generate_key(key_path: str, backend: str = "auto") -> bytes:
    """Write a new private key (PKCS#8 PEM, mode 0600) and return its raw public key. Refuses to overwrite."""
    if os.path.exists(key_path):
        raise SignerError(f"{key_path} exists; refusing to overwrite a key")
    if backend == "openssl" or (backend == "auto" and openssl_path()):
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        r = _run([openssl_path() or "openssl", "genpkey", "-algorithm", "ed25519", "-out", key_path])
        if r.returncode != 0:
            os.unlink(key_path)
            raise SignerError(f"openssl genpkey failed: {r.stderr.decode(errors='replace').strip()[:200]}")
        os.chmod(key_path, 0o600)
        return OpenSSLSigner(key_path).public_key()
    seed = os.urandom(32)
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(seed_to_pem(seed))
    return ed25519_ref.public_key(seed)


def verify_openssl(public_key: bytes, message: bytes, signature: bytes) -> bool:
    openssl = openssl_path()
    if not openssl:
        raise SignerError("openssl is not on PATH")
    if len(public_key) != 32 or len(signature) != 64 or not message:
        return False
    with tempfile.TemporaryDirectory(prefix="rita-review-verify-") as tmp:
        paths = {name: os.path.join(tmp, name) for name in ("pub.pem", "msg", "sig")}
        with open(paths["pub.pem"], "w", encoding="ascii") as fh:
            fh.write(public_to_pem(public_key))
        for name, data in (("msg", message), ("sig", signature)):
            with open(paths[name], "wb") as fh:
                fh.write(data)
        r = _run([openssl, "pkeyutl", "-verify", "-pubin", "-inkey", paths["pub.pem"], "-rawin", "-in", paths["msg"], "-sigfile", paths["sig"]])
    return r.returncode == 0


def verify(public_key: bytes, message: bytes, signature: bytes, backend: str = "pure-python") -> bool:
    """Check a raw signature. The default backend is the in-process one: verification touches no
    secret, so there is nothing to protect, and it works with or without openssl."""
    if backend == "openssl":
        return verify_openssl(public_key, message, signature)
    return ed25519_ref.verify(public_key, message, signature)
