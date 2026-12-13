"""The findings/<date>-<slug>/ format: build one from a proposal, and validate one.

    findings/<date>-<slug>/
      finding.toml     machine-read index entry, with the provenance hashes
      README.md        Summary, Evidence, Proposed change, Eval result, Provenance, How to adopt or decline
      candidate.json   the candidate/v1 the gate tested, with evidence reduced to a count
      scores.json      before and after, per-scenario deltas, replay counts
"""
import hashlib
import json
import os
import re
import tomllib

from . import audit

SCHEMA = 1
KINDS = ("routing_rule", "route_stats", "router_model", "lesson", "skill_text", "scenario", "script")
MAX_BYTES = 256 * 1024
FILES = ("finding.toml", "README.md", "candidate.json", "scores.json")
_ID = re.compile(r"^(\d{4}-\d{2}-\d{2})-([a-z0-9]+(?:-[a-z0-9]+)*)$")
_NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class Refused(Exception):
    """The finding may not be shared. `code` is the process exit code."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def slugify(text, limit=48):
    words = re.findall(r"[a-z0-9]+", text.lower())
    out = ""
    for w in words:
        if len(out) + len(w) + 1 > limit:
            break
        out = f"{out}-{w}" if out else w
    return out or "finding"


def _canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def _toml_value(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    return json.dumps(str(v), ensure_ascii=False)      # a JSON string is a valid TOML basic string


def _toml(tables):
    lines = []
    for name, table in tables.items():
        lines.append(f"[{name}]")
        lines += [f"{k} = {_toml_value(v)}" for k, v in table.items() if v is not None]
        lines.append("")
    return "\n".join(lines)


def _title(candidate):
    texts = [v for k, v in sorted(candidate["change"].items()) if k.endswith(".text") or k == "text"]
    text = (texts[0] if candidate["kind"] == "lesson" and texts else candidate.get("why", "")) or candidate["kind"]
    first = re.split(r"(?<=[.!?])\s", text.strip())[0].rstrip(".")
    return first[:72]


def _change_files(candidate):
    files = candidate["change"].get("files")
    return list(files) if isinstance(files, list) else []


def content_hash(files):
    """sha256 over the named files' bytes, in name order. `files` maps name to bytes."""
    h = hashlib.sha256()
    for name in sorted(files):
        h.update(name.encode() + b"\0" + files[name] + b"\0")
    return h.hexdigest()


def check_org(proposal):
    """Refuse (exit 3) anything that belongs to an organisation module. No flag overrides this."""
    cand = proposal["candidate"]
    paths = _change_files(cand) + [k for k in cand["change"]] + [str(e) for e in cand.get("evidence", [])]
    if cand.get("scope") == "org" or any(audit.under_orgs(p) or p.startswith("orgs.") for p in paths):
        raise Refused(3, "refused: this belongs to an organisation module. "
                         "Generalise it first, or keep it in orgs/<org>/findings/.")


