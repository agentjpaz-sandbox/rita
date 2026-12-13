"""The agent definition format: parse, validate, resolve inheritance.

An agent is one TOML file that binds a purpose to triggers, skills, a model alias, a policy scope,
a budget and a place to report. Validation is strict on purpose: an unknown key is an error,
because a misspelt restriction must not silently disappear.
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ID = re.compile(r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$")
ALIAS = re.compile(r"^alias:[a-z][a-z0-9-]*$")
SKILL = re.compile(r"^[a-z][a-z0-9-]*(:[a-z][a-z0-9-]*)?$")
GRANT = re.compile(r"^[a-z][a-z0-9-]*:[a-z][a-z0-9-]*$")
PREGRANT = re.compile(r"^([a-z][a-z0-9-]*:[a-z][a-z0-9-]*)@([a-z][a-z0-9-]*)$")
EVENT = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
CHANNEL = re.compile(r"^[a-z][a-z0-9-]*:\S+$")
CRON_FIELD = re.compile(r"^(\*|\d+(-\d+)?)(/\d+)?(,(\*|\d+(-\d+)?)(/\d+)?)*$")

SCOPES = ("read-only", "propose", "write")  # narrowest first
ISOLATIONS = ("shared", "fresh-context")
MASKING = ("off", "required")
# Verbs that change something. A skill entry `<plugin>:<verb>` with one of these is a write.
WRITE_VERBS = frozenset({
    "apply", "exec", "scale", "restart", "destroy", "delete", "deploy", "rollback", "merge", "approve",
    "write", "push", "close", "ready", "create", "update", "patch",
})
PRODUCTION_NAMES = frozenset({"prod", "production", "live"})

TABLES = {
    "agent": {"id", "extends", "purpose", "model", "profile"},
    "triggers": {"loop", "events", "schedule"},
    "skills": {"use", "drop"},
    "plugins": {"use"},
    "policy": {"scope", "grants", "pregrant", "deny", "isolation", "masking"},
    "budget": {"usd_per_day", "usd_per_run", "max_turns"},
    "report": {"channel", "ledger", "receipt", "status_context"},
}

# What a skill obliges its agent to. These are the "may not" column of the first three roles,
# written as rules so that a copy of a role cannot quietly drop them.
SKILL_RULES = {
    "review:run": {
        "isolation": "fresh-context",
        "deny": ["forge:merge", "forge:approve"],
        "why": "a reviewer may not approve a change written in its own context, and may not merge",
    },
    "feedback:read": {
        "masking": "required",
        "why": "user feedback is read only after masking",
    },
}


class DefinitionError(Exception):
    """One or more problems with a definition. `problems` lists every one found."""

    def __init__(self, problems: list[str], agent: str = ""):
        self.problems, self.agent = problems, agent
        super().__init__(f"{agent or 'definition'}: " + "; ".join(problems))


@dataclass
class Agent:
    id: str
    purpose: str
    model: str
    profile: str
    extends: str | None
    triggers: dict
    skills: list[str]
    plugins: list[str]
    scope: str
    grants: list[str]
    pregrant: list[str]
    deny: list[str]
    isolation: str
    masking: str
    budget: dict
    report: dict
    lineage: list[str] = field(default_factory=list)
    source_sha256: str = ""

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def _strings(value, problems: list[str], where: str, pattern: re.Pattern | None = None) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        problems.append(f"{where} must be a list of strings")
        return []
    if len(set(value)) != len(value):
        problems.append(f"{where} has duplicates")
    if pattern is not None:
        for item in value:
            if not pattern.match(item):
                problems.append(f"{where}: {item!r} is not well formed")
    return list(value)


def is_write(skill: str) -> bool:
    return ":" in skill and skill.split(":", 1)[1] in WRITE_VERBS


def parse(text: str) -> dict:
    """TOML to a raw table, with the shape checks that need no other file."""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise DefinitionError([f"not valid TOML: {exc}"]) from None
    problems = []
    for table, value in raw.items():
        if table not in TABLES:
            problems.append(f"unknown table [{table}]")
        elif not isinstance(value, dict):
            problems.append(f"[{table}] must be a table")
        else:
            for key in sorted(set(value) - TABLES[table]):
                problems.append(f"unknown key {table}.{key}")
    if "agent" not in raw:
        problems.append("missing [agent]")
    if problems:
        raise DefinitionError(problems)
    return raw


def validate_loop_spec(path: Path) -> list[str]:
    """The part of loop-spec/v1 an agent trigger depends on: an id, a kind, a cadence and a stop
    rule that keeps the operator's stop and never ends the loop on a stall."""
    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        return [f"triggers.loop: {path.name} does not exist"]
    except ValueError as exc:
        return [f"triggers.loop: {path.name} is not JSON ({exc})"]
    problems = []
    if not isinstance(spec, dict):
        return [f"triggers.loop: {path.name} must be an object"]
    if spec.get("schema") != "loop-spec/v1":
        problems.append("triggers.loop: schema must be loop-spec/v1")
    if not isinstance(spec.get("id"), str) or not ID.match(spec.get("id", "")):
        problems.append("triggers.loop: id is missing or malformed")
    if spec.get("kind") not in ("sentinel", "one-shot", "detector", "work-progression"):
        problems.append("triggers.loop: kind must be sentinel, one-shot, detector or work-progression")
    cadence = spec.get("cadence")
    if not isinstance(cadence, dict) or cron_problem(cadence.get("cron")):
        problems.append("triggers.loop: cadence.cron must be a five-field cron expression")
    stop = spec.get("stop")
    if not isinstance(stop, dict) or stop.get("operator_stop") is not True:
        problems.append("triggers.loop: stop.operator_stop must be true")
    elif "complete_when" not in stop:
        problems.append("triggers.loop: stop.complete_when is required (a verified condition, or \"unextracted\")")
    return problems


