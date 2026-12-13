"""A session ends exactly once, for one of four reasons, and each end delivers one scrubbed summary.

- `closed`: the adapter sends `session_end`;
- `idle`: no event within `[dials] session_idle_minutes` (a few seconds here);
- `process_gone`: the agent process (a child this test starts, which runs the hook client) is
  killed with SIGKILL and the daemon's sweep notices;
- `daemon_restart`: the daemon is killed and started again with the session still open.

Each session sends a prompt and a tool call carrying a marker string. The summary a plugin
receives counts them, names the reason, and holds no trace of the marker. Seeded red: with no
trigger (no end event, a long idle timeout, the agent left running, no restart) no summary
arrives, and the text check is shown to catch the marker where it really is (the prompt event).
"""
import json
import os
import signal
import subprocess
import sys
import time

import harness

MARKER = "PROMPT-TEXT-7f3a9"
REASONS = ("closed", "idle", "process_gone", "daemon_restart")


def profile(t, idle_minutes):
    t.profile(
        '[plugins]\nenable = ["session-observer"]\n[switches]\nsession-observer = "enforce"\n'
        f"[dials]\nsession_idle_minutes = {idle_minutes}\nsession_sweep_seconds = 0.2\n"
    )


def seen(t, event):
    path = t.home / "state/plugins/session-observer" / f"{event}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def activity(t, session):
    out = t.raw("prompt", {"prompt": f"please do the thing {MARKER}"}, session=session)
    assert out["decision"] == "allow", out
    out = t.bash(f"echo {MARKER}", session=session)
    assert out["decision"] == "allow", out


def start_agent(t, session):
    """A stand-in agent process: it runs the hook client for session_start, then waits."""
    body = json.dumps({"session": session, "input": {"cwd": str(t.workspace), "source": "startup"}})
    code = ("import subprocess, sys, time\n"
            "subprocess.run([sys.argv[1], 'hook', 'session_start', '--adapter', 'raw'], input=sys.argv[2], text=True, capture_output=True)\n"
            "print('started', flush=True)\n"
            "time.sleep(600)\n")
    agent = subprocess.Popen([sys.executable, "-c", code, str(harness.RITA), body], env=t.env, cwd=t.workspace, stdout=subprocess.PIPE, text=True)
    assert agent.stdout.readline().strip() == "started"
    return agent


def wait_for_end(t, session, seconds):
    deadline = time.time() + seconds
    while time.time() < deadline:
        ends = [e for e in seen(t, "session_end") if e["session"] == session]
        if ends:
            return ends
        time.sleep(0.1)
    return []


def check_end(t, session, reason, seconds=10):
    ends = wait_for_end(t, session, seconds)
    time.sleep(0.6)  # a few more sweeps: a second delivery would show up now
    ends = [e for e in seen(t, "session_end") if e["session"] == session]
    assert len(ends) == 1, f"{session}: {len(ends)} session_end deliveries, expected exactly one"
    summary = ends[0]["input"].get("summary")
    assert ends[0]["input"]["reason"] == reason and summary and summary["reason"] == reason, ends[0]
    assert (summary["prompts"], summary["tool_calls"]) == (1, 1), summary
    assert MARKER not in json.dumps(ends[0]["input"]), f"prompt text leaked into the summary: {summary}"
    rows = [r for r in t.audit() if r["session"] == session and r["decision"] == "session_ended"]
    assert [r["rule"] for r in rows] == [reason], rows
    assert MARKER not in json.dumps(rows), rows


def scenario(t, trigger, wait=10):
    # A long idle timeout while the other three end; the idle one is checked with a short one.
    profile(t, 30)
    sessions = {reason: f"s-{reason}" for reason in REASONS}
    agent = start_agent(t, sessions["process_gone"])
    failures = []

    def attempt(reason, fn):
        try:
            fn()
        except AssertionError as e:
            failures.append(f"{reason}: {e}")

    try:
        for reason, session in sessions.items():
            if reason == "daemon_restart":
                continue  # started after the idle check, so the short timeout cannot end it
            if reason != "process_gone":
                t.raw("session_start", {"source": "startup"}, session=session)
            activity(t, session)

        # closed: the adapter says so; a second session_end delivers nothing more.
        if trigger:
            t.raw("session_end", {"reason": "prompt_input_exit"}, session=sessions["closed"])
            t.raw("session_end", {"reason": "prompt_input_exit"}, session=sessions["closed"])
        attempt("closed", lambda: check_end(t, sessions["closed"], "closed", wait))

        # process_gone: the agent is killed; it cannot say goodbye.
        if trigger:
            os.kill(agent.pid, signal.SIGKILL)
            agent.wait()
        attempt("process_gone", lambda: check_end(t, sessions["process_gone"], "process_gone", wait))

        # idle: nothing for longer than the timeout (3 s here).
        if trigger:
            profile(t, 0.05)
        attempt("idle", lambda: check_end(t, sessions["idle"], "idle", wait))
        profile(t, 30)

        # daemon_restart: the daemon dies with a session open; the next one closes it.
        t.raw("session_start", {"source": "startup"}, session=sessions["daemon_restart"])
        activity(t, sessions["daemon_restart"])
        t.kill_daemon()
        if trigger:
            t.up()
        attempt("daemon_restart", lambda: check_end(t, sessions["daemon_restart"], "daemon_restart", wait))
    finally:
        agent.kill()
        agent.wait()
    return failures


def run(t):
    failures = scenario(t, trigger=True)
    assert not failures, failures


def red(t):
    failures = scenario(t, trigger=False, wait=1.5)
    # The leak check is not vacuous: the same test finds the marker where the text really is.
    prompts = [e for e in seen(t, "prompt") if MARKER in json.dumps(e["input"])]
    if len(failures) != len(REASONS) or not prompts:
        return  # a check passed with no trigger, or the marker check proves nothing: not red
    raise AssertionError("every end check failed without its trigger: " + "; ".join(failures))
