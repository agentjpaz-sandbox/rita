"""Mine candidate lessons from scrubbed records. Deterministic; no model call.

Input is what `scrub` let through, nothing else. Output is a list of candidate/v1 records.
"""
import hashlib
import json
import re
from collections import Counter, defaultdict

MIN_SESSIONS = 3      # a signal must recur in this many sessions before it is a candidate
MIN_TRIALS = 5        # sessions on a route before its statistics are proposed
GOOD = ("merged", "pr-opened", "done")


def candidate(kind, change, why, evidence, authority="learn", scope="shared", profile=""):
    body = json.dumps({"kind": kind, "change": change}, sort_keys=True, separators=(",", ":"))
    return {
        "schema": "candidate/v1",
        "id": hashlib.sha256(body.encode()).hexdigest()[:16],
        "kind": kind, "change": change, "why": why,
        "evidence": sorted(set(evidence)), "authority": authority, "scope": scope, "profile": profile,
    }


def _slug(text, n=6):
    words = re.findall(r"[a-z0-9]+", text.lower())[:n]
    return "-".join(words)[:48] or "lesson"


def mine(records):
    outcomes = [r for r in records if r["schema"] == "session_outcome/v1"]
    lessons = [r for r in records if r["schema"] == "lesson/v1"]
    profiles = Counter(o.get("profile", "") for o in outcomes)
    profile = profiles.most_common(1)[0][0] if profiles else ""
    out = []

    # 1. Lessons the agent or the operator wrote down.
    for l in lessons:
        key = _slug(l["text"])
        out.append(candidate(
            "lesson", {f"lessons.{key}.text": l["text"], f"lessons.{key}.status": "active"},
            "A lesson recorded during a session.", [l.get("source", "operator")],
            authority="operator" if l.get("source", "operator").startswith("operator") else "learn",
            scope=l.get("scope", "shared"), profile=l.get("profile") or profile))

    # 2. A rule that keeps denying: the agent needs guidance, not another denial.
    by_rule = defaultdict(list)
    for o in outcomes:
        for rule in o.get("denies", {}):
            by_rule[rule].append(o["session"])
    for rule, sessions in sorted(by_rule.items()):
        if len(set(sessions)) >= MIN_SESSIONS:
            safe = rule.replace(":", "-")
            out.append(candidate(
                "skill_text",
                {"files": [f"skills/learned/{safe}.md"],
                 "text": f"The rule `{rule}` denied tool calls in {len(set(sessions))} of {len(outcomes)} sessions. "
                         "State the allowed alternative so the agent takes it first."},
                f"Rule {rule} recurs across sessions.", sessions, profile=profile))

    # 3. The same error key across sessions.
    by_error = defaultdict(list)
    for o in outcomes:
        for key in o.get("errors", {}):
            by_error[key].append(o["session"])
    for key, sessions in sorted(by_error.items()):
        if len(set(sessions)) >= MIN_SESSIONS:
            name = "error-" + key.replace(":", "-")
            out.append(candidate(
                "lesson",
                {f"lessons.{name}.text": f"The error `{key}` recurred in {len(set(sessions))} sessions; check for it before retrying.",
                 f"lessons.{name}.status": "active"},
                f"Error {key} recurs across sessions.", sessions, profile=profile))

    # 4. Route statistics, once a route has enough trials.
    by_route = defaultdict(list)
    for o in outcomes:
        if o.get("route"):
            by_route[o["route"]].append(o)
    for route, runs in sorted(by_route.items()):
        if len(runs) >= MIN_TRIALS:
            wins = sum(1 for o in runs if o["outcome"] in GOOD and not o.get("corrections"))
            out.append(candidate(
                "route_stats",
                {f"routing.proven.{route}.trials": len(runs), f"routing.proven.{route}.successes": wins},
                f"Route {route}: {wins} of {len(runs)} sessions ended well without a correction.",
                [o["session"] for o in runs], profile=profile))

    # 5. The same prompt, typed again and again, wants to be a command.
    by_fp = defaultdict(list)
    for o in outcomes:
        for fp in set(o.get("prompt_fingerprints", [])):
            by_fp[fp].append(o["session"])
    for fp, sessions in sorted(by_fp.items()):
        if len(set(sessions)) >= MIN_SESSIONS:
            out.append(candidate(
                "script",
                {"files": [f"tools/learned/{fp}.md"],
                 "text": f"A prompt with fingerprint {fp} was typed in {len(set(sessions))} sessions. Turn it into a command."},
                "A prompt recurs across sessions.", sessions, profile=profile))

    seen, unique = set(), []
    for c in out:
        if c["id"] not in seen:
            seen.add(c["id"])
            unique.append(c)
    return unique
