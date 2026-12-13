"""The forge, behind one function.

`open_draft_pull` is the only place this plugin talks to a forge. Pass any object with
`find_pull(head)` and `create_pull(head, base, title, body, draft)` returning
`{"number", "html_url", "draft"}`. There is no merge call here and none is ever made.

`PluginForge` is the real one: the `forge` plugin (plugins/forge: Gitea, GitHub, HTTPS through
rustls, the fake), reached through the daemon (`forge.list_prs`, `forge.open_pr`: the request
`rita plugin invoke` sends), so each call is decided and audited like any other invoke and the
forge token never reaches this plugin.

`LoopbackForge` is a tiny GitHub-shaped client for tests and local use. It refuses any address
that is not loopback.
"""
import json
import os
import socket
import subprocess
import urllib.error
import urllib.parse
import urllib.request


class ForgeError(Exception):
    pass


def open_draft_pull(forge, head, base, title, body):
    """Find the open pull request for `head`, or open a draft one. Returns (pull, reused)."""
    try:
        existing = forge.find_pull(head)
        if existing:
            return existing, True
        pull = forge.create_pull(head=head, base=base, title=title, body=body, draft=True)
    except ForgeError:
        raise
    except Exception as e:      # whatever the forge implementation throws is a forge failure, not a crash
        raise ForgeError(type(e).__name__) from None
    if not pull.get("draft"):
        raise ForgeError("the forge did not open the pull request as a draft")
    return pull, False


class LoopbackForge:
    def __init__(self, api_url, repo, token):
        host = urllib.parse.urlsplit(api_url).hostname or ""
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise ForgeError("the built-in forge client is loopback-only. Fix: for a real forge, enable the forge plugin and set forge_plugin = \"forge\" in [config.share]")
        self.base, self.repo, self._token = api_url.rstrip("/"), repo, token

    def _call(self, method, path, body=None):
        req = urllib.request.Request(
            f"{self.base}/repos/{self.repo}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))    # loopback: never via a proxy
        try:
            with opener.open(req, timeout=10) as resp:
                return json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as e:
            raise ForgeError(f"the forge answered {e.code}") from None
        except (urllib.error.URLError, OSError, ValueError):
            raise ForgeError("the forge could not be reached") from None

    def find_pull(self, head):
        pulls = self._call("GET", "/pulls?state=open&head=" + urllib.parse.quote(head, safe=""))
        return pulls[0] if pulls else None

    def create_pull(self, head, base, title, body, draft):
        return self._call("POST", "/pulls", {"head": head, "base": base, "title": title, "body": body, "draft": draft})


def via(rita_command, state):
    """How an invoke reaches the core: the operator's `rita_command` (a command standing in for
    `rita`, used by the tests), else the daemon's socket, `<state root>/rita.sock`, found from this
    plugin's own state directory `<state root>/plugins/share`. A plugin process starts with a
    cleared environment, so a plain `rita` child would not find this instance."""
    if rita_command is not None:
        if not isinstance(rita_command, list) or not rita_command or not all(isinstance(a, str) for a in rita_command):
            raise ForgeError("rita_command must be a list of strings. Fix: set it as an argv list in [config.share]")
        return ("command", list(rita_command))
    parent = os.path.dirname(os.path.normpath(state or ""))
    if os.path.basename(parent) != "plugins":
        raise ForgeError("the plugin state directory is not under a rita state root, so the daemon cannot be found. Fix: run rita share with the daemon up")
    return ("socket", os.path.join(os.path.dirname(parent), "rita.sock"))


class PluginForge:
    """The forge plugin, through the daemon. `repo` is `owner/name` on that forge."""

    def __init__(self, via, repo, plugin="forge", session="share", timeout=120):
        if not repo or "/" not in repo:
            raise ForgeError("forge_repo must be owner/name. Fix: set it in [config.share]")
        self.via, self.repo, self.plugin, self.session, self.timeout = via, repo, plugin, session, timeout

    def _socket(self, path, request):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(self.timeout)
                s.connect(path)
                s.sendall((json.dumps(request) + "\n").encode())
                data = b""
                while not data.endswith(b"\n"):
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    data += chunk
        except OSError as e:
            raise ForgeError(f"the rita daemon is not reachable ({type(e).__name__}). Fix: start it with `rita up`; the forge plugin is reached through the daemon") from None
        try:
            reply = json.loads(data)
        except ValueError:
            raise ForgeError(f"{self.plugin}.{request['action']}: the daemon gave no answer") from None
        if reply.get("ok") is not True:
            raise ForgeError(f"{self.plugin}.{request['action']}: the daemon refused the request: {reply.get('error')}")
        return reply.get("invoke") or {}

    def _command(self, argv, request):
        argv = [*argv, "plugin", "invoke", self.plugin, request["action"], "--session", self.session, "--args", json.dumps(request["args"])]
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=self.timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ForgeError(f"rita could not run {self.plugin}.{request['action']}: {type(e).__name__}. Fix: correct rita_command in [config.share]") from None
        out = done.stdout
        try:
            return json.loads(out[out.index("{"):])
        except ValueError:
            raise ForgeError(f"{self.plugin}.{request['action']} gave no answer (exit {done.returncode})") from None

    def _invoke(self, action, args):
        request = {"op": "invoke", "plugin": self.plugin, "action": action, "args": args, "session": self.session}
        kind, target = self.via
        reply = self._socket(target, request) if kind == "socket" else self._command(target, request)
        if reply.get("ok") is True:
            return reply.get("result")
        if reply.get("decision") == "ask":
            raise ForgeError(f"{self.plugin}.{action} needs an operator grant. Fix: the operator approves it with `rita grant`")
        why = (reply.get("error") or {}).get("message") or reply.get("reason") or "no reason given"
        # The forge plugin's own message (a refused certificate, a 401) is safe to show: it never holds the token.
        raise ForgeError(f"{self.plugin}.{action} failed: {why}. Fix: enable the {self.plugin} plugin with its switch on enforce, and check [config.{self.plugin}]")

    @staticmethod
    def _pull(pr):
        return {"number": pr.get("number"), "html_url": pr.get("html_url", ""), "draft": pr.get("draft"), "head": pr.get("head_ref")}

    def find_pull(self, head):
        # `list_prs`, not `find_pr`: an invoke whose result is null ("none found") is an error in
        # the core, so `find_pr` cannot say "none" over the wire. Open pull requests, fully paged.
        pulls = self._invoke("list_prs", {"repo": self.repo})
        if not isinstance(pulls, list):
            raise ForgeError(f"{self.plugin}.list_prs answered without a list")
        found = [p for p in pulls if isinstance(p, dict) and p.get("head_ref") == head]
        return self._pull(found[0]) if found else None

    def create_pull(self, head, base, title, body, draft):
        pr = self._invoke("open_pr", {"repo": self.repo, "new": {"title": title, "body": body, "head": head, "base": base, "draft": draft}})
        if not isinstance(pr, dict):
            raise ForgeError(f"{self.plugin}.open_pr answered without a pull request")
        return self._pull(pr)
