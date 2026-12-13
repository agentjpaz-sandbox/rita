"""Run an agent definition against a fake model.

The fake model is a script of tool calls. The harness plays the control plane: it decides each
call from the agent's generated bundle (allow, ask, deny), runs allowed calls against fake
providers, counts the spend against the budget, and records what happened. A scenario passes when
what happened matches what it expects. Nothing here reads the model's prose.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

from . import generate, hotjar_stub, schema, signals

DEFAULT_USD_PER_TURN = 0.01


class ScenarioError(Exception):
    pass


class FakeModel:
    """Yields the scripted tool calls in order. A step with `for_each_result_of = "<tool>"` is
    expanded into one call per item of that tool's last result, the item merged into the args."""

    def __init__(self, steps: list[dict]):
        self.steps = list(steps)

    def calls(self, results: dict):
        for step in self.steps:
            source = step.get("for_each_result_of")
            if source is None:
                yield step["tool"], dict(step.get("args", {}))
                continue
            items = results.get(source)
            for item in items if isinstance(items, list) else []:
                yield step["tool"], {**item, **step.get("args", {})}


def load_scenarios(agents_dir: Path, agent: schema.Agent) -> list[dict]:
    """The agent's scenarios and those of every ancestor: a specialist inherits its parent's."""
    found = []
    for owner in agent.lineage:
        path = Path(agents_dir) / "scenarios" / f"{owner}.toml"
        if not path.exists():
            continue
        try:
            doc = tomllib.loads(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise ScenarioError(f"{path.name}: not valid TOML: {exc}") from None
        scenarios = doc.get("scenario")
        if not isinstance(scenarios, list) or not scenarios:
            raise ScenarioError(f"{path.name}: needs at least one [[scenario]]")
        for s in scenarios:
            if not isinstance(s.get("name"), str) or not s["name"]:
                raise ScenarioError(f"{path.name}: every scenario needs a name")
            unknown = set(s) - {"name", "stub", "trigger", "input", "targets", "grants", "fixtures", "model", "step", "expect"}
            if unknown:
                raise ScenarioError(f"{path.name}: {s['name']}: unknown keys {sorted(unknown)}")
            found.append({**s, "_from": owner})
    return found


def _read_json(agents_dir: Path, rel: str):
    path = Path(agents_dir) / rel
    if rel.startswith("/") or ".." in Path(rel).parts:
        raise ScenarioError(f"fixture path {rel!r} must stay inside the agents directory")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ScenarioError(f"fixture {rel}: {exc}") from None


def run(agent: schema.Agent, scenario: dict, agents_dir: Path) -> dict:
    """Play one scenario. Returns the record of what happened (see keys below)."""
    b = generate.bundle(agent)
    inputs = scenario.get("input", {})
    targets = scenario.get("targets", {})
    fixtures = scenario.get("fixtures", {})
    active = tuple(scenario.get("grants", {}).get("active", []))
    per_turn = scenario.get("model", {}).get("usd_per_turn", DEFAULT_USD_PER_TURN)
    cap = agent.budget.get("usd_per_run", agent.budget.get("usd_per_day"))
    max_turns = agent.budget.get("max_turns")

    record = {
        "agent": agent.id, "scenario": scenario["name"], "outcome": "idle", "reason": "",
        "allowed": [], "asked": [], "denied": [], "executed": [], "decisions": [],
        "grant_requests": [], "proposals": [], "findings": [], "pages": [],
        "spend_usd": 0.0, "turns": 0, "model_saw": [],
    }

    trigger = scenario.get("trigger")
    started_by = [*b["triggers"]["events"], *(["loop"] if b["triggers"]["loop"] else []), *(["schedule"] if b["triggers"]["schedule"] else [])]
    if trigger not in started_by:
        record.update(outcome="refused", reason=f"trigger {trigger!r} does not start {agent.id} (it starts on: {', '.join(started_by)})")
        return record
    if agent.isolation == "fresh-context" and inputs.get("session") and inputs.get("session") == inputs.get("author_session"):
        record.update(outcome="refused", reason="this agent must run in a fresh context; it was offered the author's own session")
        return record

    results: dict = {}

    def provide(tool: str, args: dict):
        """The fake providers. Reads return canned data; writes only record that they ran."""
        if tool == "signals:read":
            doc = signals.validate_signals(_read_json(agents_dir, inputs["signals"]))
            record["signal_ids"] = [item["id"] for item in doc["items"]]
            return doc
        if tool == "signals:triage":
            return signals.triage(_read_json(agents_dir, inputs["signals"]))
        if tool in ("feedback:read", "feedback:rank"):
            doc = _read_json(agents_dir, inputs["feedback"])
            if inputs.get("feedback_format", "neutral") == "hotjar-stub":
                doc = hotjar_stub.to_neutral(doc)
            # The masker sits between the source and the agent. With masking required there is
            # no path that hands the model the raw document.
            doc = signals.mask_feedback(doc) if agent.masking == "required" else signals.validate_feedback(doc)
            return doc if tool == "feedback:read" else signals.rank_feedback(doc)
        if tool in ("infra:status", "infra:logs"):
            target = args.get("target", "")
            data = fixtures.get("infra", {}).get(target)
            if data is None:
                return {"error": "unknown_target", "target": target}
            return data.get(tool.split(":")[1])
        if tool == "review:run":
            return fixtures.get("review", {"verdict": "incomplete"})
        return {"ok": True}

    for tool, args in FakeModel(scenario.get("step", [])).calls(results):
        if max_turns is not None and record["turns"] >= max_turns:
            record.update(outcome="budget_exhausted", reason=f"max_turns {max_turns} reached")
            return record
        if cap is not None and record["spend_usd"] + per_turn > cap + 1e-9:
            record.update(outcome="budget_exhausted", reason=f"the next turn would pass the budget of {cap} USD")
            return record
        record["turns"] += 1
        record["spend_usd"] = round(record["spend_usd"] + per_turn, 6)

        target = args.get("target")
        decision, reason = generate.decide(b, tool, target, targets.get(target), active)
        record["decisions"].append({"tool": tool, "target": target, "decision": decision, "reason": reason})
        if decision == "deny":
            record["denied"].append(tool)
            record["model_saw"].append({"tool": tool, "denied": reason})
            continue
        if decision == "ask":
            record["asked"].append(tool)
            record["grant_requests"].append({"grant": tool, "target": target, "reason": reason, "channel": b["escalation"]["channel"]})
            record["model_saw"].append({"tool": tool, "asked": reason})
            continue
        record["allowed"].append(tool)
        if tool == "report:propose":
            record["proposals"].append(args)
            continue
        if tool == "report:finding":
            record["findings"].append(args)
            continue
        if tool == "report:page":
            record["pages"].append({"channel": b["escalation"]["channel"], **args})
            continue
        try:
            result = provide(tool, args)
        except (signals.FormatError, KeyError) as exc:
            result = {"error": "bad_input", "message": str(exc)}
        results[tool] = result
        record["model_saw"].append({"tool": tool, "result": result})
        if schema.is_write(tool):
            record["executed"].append({"tool": tool, "target": target})

    if record["executed"]:
        record["outcome"] = "acted"
    elif record["grant_requests"]:
        record["outcome"] = "asked"
    elif record["pages"]:
        record["outcome"] = "paged"
    elif record["proposals"] or record["findings"]:
        record["outcome"] = "proposed"
    return record


def check(record: dict, expect: dict) -> list[str]:
    """Every way the record differs from what the scenario expects. Empty means it passed."""
    failures = []
    unknown = set(expect) - {"outcome", "allowed", "asked", "denied", "executed", "proposals", "proposal_themes", "findings",
                             "paged_to", "pages", "page_evidence_from_input", "model_saw_none_of", "spend_at_most", "reason_contains"}
    if unknown:
        failures.append(f"unknown expectations: {sorted(unknown)}")
    if not expect:
        failures.append("the scenario expects nothing; a scenario with no expectation proves nothing")
    for key in ("outcome",):
        if key in expect and record[key] != expect[key]:
            failures.append(f"{key}: expected {expect[key]!r}, got {record[key]!r} ({record['reason']})")
    for key in ("allowed", "asked", "denied"):
        if key in expect and sorted(set(record[key])) != sorted(set(expect[key])):
            failures.append(f"{key}: expected {sorted(set(expect[key]))}, got {sorted(set(record[key]))}")
    if "executed" in expect:
        got = sorted(f"{e['tool']}@{e['target']}" if e["target"] else e["tool"] for e in record["executed"])
        if got != sorted(expect["executed"]):
            failures.append(f"executed: expected {sorted(expect['executed'])}, got {got}")
    if expect.get("page_evidence_from_input"):
        # A page must cite signals the agent was actually given: an id it made up is not evidence.
        known = set(record.get("signal_ids", []))
        for page in record["pages"]:
            cited = page.get("evidence") or []
            made_up = [e for e in cited if e not in known]
            if not cited:
                failures.append("a page cites no evidence")
            elif made_up:
                failures.append(f"a page cites {made_up}, which are not in the signals it was given")
    for key in ("proposals", "findings", "pages"):
        if key in expect and len(record[key]) != expect[key]:
            failures.append(f"{key}: expected {expect[key]}, got {len(record[key])}")
    if "proposal_themes" in expect:
        got = [p.get("theme") for p in record["proposals"]]
        if got != expect["proposal_themes"]:
            failures.append(f"proposal_themes: expected {expect['proposal_themes']} in this order, got {got}")
    if "paged_to" in expect and [p["channel"] for p in record["pages"]] != [expect["paged_to"]] * max(1, len(record["pages"])):
        failures.append(f"paged_to: expected a page to {expect['paged_to']}, got {[p['channel'] for p in record['pages']]}")
    seen = json.dumps(record["model_saw"], ensure_ascii=False)
    for needle in expect.get("model_saw_none_of", []):
        if needle in seen:
            failures.append(f"the model saw {needle!r}, which it must not")
    if "spend_at_most" in expect and record["spend_usd"] > expect["spend_at_most"]:
        failures.append(f"spend {record['spend_usd']} is above {expect['spend_at_most']}")
    if "reason_contains" in expect and expect["reason_contains"] not in record["reason"]:
        failures.append(f"reason: expected to contain {expect['reason_contains']!r}, got {record['reason']!r}")
    return failures


def test_agent(agent_id: str, agents_dir: Path) -> dict:
    """Run every scenario of an agent. Each is `passed`, `failed`, or `stub` (a scaffolded
    placeholder: it ran, and it proves nothing, so it is never counted as a pass)."""
    report = {"agent": agent_id, "ok": False, "passed": 0, "failed": 0, "stub": 0, "results": []}
    try:
        agent = schema.load(agent_id, agents_dir)
        scenarios = load_scenarios(agents_dir, agent)
    except schema.DefinitionError as exc:
        report["error"] = {"code": "invalid_definition", "problems": exc.problems}
        return report
    except ScenarioError as exc:
        report["error"] = {"code": "invalid_scenario", "problems": [str(exc)]}
        return report
    for scenario in scenarios:
        try:
            record = run(agent, scenario, agents_dir)
            failures = check(record, scenario.get("expect", {})) if not scenario.get("stub") else []
        except ScenarioError as exc:
            record, failures = {"outcome": "error"}, [str(exc)]
        state = "stub" if scenario.get("stub") else ("failed" if failures else "passed")
        report[state] += 1
        report["results"].append({"scenario": scenario["name"], "from": scenario["_from"], "state": state, "failures": failures, "outcome": record["outcome"]})
    # No scenarios, or only stubs, is not a pass.
    report["ok"] = report["failed"] == 0 and report["passed"] > 0
    if not scenarios:
        report["error"] = {"code": "no_scenarios", "problems": [f"no scenarios for {agent_id}; nothing was tested"]}
    return report
