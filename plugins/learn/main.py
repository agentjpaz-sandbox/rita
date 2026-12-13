#!/usr/bin/env python3
"""learn: the only file of this plugin that speaks the protocol. Logic lives in rita_learn/.

What the core gives this plugin, checked against crates/core:
- `post_tool` and `session_end` events. At `session_end` the core sends `input.summary`: counts
  and ids built from the audit record (prompts, tool calls, denies by rule, grants, routes, model
  calls and cost, errors; no text). When it is there it is the source of the `session_outcome/v1`
  record; this plugin's own per-session counts (tool calls, tool errors) are the fallback when it
  is not. If an adapter ever sends `input.outcome`, its allow-listed fields are used too.
- A lesson arrives as a `post_tool` for a tool named `remember` (or `...__remember`), with the
  text in `tool_input.lesson`.
- `paths.get state` is `<state>/plugins/learn`; `[config.learn]` may set `scorer_command` (argv of
  the scenario runner) and `profile` (the name findings are filed under).
"""
import datetime
import hashlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import rita_sdk as rita  # noqa: E402

from rita_learn import gate, pipeline  # noqa: E402
from rita_learn.store import LearnStore  # noqa: E402


def _store():
    state = rita.api.path("state")
    if not state:
        raise rita.ActionError("no_state", "the core gave no state directory")
    return LearnStore(state)


def _today():
    return datetime.date.today().isoformat()


def _hash(session):
    return hashlib.sha256(str(session).encode()).hexdigest()[:16]


def _profile():
    return rita.api.config("profile") or "default"


def _run(store):
    argv = rita.api.config("scorer_command")
    if not argv:
        return {"skipped": "no scorer configured ([config.learn] scorer_command); nothing is proposed without a score"}
    return pipeline.run(store, pipeline.command_scorer(argv), _today())


@rita.on("post_tool")
def seen(event):
    store, sid = _store(), _hash(event.session)
    response = event.input.get("tool_response")
    failed = isinstance(response, dict) and (response.get("exit_code") not in (None, 0) or bool(response.get("is_error")))
    store.bump_session(sid, tool_calls=1, tool_errors=1 if failed else 0)
    if event.tool_name == "remember" or event.tool_name.endswith("__remember"):
        text = event.tool_input.get("lesson") or event.tool_input.get("text")
        scope = event.tool_input.get("scope")
        record = {"schema": "lesson/v1", "source": f"session:{sid}", "text": text, "profile": _profile()}
        if scope:
            record["scope"] = scope
        pipeline.ingest(store, [record])
    return None


def from_summary(summary):
    """The session_outcome/v1 fields the core's session summary fills. The scrubber still checks each."""
    out = {k: summary[k] for k in ("prompts", "tool_calls", "denies", "grants", "errors", "usd", "seconds") if k in summary}
    routes = summary.get("routes")
    if isinstance(routes, dict) and routes:
        out["route"] = max(sorted(routes), key=lambda r: routes[r])
    return out


@rita.on("session_end")
def ended(event):
    store, sid = _store(), _hash(event.session)
    counts = store.pop_session(sid)
    given = event.input.get("outcome") if isinstance(event.input.get("outcome"), dict) else {}
    outcome = dict(given, schema="session_outcome/v1", session=sid, profile=_profile())
    outcome.setdefault("outcome", "done")
    summary = event.input.get("summary")
    if isinstance(summary, dict):
        outcome.update({k: v for k, v in from_summary(summary).items() if k not in given})
    else:
        outcome.setdefault("tool_calls", counts.get("tool_calls", 0))
        if counts.get("tool_errors"):
            outcome.setdefault("errors", {"tool-error": counts["tool_errors"]})
    pipeline.ingest(store, [outcome])
    _run(store)
    return None       # a learn plugin has no opinion on any event


@rita.action("ingest")
def ingest(args):
    return pipeline.ingest(_store(), args.get("records") or [])


@rita.action("run")
def run(args):
    return _run(_store())


@rita.action("list")
def list_proposals(args):
    return {"proposals": [
        {"id": p["id"], "kind": p["candidate"]["kind"], "status": p["status"], "verdict": p["decision"]["verdict"],
         "why": p["candidate"]["why"]} for p in _store().proposals()]}


@rita.action("decisions")
def decisions(args):
    return {"decisions": _store().decisions()}


@rita.action("force")
def force(args):
    try:
        return gate.force(_store(), args.get("candidate") or {}, args.get("operator"), args.get("reason"), _today())
    except Exception as e:
        raise rita.ActionError("refused", str(e))


if __name__ == "__main__":
    rita.run()
