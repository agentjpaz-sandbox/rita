"""The console for e2e scenarios: `rita console` as a child process, and a small HTTP client.

    with Console(t) as c:                       # rita console --bind 127.0.0.1:0, operator's environment
        c.get_json("/api/v1/grants")            # parsed JSON; asserts 200
        c.request("POST", path, body, headers)  # (status, headers, text), exactly what was asked
        cookie = c.sign_in()                    # the operator: token from the operator's directory
        c.operator_post(path, body, cookie)     # a browser form post: cookie and Origin
"""
import http.client
import json
import select
import subprocess
import time

from harness import RITA


def start_refused(t, *args, env=None, seconds=5):
    """Run `rita console` expecting it to refuse to start. Returns (exit code, stdout, stderr).

    A console that starts instead is killed and reported as exit code None."""
    p = subprocess.Popen([str(RITA), "console", *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, env=dict(t.operator_env, **(env or {})), cwd=t.dir)
    try:
        out, err = p.communicate(timeout=seconds)
        return p.returncode, out, err
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate()
        return None, out, err


class Console:
    def __init__(self, t, *args, env=None, bind="127.0.0.1:0"):
        self.t = t
        self.proc = subprocess.Popen([str(RITA), "console", "--bind", bind, *args], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                     env=dict(t.operator_env, **(env or {})), cwd=t.dir)
        ready, _, _ = select.select([self.proc.stdout], [], [], 10)
        line = self.proc.stdout.readline() if ready else ""
        if "listening on http://" not in line:
            self.proc.kill()
            raise AssertionError(f"rita console did not start: {line!r} {self.proc.stderr.read()}")
        self.host = line.strip().rsplit("http://", 1)[1]
        self.port = int(self.host.rsplit(":", 1)[1])
        self.origin = f"http://{self.host}"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.kill()

    def kill(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        for stream in (self.proc.stdout, self.proc.stderr):
            stream.close()

    def request(self, method, path, body=None, headers=None, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest(method, path, skip_host=True)
            conn.putheader("Host", host or self.host)
            data = (body or "").encode()
            if method != "GET":
                conn.putheader("Content-Length", str(len(data)))
            for k, v in (headers or {}).items():
                conn.putheader(k, v)
            conn.endheaders(data if method != "GET" else None)
            r = conn.getresponse()
            return r.status, dict(r.getheaders()), r.read().decode()
        finally:
            conn.close()

    def get(self, path):
        status, _, text = self.request("GET", path)
        assert status == 200, (path, status, text[:300])
        return text

    def get_json(self, path):
        return json.loads(self.get(path))

    def token(self):
        return (self.t.operator_dir / "operator.token").read_text().strip()

    def sign_in(self):
        """What the operator does in a browser: post the token to /login, keep the session cookie."""
        status, headers, text = self.request("POST", "/login", f"token={self.token()}&next=/grants", {"Origin": self.origin})
        assert status == 303 and "Set-Cookie" in headers, (status, text[:300])
        return headers["Set-Cookie"].split(";")[0]

    def operator_post(self, path, body, cookie):
        return self.request("POST", path, body, {"Cookie": cookie, "Origin": self.origin,
                                                 "Content-Type": "application/x-www-form-urlencoded"})

    def refused_fast(self):
        """True when nothing listens on the console's port any more and a caller learns so at once."""
        started = time.perf_counter()
        try:
            http.client.HTTPConnection("127.0.0.1", self.port, timeout=1).connect()
            return False
        except OSError:
            return time.perf_counter() - started < 0.25
