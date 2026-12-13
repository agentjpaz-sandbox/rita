"""Activity shows where each session ran: the device (this machine) and the repository (the name of
the git checkout the agent works in, never its path), for open and ended sessions alike, without a
line added to the core."""
import socket

from console import Console


def device():
    for f in ("/proc/sys/kernel/hostname", "/etc/hostname"):
        try:
            name = open(f).read().strip()
            if name:
                return name
        except OSError:
            pass
    return socket.gethostname()


def check(t, checkout):
    if checkout:
        (t.workspace / ".git").mkdir()
    t.hook("SessionStart", {"source": "startup"}, session="placed-session")
    t.bash("ls", session="placed-session")
    with Console(t) as c:
        rows = [r for r in c.get_json("/api/v1/activity?limit=1000")["records"] if r["session"] == "placed-session"]
        assert rows and all((r["device"], r["repo"]) == (device(), "workspace") for r in rows), rows
        assert str(t.workspace) not in str(rows), "the path was shown"
        page = c.get("/activity")
        assert f"{device()} · workspace" in page and ">workspace<" in page
        # Still there after the session ends.
        t.hook("SessionEnd", {"reason": "exit"}, session="placed-session")
        rows = [r for r in c.get_json("/api/v1/activity?limit=1000")["records"] if r["session"] == "placed-session"]
        assert rows[-1]["event"] == "session_end" and all(r["repo"] == "workspace" for r in rows), rows
    stored = (t.home / "state").glob("*.db")
    assert not any(str(t.workspace).encode() in p.read_bytes() for p in stored), "the workspace path was stored"


def run(t):
    check(t, checkout=True)


def red(t):
    # Seeded failure: the agent works outside any git checkout, so there is no repository to show.
    check(t, checkout=False)
