"""The one place HTTP leaves a channel plugin.

Outbound only: a channel calls the provider's HTTPS API and reads replies by polling it. Nothing in
this package binds, listens or accepts. `Transport` is the interface; `UrllibTransport` is the real
one; tests use `testing.InProcessTransport`.
"""
import json
import time
import urllib.error
import urllib.parse
import urllib.request

LOOPBACK = ("127.0.0.1", "localhost", "::1")


class TransportError(Exception):
    """The request did not produce an HTTP response (refused, reset, timed out, bad URL)."""


class Response:
    def __init__(self, status, headers=None, body=b""):
        self.status = int(status)
        self.headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        self.body = body if isinstance(body, bytes) else str(body).encode()

    def json(self):
        try:
            value = json.loads(self.body.decode("utf-8", "replace") or "null")
        except ValueError:
            return {}
        return value if isinstance(value, (dict, list)) else {}


class Transport:
    """request(method, url, headers, body) -> Response, or raises TransportError."""

    def request(self, method, url, headers=None, body=None, timeout=10.0):
        raise NotImplementedError


def check_url(url, allowed_hosts):
    """Refuse any URL that is not HTTPS to an allowed provider host.

    Plain HTTP is accepted for a loopback host only, which is what the test fakes use; a token is
    never sent in clear text to anything else, whatever the profile's `api_url` says.
    """
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    if host in LOOPBACK:
        if parts.scheme not in ("http", "https"):
            raise TransportError(f"unsupported scheme {parts.scheme!r}")
        return
    if parts.scheme != "https":
        raise TransportError("only https is allowed to a provider")
    if not any(host == h or host.endswith("." + h) for h in allowed_hosts):
        raise TransportError(f"host {host!r} is not one of this channel's provider hosts")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # a redirect could carry the token to another host
        return None


class UrllibTransport(Transport):
    """HTTPS through the standard library. No redirects; hosts limited to the provider's.

    Proxy settings in the environment are not read: a channel takes nothing from the environment.
    """

    def __init__(self, allowed_hosts):
        self.allowed_hosts = tuple(allowed_hosts)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def request(self, method, url, headers=None, body=None, timeout=10.0):
        check_url(url, self.allowed_hosts)
        req = urllib.request.Request(url, data=body, headers=dict(headers or {}), method=method)
        try:
            with self._opener.open(req, timeout=timeout) as r:
                return Response(r.status, dict(r.headers.items()), r.read())
        except urllib.error.HTTPError as e:
            return Response(e.code, dict(e.headers.items()) if e.headers else {}, e.read())
        except (urllib.error.URLError, OSError, ValueError) as e:
            # The reason can hold a URL; a URL never holds the token here (it travels in a header).
            raise TransportError(type(e).__name__) from None


class RateLimited(Exception):
    """The provider asked for a wait longer than this call may spend. The core retries later."""

    def __init__(self, retry_after):
        super().__init__(f"rate limited; retry after {retry_after:.1f}s")
        self.retry_after = retry_after


class RetryPolicy:
    def __init__(self, attempts=4, base=0.5, cap=8.0, budget=20.0):
        self.attempts, self.base, self.cap, self.budget = attempts, base, cap, budget


def retry_after_seconds(response):
    """How long a 429 asks us to wait: Slack's `Retry-After` header, Discord's JSON `retry_after`
    or `X-RateLimit-Reset-After` header. None when it does not say."""
    body = response.json()
    candidates = [
        body.get("retry_after") if isinstance(body, dict) else None,
        response.headers.get("retry-after"),
        response.headers.get("x-ratelimit-reset-after"),
    ]
    for value in candidates:
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            continue
        if seconds >= 0:
            return seconds
    return None


class Client:
    """A transport with a retry policy. `sleep` is injected so tests do not wait."""

    def __init__(self, transport, policy=None, sleep=time.sleep, timeout=10.0):
        self.transport, self.policy, self.sleep, self.timeout = transport, policy or RetryPolicy(), sleep, timeout
        self.requests = 0
        self.slept = 0.0

    def _wait(self, seconds):
        if self.slept + seconds > self.policy.budget:
            raise RateLimited(seconds)
        self.slept += seconds
        self.sleep(seconds)

    def request(self, method, url, headers=None, body=None, idempotent=True):
        """One logical call. Retries a 429 after the wait the provider names, and a 5xx or a
        connection failure with exponential backoff; gives up within the attempt and time budget.

        A call that is not idempotent (posting a message) is retried only on a 429, where the
        provider says it did nothing; any other failure is returned so nothing is posted twice."""
        failure = None
        for attempt in range(self.policy.attempts):
            last = attempt == self.policy.attempts - 1
            self.requests += 1
            try:
                response = self.transport.request(method, url, headers, body, self.timeout)
            except TransportError as e:
                failure = e
                if last or not idempotent:
                    break
                self._wait(min(self.policy.cap, self.policy.base * 2**attempt))
                continue
            if response.status == 429:
                wait = retry_after_seconds(response)
                wait = min(self.policy.cap, self.policy.base * 2**attempt) if wait is None else wait
                if last:
                    raise RateLimited(wait)
                self._wait(wait)
                continue
            if response.status >= 500 and idempotent and not last:
                self._wait(min(self.policy.cap, self.policy.base * 2**attempt))
                continue
            return response
        raise failure or TransportError("no response")