def build(proposal, slug=None, profile=None, rita_version="0.0.0"):
    """(finding id, {file name: bytes}) for one accepted proposal. Writes nothing."""
    cand, decision = proposal.get("candidate"), proposal.get("decision")
    if not cand or not decision or decision.get("verdict") not in ("kept", "forced") or proposal.get("status") != "accepted":
        raise Refused(2, "this proposal has no accepted gate decision: nothing was measured")
    check_org(proposal)
    title = _title(cand)
    slug = slug or slugify(title)
    profile = profile or cand.get("profile") or "default"
    if not _NAME.match(slug) or not _NAME.match(profile):
        raise Refused(2, "slug and profile must be lower-case words joined by dashes")
    date = proposal["created"]
    fid = f"{date}-{slug}"
    if not _ID.match(fid):
        raise Refused(2, "the proposal has no usable date")

    shared = {k: cand[k] for k in ("schema", "id", "kind", "change", "why", "authority") if k in cand}
    shared["evidence_count"] = len(cand.get("evidence", []))
    replay = decision.get("replay", "not_available")
    scores = {"before": decision.get("before"), "after": decision.get("after"), "deltas": decision.get("deltas", {}),
              "gate_scenarios_failed": decision.get("gate_scenarios_failed", []), "replay": replay,
              "verdict": decision["verdict"]}
    if decision["verdict"] == "forced":
        scores["forced_reason"] = decision.get("reason", "")
    files = {"candidate.json": json.dumps(shared, sort_keys=True, indent=2).encode() + b"\n",
             "scores.json": json.dumps(scores, sort_keys=True, indent=2).encode() + b"\n"}

    change_lines = [f"- `{k}` = `{json.dumps(v)}`" for k, v in sorted(cand["change"].items()) if k != "text"]
    if isinstance(cand["change"].get("text"), str):
        change_lines.append("\n" + cand["change"]["text"])
    replay_line = (f"{replay['runs']} recorded runs replayed, {replay['new_failures']} new failures"
                   if isinstance(replay, dict) else "no replay harness was available")
    proposal_sha = hashlib.sha256(_canonical(proposal)).hexdigest()
    readme = "\n".join([
        f"# {title}", "",
        "## Summary", "", cand.get("why", "") or title, "",
        "## Evidence", "",
        f"Observed under the profile `{profile}`, in {shared['evidence_count']} session record(s). "
        "Counts only: no session id, prompt or transcript is part of a finding.", "",
        "## Proposed change", "", f"Kind: `{cand['kind']}`.", "", *change_lines, "",
        "## Eval result", "",
        "| | Score |", "| --- | --- |",
        f"| Before | {scores['before']} |", f"| After | {scores['after']} |", "",
        f"Gate scenarios failed: {len(scores['gate_scenarios_failed'])}. Replay: {replay_line}. "
        f"Verdict: `{scores['verdict']}`.", "",
        "## Provenance", "",
        f"Candidate `{cand['id']}`. sha256 of the local proposal record: `{proposal_sha}`. "
        "The hash of this directory's content is `content_sha256` in `finding.toml`.", "",
        "## How to adopt or decline", "",
        "Adopt: apply the change above in your own fork and run your scenarios. "
        "Decline: set `status = \"declined\"` in `finding.toml` with a line saying why.", ""])
    files["README.md"] = readme.encode()

    tables = {
        "finding": {"schema": SCHEMA, "id": fid, "title": title, "date": date, "kind": cand["kind"], "status": "proposed"},
        "observed": {"profile": profile, "sessions": shared["evidence_count"], "rita_version": rita_version},
        "evidence": {"before": scores["before"], "after": scores["after"],
                     "gate_scenarios_failed": len(scores["gate_scenarios_failed"]),
                     "replayed_runs": replay["runs"] if isinstance(replay, dict) else None,
                     "replay_new_failures": replay["new_failures"] if isinstance(replay, dict) else None,
                     "verdict": scores["verdict"]},
        "change": {"files": _change_files(cand), "applies": decision.get("applies", "pr_only")},
        "provenance": {"candidate": cand["id"], "proposal_sha256": proposal_sha,
                       "content_sha256": content_hash(files)},
    }
    files["finding.toml"] = _toml(tables).encode()
    return fid, files


def validate(fid, files, deny=None):
    """Problems with one finding directory, as (exit code, message) pairs. `files` maps name to bytes."""
    problems = []
    m = _ID.match(fid)
    if not m:
        problems.append((2, "the directory name is not <date>-<slug>"))
    for name in FILES:
        if name not in files:
            problems.append((2, f"{name} is missing"))
    for name, data in files.items():
        if audit.under_orgs(name):
            problems.append((3, f"{name}: a path under orgs/"))
        if len(data) > MAX_BYTES:
            problems.append((2, f"{name} is over {MAX_BYTES} bytes"))
        text = data.decode("utf-8", "replace")
        for kind in audit.leaks(text):
            problems.append((4, f"{name}: leak audit found {kind}"))
        if deny is not None and deny.hits(text):
            problems.append((4, f"{name}: holds an identifier on the organisation deny-list"))
    if "finding.toml" in files:
        try:
            doc = tomllib.loads(files["finding.toml"].decode())
        except (tomllib.TOMLDecodeError, UnicodeDecodeError):
            return problems + [(2, "finding.toml does not parse")]
        f = doc.get("finding", {})
        if f.get("schema") != SCHEMA:
            problems.append((2, "finding.schema is not 1"))
        if f.get("id") != fid:
            problems.append((2, "finding.id does not equal the directory name"))
        if m and f.get("date") != m.group(1):
            problems.append((2, "finding.date is not the directory's date prefix"))
        if f.get("kind") not in KINDS:
            problems.append((2, "finding.kind is not a known kind"))
        if f.get("status") not in ("proposed", "adopted", "declined"):
            problems.append((2, "finding.status is not proposed, adopted or declined"))
        for path in doc.get("change", {}).get("files", []):
            if audit.under_orgs(path):
                problems.append((3, "change.files names a path under orgs/"))
            elif path.startswith("findings/") or path.startswith("/") or ".." in path:
                problems.append((2, "change.files names a path under findings/ or outside the repository"))
        want = doc.get("provenance", {}).get("content_sha256")
        have = content_hash({n: d for n, d in files.items() if n != "finding.toml"})
        if want != have:
            problems.append((2, "provenance.content_sha256 does not match the directory's content"))
        if not re.fullmatch(r"[0-9a-f]{64}", str(doc.get("provenance", {}).get("proposal_sha256", ""))):
            problems.append((2, "provenance.proposal_sha256 is missing"))
    return problems


def read_dir(path):
    out = {}
    for root, _, names in os.walk(path):
        for name in names:
            full = os.path.join(root, name)
            with open(full, "rb") as f:
                out[os.path.relpath(full, path).replace(os.sep, "/")] = f.read()
    return out


def index_line(fid, title):
    return f"- [{fid}]({fid}/): {title}"
