"""A fake forge for tests: stdlib http.server on 127.0.0.1, GitHub-shaped. It records every call."""
import http.server
import json
import subprocess
import threading
import urllib.parse


class FakeForge:
    def __init__(self, bare_repo, token="FAKE_FORGE_TOKEN"):
        self.bare, self.token, self.calls, self.pulls = bare_repo, token, [], []
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _handle(self, method):
                url = urllib.parse.urlsplit(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                fake.calls.append({"method": method, "path": url.path, "body": body})
                if self.headers.get("Authorization") != f"Bearer {fake.token}":
                    return self._send(401, {"message": "Bad credentials"})
                if url.path.endswith("/merge"):
                    return self._send(405, {"message": "merging is not allowed"})
                if not url.path.endswith("/pulls"):
                    return self._send(404, {"message": "Not Found"})
                if method == "GET":
                    head = urllib.parse.parse_qs(url.query).get("head", [""])[0]
                    return self._send(200, [p for p in fake.pulls if p["head"] == head])
                if body.get("draft") is not True:
                    return self._send(422, {"message": "only draft pull requests are accepted"})
                exists = subprocess.run(["git", "--git-dir", fake.bare, "rev-parse", "--verify", "--quiet",
                                         f"refs/heads/{body['head']}"], capture_output=True).returncode == 0
                if not exists:
                    return self._send(422, {"message": "head does not exist"})
                if any(p["head"] == body["head"] for p in fake.pulls):
                    return self._send(422, {"message": "A pull request already exists"})
                pull = {"number": len(fake.pulls) + 1, "head": body["head"], "base": body["base"], "draft": True,
                        "title": body["title"], "html_url": f"http://127.0.0.1/pull/{len(fake.pulls) + 1}"}
                fake.pulls.append(pull)
                return self._send(201, pull)

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

            def do_PUT(self):
                self._handle("PUT")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
