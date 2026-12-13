"""Test doubles for channel plugins. Nothing here is used by a running plugin.

No real Slack or Discord call is made by any test: the provider is a fake object in the test
process, reached either directly (`InProcessTransport`) or over 127.0.0.1 (`LoopbackServer`, used
only to exercise the real urllib transport and the stdio shim end to end).
"""
import http.server
import json
import threading
import urllib.parse

from .transport import Response, Transport, TransportError


class FakeApi:
    """Base for a fake provider API. Subclasses implement route(); tests script failures."""

    def __init__(self, token):
        self.token = token
        self.calls = []       # every request, in order
        self.queue = []       # Responses to return before normal handling (429s, 500s)

    def handle(self, method, url, headers, body):
        parts = urllib.parse.urlsplit(url)
        query = {k: v[-1] for k, v in urllib.parse.parse_qs(parts.query).items()}
        text = (body or b"").decode("utf-8", "replace")
        try:
            payload = json.loads(text) if text else {}
        except ValueError:
            payload = {}
        headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        self.calls.append({"method": method, "path": parts.path, "query": query, "json": payload, "headers": headers, "raw": url + "\n" + text})
        if self.queue:
            return self.queue.pop(0)
        return self.route(method, parts.path, query, payload, headers)

    def route(self, method, path, query, payload, headers):
        raise NotImplementedError

    def script(self, *responses):
        self.queue.extend(responses)

    def paths(self):
        return [c["path"] for c in self.calls]

    def wire(self):
        """Everything the provider was sent, bodies and URLs, as one string."""
        return "\n".join(c["raw"] for c in self.calls)


class InProcessTransport(Transport):
    """Hands each request to a FakeApi object. No socket is opened."""

    def __init__(self, fake):
        self.fake, self.down = fake, False

    def request(self, method, url, headers=None, body=None, timeout=10.0):
        if self.down:
            raise TransportError("ConnectionRefusedError")
        return self.fake.handle(method, url, headers, body)


class LoopbackServer:
    """Serves a FakeApi on 127.0.0.1 so a plugin subprocess can reach it. Test side only."""

    def __init__(self, fake):
        outer = fake

        class Handler(http.server.BaseHTTPRequestHandler):
            def _do(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                r = outer.handle(self.command, self.path, dict(self.headers.items()), body)
                self.send_response(r.status)
                for k, v in r.headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(r.body)))
                self.end_headers()
                self.wfile.write(r.body)

            do_GET = do_POST = do_PATCH = do_PUT = _do

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


class StubSecrets:
    """Stands in for the core's secret resolver. Records which names were asked for."""

    def __init__(self, values):
        self.values, self.resolved = dict(values), []

    def resolve(self, name):
        self.resolved.append(name)
        return self.values.get(name)


class MemoryStore:
    def __init__(self):
        self.data, self.fail = {}, False

    def get(self, key):
        if self.fail:
            raise OSError("store down")
        return json.loads(json.dumps(self.data.get(key)))

    def put(self, key, value):
        if self.fail:
            raise OSError("store down")
        self.data[key] = json.loads(json.dumps(value))


class FakeClock:
    def __init__(self, now=1_800_000_000.0):
        self.now, self.sleeps = now, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def json_response(status, value, headers=None):
    return Response(status, dict({"content-type": "application/json"}, **(headers or {})), json.dumps(value).encode())