def cron_problem(value) -> str | None:
    if not isinstance(value, str):
        return "must be a string"
    fields = value.split()
    if len(fields) != 5 or not all(CRON_FIELD.match(f) for f in fields):
        return "must be a five-field cron expression"
    return None


def _check_own(raw: dict, expected_id: str | None) -> list[str]:
    """Problems visible in one file alone."""
    p: list[str] = []
    agent = raw["agent"]
    ident = agent.get("id")
    if not isinstance(ident, str) or not ID.match(ident):
        p.append("agent.id must be lower-case words joined by '-'")
    elif expected_id is not None and ident != expected_id:
        p.append(f"agent.id is {ident!r} but the file is {expected_id}.toml")
    if "extends" in agent and (not isinstance(agent["extends"], str) or not ID.match(agent["extends"])):
        p.append("agent.extends must be an agent id")
    if "purpose" in agent and (not isinstance(agent["purpose"], str) or len(agent["purpose"].strip()) < 10):
        p.append("agent.purpose must say what the agent is for (10 characters or more)")
    if "model" in agent and (not isinstance(agent["model"], str) or not ALIAS.match(agent["model"])):
        p.append("agent.model must be an alias (alias:<name>); the profile binds it to a model")
    if "profile" in agent and (not isinstance(agent["profile"], str) or not ID.match(agent["profile"])):
        p.append("agent.profile must be a profile name")

    triggers = raw.get("triggers", {})
    _strings(triggers.get("events"), p, "triggers.events", EVENT)
    if "schedule" in triggers and cron_problem(triggers["schedule"]):
        p.append("triggers.schedule " + cron_problem(triggers["schedule"]))
    if "loop" in triggers and (not isinstance(triggers["loop"], str) or triggers["loop"].startswith("/") or ".." in Path(triggers["loop"]).parts):
        p.append("triggers.loop must be a path inside the agents directory")

    skills = raw.get("skills", {})
    _strings(skills.get("use"), p, "skills.use", SKILL)
    _strings(skills.get("drop"), p, "skills.drop", SKILL)
    _strings(raw.get("plugins", {}).get("use"), p, "plugins.use", ID)

    policy = raw.get("policy", {})
    if "scope" in policy and policy["scope"] not in SCOPES:
        p.append(f"policy.scope must be one of {', '.join(SCOPES)}")
    _strings(policy.get("grants"), p, "policy.grants", GRANT)
    _strings(policy.get("deny"), p, "policy.deny", SKILL)
    for item in _strings(policy.get("pregrant"), p, "policy.pregrant", PREGRANT):
        m = PREGRANT.match(item)
        if m and m.group(2) in PRODUCTION_NAMES:
            p.append(f"policy.pregrant: {item!r} pre-grants a production target; production always asks")
    if "isolation" in policy and policy["isolation"] not in ISOLATIONS:
        p.append(f"policy.isolation must be one of {', '.join(ISOLATIONS)}")
    if "masking" in policy and policy["masking"] not in MASKING:
        p.append(f"policy.masking must be one of {', '.join(MASKING)}")

    budget = raw.get("budget", {})
    for key in ("usd_per_day", "usd_per_run"):
        if key in budget and (isinstance(budget[key], bool) or not isinstance(budget[key], (int, float)) or budget[key] <= 0):
            p.append(f"budget.{key} must be a positive number")
    if "max_turns" in budget and (isinstance(budget["max_turns"], bool) or not isinstance(budget["max_turns"], int) or budget["max_turns"] <= 0):
        p.append("budget.max_turns must be a positive whole number")

    report = raw.get("report", {})
    if "channel" in report and (not isinstance(report["channel"], str) or not CHANNEL.match(report["channel"])):
        p.append("report.channel must be <kind>:<target>, for example log:stdout")
    for key in ("ledger", "receipt", "status_context"):
        if key in report and (not isinstance(report[key], str) or not report[key]):
            p.append(f"report.{key} must be a non-empty string")
    return p


