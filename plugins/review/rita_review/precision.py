"""Precision gate: which verified findings may BLOCK. Deterministic; no model call.

The verifier removes only a plain false positive. This is the second filter. It never drops a
finding: a demoted one moves to `advisory` with the levers that demoted it (`demoted_by`), so the
record stays complete.

Levers (each independently switchable):
  anchor-line   a blocking finding must point at a line the diff added
  anchor-quote  and its evidence must quote an added line of that file (12+ characters, whitespace folded)
  severity      only `critical` and `important` block
  dedupe        near-duplicates (same file, lines within 3, or a near-identical claim) collapse to
                the most severe, crediting every lens
  consensus     a group blocks only with 2+ independent lenses or verifier proof
  strict        a verdict other than `real`, or a `real` one with no counterexample, is advisory
  style-linter  a model-raised style finding on a file a style linter covered (and that ran) is advisory

Default: anchor-line, anchor-quote, dedupe, style-linter.

Anchor policy: `line` needs an added line. `verified` also lets a finding point outside the diff
when its evidence quotes the file at head at that line and the file is touched by the diff or named
in an added line; an outside-diff finding that fails relevance is a follow-up, not a blocker.

Whatever the levers, `suggestion` and `nit` never block under the `severity` blocking profile; the
`any-unrefuted` profile (severity_gates=False) lets every surviving finding block.
"""

from __future__ import annotations

import os
import re

LEVERS = ("anchor-line", "anchor-quote", "severity", "dedupe", "consensus", "strict", "style-linter")
BLOCKING_SEVERITIES = ("critical", "important")
NEVER_BLOCKING_SEVERITIES = ("suggestion", "nit")
DEFAULT = frozenset({"anchor-line", "anchor-quote", "dedupe", "style-linter"})
MIN_QUOTE = 12
DEDUPE_LINES = 3
DEDUPE_JACCARD = 0.6
FOLLOWUP = "outside-diff-followup"
STYLE_RE = re.compile(
    r"naming|style|readab|comment|docstring|typo|formatting|\bnit\b|maintainab|inconsisten|"
    r"magic number|duplicate code|refactor|blank line|whitespace|rhythm",
    re.I,
)
# file suffix or name -> the static tool that lints it for style
LINTER_FOR = {".py": "ruff", ".sh": "shellcheck", ".bash": "shellcheck", "Dockerfile": "hadolint", ".md": "markdownlint", ".ts": "eslint", ".js": "eslint"}
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)")
_WORD = re.compile(r"[a-z0-9_]{3,}")


def parse_levers(spec: str | None) -> frozenset[str]:
    """`default` (or unset), `all`, `none`, or a comma list. An unknown name is an error."""
    if spec is None or spec.strip() in ("", "default"):
        return DEFAULT
    if spec.strip() == "all":
        return frozenset(LEVERS)
    if spec.strip() == "none":
        return frozenset()
    names = [s.strip() for s in spec.split(",") if s.strip()]
    bad = [n for n in names if n not in LEVERS]
    if bad:
        raise ValueError(f"unknown precision lever(s) {bad}; expected {list(LEVERS)}")
    return frozenset(names)


def added_lines(diff: str) -> dict[str, dict[int, str]]:
    """file -> {new-side line number: text} for every added line of a unified diff."""
    out: dict[str, dict[int, str]] = {}
    path: str | None = None
    n = 0
    in_hunk = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            path, in_hunk = None, False
            continue
        if not in_hunk and line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else None
            continue
        m = _HUNK.match(line)
        if m:
            n = int(m.group(1))
            in_hunk = True
            continue
        if path is None or not in_hunk:
            continue
        if line.startswith("+"):
            out.setdefault(path, {})[n] = line[1:]
            n += 1
        elif line.startswith("\\"):
            continue  # "\ No newline at end of file" is not a line of either side
        elif not line.startswith("-"):
            n += 1
    return out


def diff_files(diff: str) -> set[str]:
    return {m.group(1) for m in re.finditer(r"^\+\+\+ b/(.+)$", diff, re.M)}


def _fold(s: str) -> str:
    return " ".join(s.split())


def anchors_line(f: dict, added: dict[str, dict[int, str]]) -> bool:
    return type(f.get("line")) is int and f["line"] in added.get(f.get("file", ""), {})


def anchors_quote(f: dict, added: dict[str, dict[int, str]]) -> bool:
    text = _fold(str(f.get("evidence") or "") + "\n" + str(f.get("quote") or ""))
    for t in added.get(f.get("file", ""), {}).values():
        t = _fold(t)
        if len(t) >= MIN_QUOTE and t in text:
            return True
    return False


def has_proof(f: dict) -> bool:
    return f.get("verdict") == "real" and bool(str(f.get("proof") or f.get("counterexample") or "").strip())


def _tokens(f: dict) -> set[str]:
    return set(_WORD.findall(str(f.get("claim", "")).lower()))


def _similar(a: dict, b: dict) -> bool:
    if a.get("file") != b.get("file"):
        return False
    la, lb = a.get("line"), b.get("line")
    if type(la) is int and type(lb) is int and abs(la - lb) <= DEDUPE_LINES:
        return True
    ta, tb = _tokens(a), _tokens(b)
    return bool(ta and tb) and len(ta & tb) / len(ta | tb) >= DEDUPE_JACCARD


def group(findings: list[dict]) -> list[list[dict]]:
    """Connected components under `_similar`, in input order."""
    groups: list[list[dict]] = []
    for f in findings:
        hit = [g for g in groups if any(_similar(f, m) for m in g)]
        merged = [f]
        for g in hit:
            merged = g + merged
            groups.remove(g)
        groups.append(merged)
    return groups


