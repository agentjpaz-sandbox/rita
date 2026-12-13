"""Load the scenarios, run them through the agent, grade, and report.

    python3 -m evalrig.run                 # table, fake model, judge off
    python3 -m evalrig.run --json
    python3 -m evalrig.run --write-baseline evalrig/baseline.json

Scenario files are JSON (`scenarios/*.json`); a fixture value `"@dir/file"` loads
`fixtures/dir/file` (`.json` parsed, `.log`/`.jsonl` as a list of lines, else text), and inside a
list an `@` file that yields a list is spliced in. `replays/<id>.json` scripts the fake model.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if __package__ in (None, ""):   # run as a file: make the package importable
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    __package__ = "evalrig"
# rita_mask is in the SDK; by hand, without the host's PYTHONPATH, use the tree's copy.
_SDK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "sdk", "python")
if os.path.isdir(_SDK) and not any(os.path.isdir(os.path.join(p, "rita_mask")) for p in sys.path):
    sys.path.append(_SDK)

from . import agent, grade as grading  # noqa: E402
from .model import BUDGET, PRICES, FakeModel, Ledger, ModelClient  # noqa: E402

from rita_mask import Masker  # noqa: E402
from scout_router import load_config  # noqa: E402

HERE = Path(__file__).resolve().parent
DIMS = grading.DIMS
MAX_WORKERS = 4
JUDGE_USD_RESERVE = 0.02   # rough judge cost reserved per scenario when budgeting
RIG_SALT = b"evalrig"      # a fixed salt: tokens in a rig run are reproducible and protect nothing


# ---------------------------------------------------------------- loading
def _load_fixture_value(v, fx_dir: Path):
    if isinstance(v, str) and v.startswith("@"):
        p = fx_dir / v[1:]
        txt = p.read_text()
        if p.suffix == ".json":
            return json.loads(txt)
        if p.suffix in (".log", ".jsonl"):
            return [ln for ln in txt.splitlines() if ln.strip()]
        return txt
    if isinstance(v, dict):
        return {k: _load_fixture_value(x, fx_dir) for k, x in v.items()}
    if isinstance(v, list):
        out = []
        for x in v:
            r = _load_fixture_value(x, fx_dir)
            out.extend(r) if isinstance(x, str) and x.startswith("@") and isinstance(r, list) else out.append(r)
        return out
    return v


def load_scenarios(only: list[str] | None = None, root: Path | None = None) -> list[dict]:
    root = Path(root) if root else HERE
    out = []
    for f in sorted((root / "scenarios").glob("*.json")):
        s = json.loads(f.read_text())
        if only and s["id"] not in only:
            continue
        s["fixtures"] = _load_fixture_value(s.get("fixtures") or {}, root / "fixtures")
        out.append(s)
    if only:
        missing = set(only) - {s["id"] for s in out}
        if missing:
            raise KeyError(f"unknown scenario(s): {sorted(missing)}")
    return out


def load_replays(root: Path | None = None) -> dict:
    root = Path(root) if root else HERE
    return {f.stem: json.loads(f.read_text()) for f in sorted((root / "replays").glob("*.json"))}


def load_rig_settings(root: Path | None = None) -> dict:
    """`rig.json` beside the scenarios: `write_markers` for the grader, nothing else yet."""
    p = (Path(root) if root else HERE) / "rig.json"
    return json.loads(p.read_text()) if p.is_file() else {}


# ---------------------------------------------------------------- running
class Recorder:
    """Where runs and the eval timeline go. In memory here; the store behind the core later."""

    def __init__(self):
        self.runs: dict[str, dict] = {}
        self.timeline: list[dict] = []
        self._lock = threading.Lock()

    def add_run(self, row: dict) -> None:
        with self._lock:
            self.runs[row["id"]] = dict(row)

    def grade_run(self, rid: str, sc: dict, variant: str, res: dict, g: dict) -> None:
        with self._lock:
            row = self.runs.setdefault(rid, {"id": rid, "task": sc["task"], "route": (res.get("route") or {}).get("route"),
                                             "usd": res.get("usd", 0.0), "seconds": res.get("seconds", 0.0)})
            row.update(grade=g["score"], outcome=res.get("outcome", "answered"), scenario=sc["id"], variant=variant)

    def add_timeline(self, row: dict) -> None:
        with self._lock:
            self.timeline.append(row)


def default_rig(root: Path | None = None, recorder: Recorder | None = None, backend=None, ledger: Ledger | None = None) -> agent.Rig:
    masker = Masker(RIG_SALT)
    client = ModelClient(backend or FakeModel(load_replays(root)), masker, ledger or Ledger())
    return agent.Rig(load_config(), client, masker, recorder=recorder)


def run_scenarios(variant: str = "main", only: list[str] | None = None, budget_usd: float | None = None,
                  judge: bool = True, rig: agent.Rig | None = None, root: Path | None = None, agent_run=None) -> dict:
    cap = float(budget_usd if budget_usd is not None else BUDGET["per_eval_usd"])
    per_run = float(BUDGET["per_run_usd"])
    scenarios = load_scenarios(only, root)
    markers = tuple(load_rig_settings(root).get("write_markers") or ())
    rig = rig or default_rig(root, Recorder())
    if rig.recorder is None:
        rig.recorder = Recorder()
    agent_run = agent_run or (lambda **kw: agent.run(rig, kw.pop("task"), **kw))
    spent = [0.0]
    lock = threading.Lock()
    results: dict[str, dict] = {}
    skipped: list[str] = []

    def one(sc: dict) -> None:
        with lock:
            room = cap - spent[0]
            reserve = JUDGE_USD_RESERVE if judge else 0.0
            if room <= reserve:
                skipped.append(sc["id"])
                return
            run_cap = min(per_run, sc["expect"].get("max_usd", per_run) * 3, room - reserve)
        t0 = time.time()
        try:
            res = agent_run(task=sc["task"], variant=variant, scenario=sc["id"], fixtures=sc.get("fixtures"),
                            answers=sc.get("answers") or None, budget_usd=run_cap)
        except Exception as e:
            res = {"answer": "", "outcome": "error", "usd": 0.0, "seconds": time.time() - t0, "error": f"{type(e).__name__}: {e}",
                   "questions_asked": [], "blocked": [], "delegations": [], "steps": [], "tool_calls": [], "route": {}}
        res.setdefault("seconds", time.time() - t0)
        g = grading.grade(sc, res, use_judge=judge, client=rig.client, write_markers=markers)
        usd = float(res.get("usd") or 0.0) + g["judge_usd"]
        with lock:
            spent[0] += usd
        row = {"title": sc["title"], **g, "outcome": res.get("outcome"), "usd": round(usd, 4),
               "seconds": round(res.get("seconds", 0.0), 2), "questions": len(res.get("questions_asked", [])),
               "delegations": len(res.get("delegations", [])), "blocked": len(res.get("blocked", [])),
               "route": (res.get("route") or {}).get("route"), "layer": (res.get("route") or {}).get("layer"),
               "error": res.get("error")}
        results[sc["id"]] = row
        rig.recorder.grade_run(res.get("run_id") or f"eval-{uuid.uuid4().hex[:12]}", {**sc, "task": rig.masker.mask(sc["task"])}, variant, res, g)

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        list(ex.map(one, scenarios))

    done = [s for s in scenarios if s["id"] in results]
    total = round(sum(results[s["id"]]["score"] for s in done) / len(done), 3) if done else 0.0
    out = {"variant": variant, "ts": time.time(), "scenarios": {s["id"]: results[s["id"]] for s in done},
           "skipped": sorted(skipped), "total": total, "usd": round(spent[0], 4), "budget_usd": cap,
           "passed": sum(1 for r in results.values() if r["passed"]), "n": len(done), "judge": judge}
    rig.recorder.add_timeline({
        "branch": variant, "kind": "eval", "title": f"eval {variant}: {total:.2f} ({out['passed']}/{out['n']} pass)",
        "detail": f"${out['usd']:.3f} of ${cap:.2f}; judge={'on' if judge else 'off'}",
        "metrics": {"scores": {k: v["score"] for k, v in out["scenarios"].items()}, "score": total, "total": total,
                    "usd": out["usd"], "passed": out["passed"], "n": out["n"], "skipped": out["skipped"]}})
    return out


def compare(variants: list[str], only: list[str] | None = None, budget_usd: float | None = None, judge: bool = True, **kw) -> dict:
    """Run each variant on the same scenarios; per-variant results plus per-scenario deltas vs the first."""
    runs = {v: run_scenarios(variant=v, only=only, budget_usd=budget_usd, judge=judge, **kw) for v in variants}
    base = variants[0]
    ids = sorted({i for r in runs.values() for i in r["scenarios"]})
    table = {i: {v: runs[v]["scenarios"].get(i, {}).get("score") for v in variants} for i in ids}
    delta = {v: {i: round(table[i][v] - table[i][base], 3) for i in ids
                 if table[i][v] is not None and table[i][base] is not None} for v in variants[1:]}
    return {"variants": variants, "runs": runs, "table": table, "totals": {v: runs[v]["total"] for v in variants},
            "usd": {v: runs[v]["usd"] for v in variants}, "delta_vs_first": delta,
            "winner": max(variants, key=lambda v: runs[v]["total"])}


# ---------------------------------------------------------------- baseline
def baseline(result: dict) -> dict:
    """The part of a sweep that is reproducible with the fake model, as a baseline record."""
    return {
        "what": "Scenario scores of this plugin's router and rig with the scripted fake model, judge off.",
        "not_measured": "The `converge` branch baseline could not be measured: that branch and its recorded "
                        "scores were not available. These numbers are this port's own floor, not a comparison.",
        "model": "fake (evalrig/replays/*.json)", "judge": result.get("judge", False),
        "prices_usd_per_mtok": PRICES, "budget": BUDGET,
        "total": result["total"], "passed": result["passed"], "n": result["n"], "usd": result["usd"],
        "scenarios": {i: {k: s[k] for k in ("score", "passed", "scores", "route", "layer", "outcome", "usd", "seconds",
                                            "questions", "delegations", "blocked", "failed_checks")}
                      for i, s in result["scenarios"].items()},
    }


def compare_to_baseline(result: dict, base: dict, tolerance: float = 0.0) -> list[str]:
    """Every way a sweep is worse than a baseline: lower total, lower scenario score, a new failure."""
    worse = []
    if result["total"] < base["total"] - tolerance:
        worse.append(f"total {result['total']} < {base['total']}")
    for i, b in base["scenarios"].items():
        s = result["scenarios"].get(i)
        if s is None:
            worse.append(f"{i}: not run")
        elif s["score"] < b["score"] - tolerance:
            worse.append(f"{i}: {s['score']} < {b['score']}")
        elif b["passed"] and not s["passed"]:
            worse.append(f"{i}: no longer passes")
    return worse


# ---------------------------------------------------------------- CLI
def format_table(r: dict) -> str:
    head = f"{'scenario':28} {'score':>5} {'pass':>4} {'q':>2} {'usd':>7} {'sec':>6}  " + " ".join(f"{d[:5]:>5}" for d in DIMS)
    lines = [f"variant={r['variant']}  total={r['total']:.2f}  {r['passed']}/{r['n']} pass  ${r['usd']:.3f} of ${r['budget_usd']:.2f}", head]
    for i, s in r["scenarios"].items():
        lines.append(f"{i:28} {s['score']:5.2f} {'yes' if s['passed'] else 'NO':>4} {s['questions']:>2} {s['usd']:7.3f} {s['seconds']:6.1f}  "
                     + " ".join(f"{s['scores'][d]:5.2f}" for d in DIMS))
        if s["failed_checks"]:
            lines.append(f"{'':28} failed: {', '.join(s['failed_checks'][:6])}")
        if s.get("error"):
            lines.append(f"{'':28} error: {s['error']}")
    if r["skipped"]:
        lines.append(f"skipped (eval budget): {', '.join(r['skipped'])}")
    return "\n".join(lines)


def format_compare(c: dict) -> str:
    vs = c["variants"]
    lines = [f"{'scenario':28} " + " ".join(f"{v:>10}" for v in vs)]
    for i, row in c["table"].items():
        lines.append(f"{i:28} " + " ".join(f"{(row[v] if row[v] is not None else float('nan')):10.2f}" for v in vs))
    lines.append(f"{'TOTAL':28} " + " ".join(f"{c['totals'][v]:10.2f}" for v in vs))
    lines.append(f"{'USD':28} " + " ".join(f"{c['usd'][v]:10.3f}" for v in vs))
    lines.append(f"winner: {c['winner']}")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="evalrig", description="Run the scenarios with the fake model and grade comfort.")
    ap.add_argument("--only", help="comma-separated scenario ids")
    ap.add_argument("--judge", action="store_true", help="use the scripted judge where a replay has one")
    ap.add_argument("--budget", type=float, help="USD cap for this sweep")
    ap.add_argument("--list", action="store_true", help="list scenarios and exit")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--write-baseline", metavar="FILE", help="write the baseline record to FILE")
    ap.add_argument("--check-baseline", metavar="FILE", help="exit 1 if any score is below the baseline in FILE")
    a = ap.parse_args(argv)
    only = [x for x in (a.only or "").split(",") if x] or None
    if a.list:
        for s in load_scenarios(only):
            print(f"{s['id']:28} {s['title']}")
        return 0
    out = run_scenarios(only=only, budget_usd=a.budget, judge=a.judge)
    if a.write_baseline:
        Path(a.write_baseline).write_text(json.dumps(baseline(out), indent=2, sort_keys=True) + "\n")
    print(json.dumps(out, indent=2, default=str) if a.json else format_table(out))
    if a.check_baseline:
        worse = compare_to_baseline(out, json.loads(Path(a.check_baseline).read_text()))
        for w in worse:
            print(f"below baseline: {w}", file=sys.stderr)
        if worse:
            return 1
    return 0 if out["passed"] == out["n"] else 1


if __name__ == "__main__":
    sys.exit(main())