def _merge(parent: Agent | None, raw: dict, problems: list[str]) -> dict:
    """Child over parent. A child inherits everything and may only narrow policy and budget."""
    agent, policy, budget = raw["agent"], raw.get("policy", {}), raw.get("budget", {})
    skills = raw.get("skills", {})
    if parent is None:
        out = {
            "purpose": agent.get("purpose", ""),
            "model": agent.get("model", ""),
            "profile": agent.get("profile", "default"),
            "triggers": dict(raw.get("triggers", {})),
            "skills": list(skills.get("use", [])),
            "plugins": list(raw.get("plugins", {}).get("use", [])),
            "scope": policy.get("scope", "read-only"),
            "grants": list(policy.get("grants", [])),
            "pregrant": list(policy.get("pregrant", [])),
            "deny": list(policy.get("deny", [])),
            "isolation": policy.get("isolation", "shared"),
            "masking": policy.get("masking", "off"),
            "budget": dict(budget),
            "report": dict(raw.get("report", {})),
        }
        if skills.get("drop"):
            problems.append("skills.drop only makes sense with agent.extends")
        return out

    out = {
        "purpose": agent.get("purpose", parent.purpose),
        "model": agent.get("model", parent.model),
        "profile": agent.get("profile", parent.profile),
        "triggers": {**parent.triggers, **raw.get("triggers", {})},
        "plugins": sorted(set(parent.plugins) | set(raw.get("plugins", {}).get("use", []))),
        "report": {**parent.report, **raw.get("report", {})},
    }
    dropped = set(skills.get("drop", []))
    for name in sorted(dropped - set(parent.skills)):
        problems.append(f"skills.drop: {name!r} is not inherited from {parent.id}")
    out["skills"] = [s for s in parent.skills if s not in dropped] + [s for s in skills.get("use", []) if s not in parent.skills]

    scope = policy.get("scope", parent.scope)
    if scope in SCOPES and SCOPES.index(scope) > SCOPES.index(parent.scope):
        problems.append(f"policy.scope {scope!r} is wider than {parent.id}'s {parent.scope!r}; a specialist can only narrow")
    out["scope"] = scope
    grants = policy.get("grants", parent.grants)
    for g in sorted(set(grants) - set(parent.grants)):
        problems.append(f"policy.grants: {g!r} is not among {parent.id}'s grants; a specialist can only narrow")
    out["grants"] = list(grants)
    pregrant = policy.get("pregrant", parent.pregrant)
    for g in sorted(set(pregrant) - set(parent.pregrant)):
        problems.append(f"policy.pregrant: {g!r} is not pre-granted to {parent.id}; a specialist can only narrow")
    out["pregrant"] = list(pregrant)
    # Denies accumulate: a child cannot lift one.
    out["deny"] = sorted(set(parent.deny) | set(policy.get("deny", [])))
    isolation = policy.get("isolation", parent.isolation)
    if parent.isolation == "fresh-context" and isolation != "fresh-context":
        problems.append(f"policy.isolation cannot be relaxed from {parent.id}'s fresh-context")
    out["isolation"] = isolation
    masking = policy.get("masking", parent.masking)
    if parent.masking == "required" and masking != "required":
        problems.append(f"policy.masking cannot be turned off; {parent.id} requires it")
    out["masking"] = masking
    merged_budget = dict(parent.budget)
    for key, value in budget.items():
        if key in parent.budget and isinstance(value, (int, float)) and value > parent.budget[key]:
            problems.append(f"budget.{key} {value} is above {parent.id}'s {parent.budget[key]}; a specialist can only narrow")
        merged_budget[key] = value
    out["budget"] = merged_budget
    return out