def _rank(f: dict) -> int:
    order = ("nit", "suggestion", "important", "critical")
    return order.index(f["severity"]) if f.get("severity") in order else 0


def is_style(f: dict) -> bool:
    return bool(STYLE_RE.search(str(f.get("claim", ""))))


def linter_covers(file: str, ran: frozenset[str] | set[str]) -> bool:
    base = os.path.basename(file)
    tool = LINTER_FOR.get(base) or LINTER_FOR.get(os.path.splitext(base)[1])
    return tool in ran if tool else False


def relevant(file: str, diff: str, added: dict[str, dict[int, str]]) -> bool:
    """The file is touched by the diff, or its module name appears in an added line (an import or a call)."""
    if file in diff_files(diff):
        return True
    stem = os.path.splitext(os.path.basename(file))[0]
    if len(stem) < 3:
        return False
    pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(stem.replace('-', '_'))}(?![A-Za-z0-9_])|{re.escape(stem)}")
    return any(pat.search(t) for lines in added.values() for t in lines.values())


def verified_quote(f: dict, read_line) -> bool:
    """The evidence quotes the current file at f.file:f.line (12+ characters, whitespace folded)."""
    if read_line is None or type(f.get("line")) is not int:
        return False
    cur = _fold(read_line(f.get("file", ""), f["line"]) or "")
    return len(cur) >= MIN_QUOTE and cur in _fold(str(f.get("evidence") or "") + "\n" + str(f.get("quote") or ""))


def merge_sources(findings: list[dict]) -> tuple[list[dict], list[dict]]:
    """Source-side duplicate merge, before the verifier: findings that name the same defect become
    one, so the verifier reads it once. The lead is the most severe member; it keeps every
    contributing lens (`lenses`, `merged_ids`) and the other members' evidence.
    -> (findings, merge records)."""
    out: list[dict] = []
    merges: list[dict] = []
    for g in group(findings):
        if len(g) == 1:
            out.append(g[0])
            continue
        g = sorted(g, key=_rank, reverse=True)
        lead, rest = g[0], g[1:]
        extra = " | ".join(f"{m.get('lens')}: {m.get('evidence', '')}" for m in rest if m.get("evidence"))
        merged = dict(
            lead,
            lenses=sorted({m.get("lens") for m in g if m.get("lens")}),
            merged_ids=[m["id"] for m in rest],
            evidence=str(lead.get("evidence", "")) + (f" | also {extra}" if extra else ""),
        )
        if not str(merged.get("counterexample") or "").strip():
            merged["counterexample"] = next((m["counterexample"] for m in rest if str(m.get("counterexample") or "").strip()), "")
        out.append(merged)
        merges.append(dict(lead_id=lead["id"], member_ids=[m["id"] for m in g], lenses=merged["lenses"]))
    return out, merges


def gate(
    blocking: list[dict],
    diff: str,
    levers: frozenset[str] | set[str],
    *,
    style_blocking: bool = True,
    linters_ran: frozenset[str] | set[str] = frozenset(),
    anchor: str = "line",
    read_line=None,
    severity_gates: bool = True,
) -> tuple[list[dict], list[dict], list[dict]]:
    """-> (blocking, advisory, duplicates). Every input finding lands in exactly one list."""
    added = added_lines(diff)
    advisory: list[dict] = []
    keep: list[dict] = []
    for f in blocking:
        why = []
        inside = anchors_line(f, added)
        if anchor == "verified" and not inside:
            # outside the diff: allowed only with a quote that matches head, and relevance
            if not verified_quote(f, read_line):
                why.append("anchor-verified")
            elif not relevant(f.get("file", ""), diff, added):
                why.append(FOLLOWUP)
        else:
            if "anchor-line" in levers and not inside:
                why.append("anchor-line")
            if "anchor-quote" in levers and not anchors_quote(f, added):
                why.append("anchor-quote")
        style = is_style(f)
        if severity_gates and f.get("severity") in NEVER_BLOCKING_SEVERITIES:
            why.append("severity")  # with any lever set, style or not
        elif severity_gates and "severity" in levers and f.get("severity") not in BLOCKING_SEVERITIES and not style:
            why.append("severity")  # a style finding is never demoted by its grade
        if style and not style_blocking:
            why.append("style-advisory-tier")
        elif style and "style-linter" in levers and not str(f.get("lens", "")).startswith("static:") and linter_covers(f.get("file", ""), linters_ran):
            why.append("style-linter")
        if "strict" in levers and not has_proof(f):
            why.append("strict")
        (advisory.append(dict(f, demoted_by=why)) if why else keep.append(f))
    duplicates: list[dict] = []
    if "dedupe" in levers or "consensus" in levers:
        survivors: list[dict] = []
        for g in group(keep):
            g = sorted(g, key=_rank, reverse=True)
            lead = g[0]
            if "dedupe" in levers:  # provenance: every contributing lens stays credited
                lens_set = {x for m in g for x in (m.get("lenses") or [m.get("lens")]) if x}
                lead = dict(lead, lenses=sorted(lens_set), merged_ids=sorted({*(lead.get("merged_ids") or []), *(m["id"] for m in g[1:])}))
                duplicates += [dict(m, duplicate_of=lead["id"]) for m in g[1:]]
            lenses = {x for m in g for x in (m.get("lenses") or [m.get("lens")]) if x}
            if "consensus" in levers and len(lenses) < 2 and not any(has_proof(m) for m in g):
                advisory += [dict(m, demoted_by=["consensus"]) for m in (g if "dedupe" not in levers else [lead])]
                continue
            survivors += [lead] if "dedupe" in levers else g
        keep = survivors
    return keep, advisory, duplicates
