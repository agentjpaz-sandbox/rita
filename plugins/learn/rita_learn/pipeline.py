"""Ingest, mine and gate, tied together. No protocol here; see ../main.py."""
import json
import subprocess

from . import gate, mine, scrub


def ingest(store, raw_records):
    """Scrub each record and store what the allow-list lets through. Returns a report with counts only."""
    report = {"stored": 0, "refused": {}, "dropped_fields": 0}
    for raw in raw_records:
        clean, r = scrub.scrub(raw)
        report["dropped_fields"] += len(r["dropped"])
        if clean is None:
            report["refused"][r["refused"]] = report["refused"].get(r["refused"], 0) + 1
            if r["refused"] == "leak":
                store.add_decision({"schema": "learn.decision/v1", "candidate": None, "verdict": "rejected",
                                    "reason": "leak", "record": r["schema"]})
            continue
        store.add_record(clean)
        report["stored"] += 1
    return report


def run(store, scorer, created, replay=None):
    candidates = mine.mine(store.records())
    decisions = gate.run(store, candidates, scorer, created, replay=replay)
    return {"candidates": len(candidates), "decisions": decisions,
            "proposed": [d["candidate"] for d in decisions if d["verdict"] == "kept"]}


def command_scorer(argv, timeout=300):
    """A scorer that runs the scenario runner as a command: request JSON on stdin, result JSON on stdout."""
    def scorer(candidate):
        proc = subprocess.run(argv, input=json.dumps({"candidate": candidate}), capture_output=True,
                              text=True, timeout=timeout, check=True)
        result = json.loads(proc.stdout)
        if not isinstance(result.get("total"), (int, float)):
            raise ValueError("the scorer returned no total")
        return result
    return scorer