def _check_resolved(a: dict, agents_dir: Path) -> list[str]:
    """Problems that depend on the whole resolved definition."""
    p: list[str] = []
    if len(a["purpose"].strip()) < 10:
        p.append("agent.purpose is required")
    if not ALIAS.match(a["model"] or ""):
        p.append("agent.model is required (alias:<name>)")
    t = a["triggers"]
    if not (t.get("loop") or t.get("events") or t.get("schedule")):
        p.append("triggers: at least one of loop, events or schedule is required; an agent nothing starts never runs")
    if t.get("loop"):
        p.extend(validate_loop_spec(agents_dir / t["loop"]))
    if not a["skills"]:
        p.append("skills.use is required: an agent with no skills can do nothing")
    use, deny, grants = set(a["skills"]), set(a["deny"]), set(a["grants"])
    for s in sorted(use & deny):
        p.append(f"{s!r} is both used and denied")
    for g in sorted(use & grants):
        p.append(f"policy.grants: {g!r} is also in skills.use; an agent may ask for a grant, it never holds it")
    for item in a["pregrant"]:
        m = PREGRANT.match(item)
        if m and m.group(1) not in grants:
            p.append(f"policy.pregrant: {item!r} names a grant that is not in policy.grants")
    if a["scope"] != "write":
        for s in sorted(s for s in use if is_write(s)):
            p.append(f"skills.use: {s!r} changes things, but policy.scope is {a['scope']!r}; list it under policy.grants to ask for it")
    for g in sorted(g for g in grants if not is_write(g)):
        p.append(f"policy.grants: {g!r} is not a write verb; reads belong in skills.use")
    if not (a["budget"].get("usd_per_day") or a["budget"].get("usd_per_run")):
        p.append("budget: usd_per_day or usd_per_run is required; an agent with no budget does not start")
    if not a["report"].get("channel"):
        p.append("report.channel is required: an agent must have somewhere to escalate")
    for skill, rule in SKILL_RULES.items():
        if skill not in use:
            continue
        if "isolation" in rule and a["isolation"] != rule["isolation"]:
            p.append(f"policy.isolation must be {rule['isolation']!r} with {skill}: {rule['why']}")
        if "masking" in rule and a["masking"] != rule["masking"]:
            p.append(f"policy.masking must be {rule['masking']!r} with {skill}: {rule['why']}")
        for d in rule.get("deny", []):
            if d not in deny:
                p.append(f"policy.deny must include {d!r} with {skill}: {rule['why']}")
    return p


def load(agent_id: str, agents_dir: Path, _seen: tuple[str, ...] = ()) -> Agent:
    """Load, validate and resolve one agent. Raises DefinitionError listing every problem."""
    agents_dir = Path(agents_dir)
    if not isinstance(agent_id, str) or not ID.match(agent_id):
        raise DefinitionError([f"{agent_id!r} is not an agent id"])
    if agent_id in _seen:
        raise DefinitionError([f"extends cycle: {' -> '.join((*_seen, agent_id))}"], agent_id)
    path = agents_dir / f"{agent_id}.toml"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        raise DefinitionError([f"no definition at {path.name}"], agent_id) from None
    try:
        raw = parse(text)
    except DefinitionError as exc:
        raise DefinitionError(exc.problems, agent_id) from None
    problems = _check_own(raw, agent_id)
    parent = None
    extends = raw["agent"].get("extends")
    if isinstance(extends, str) and ID.match(extends):
        try:
            parent = load(extends, agents_dir, (*_seen, agent_id))
        except DefinitionError as exc:
            problems.append(f"agent.extends {extends!r}: {'; '.join(exc.problems)}")
    if problems:
        raise DefinitionError(problems, agent_id)
    merged = _merge(parent, raw, problems)
    problems.extend(_check_resolved(merged, agents_dir))
    if problems:
        raise DefinitionError(problems, agent_id)
    return Agent(
        id=agent_id,
        extends=extends,
        lineage=[*(parent.lineage if parent else []), agent_id],
        source_sha256=hashlib.sha256(text.encode()).hexdigest(),
        **merged,
    )


def list_ids(agents_dir: Path) -> list[str]:
    return sorted(p.stem for p in Path(agents_dir).glob("*.toml"))
