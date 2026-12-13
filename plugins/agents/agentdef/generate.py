"""From one definition, everything a headless agent needs.

`bundle(agent)` is the machine-readable answer: which profile, which plugins, what starts it, which
tools it may use freely, which it must ask for, which it may never use, its budget and where it
escalates. `render(agent)` adds the files other parts read: a Claude Code subagent and a router
specialist entry. Output is deterministic: the same definition gives the same bytes.
"""

from __future__ import annotations

import json
from pathlib import Path

from .schema import Agent, is_write

BUNDLE_KIND = "agent.headless"
# Always available: how an agent reports. None of them changes anything outside its own ledger
# and its own channel.
REPORT_TOOLS = ("report:finding", "report:propose", "report:page")


def plugins_for(agent: Agent) -> list[str]:
    """The plugins that must be enabled: declared ones, the provider of every skill and grant,
    the channel it escalates through, the masker when masking is required."""
    names = set(agent.plugins)
    for entry in [*agent.skills, *agent.grants]:
        names.add(entry.split(":", 1)[0])
    names.add(agent.report["channel"].split(":", 1)[0])
    if agent.masking == "required":
        names.add("mask")
    if agent.triggers.get("loop"):
        names.add("loop")
    return sorted(names)


def bundle(agent: Agent) -> dict:
    return {
        "v": 1,
        "kind": BUNDLE_KIND,
        "id": agent.id,
        "purpose": agent.purpose,
        "lineage": agent.lineage,
        "model": agent.model,
        "profile": agent.profile,
        "plugins": plugins_for(agent),
        "triggers": {
            "events": list(agent.triggers.get("events", [])),
            "loop": agent.triggers.get("loop"),
            "schedule": agent.triggers.get("schedule"),
        },
        "tools": {
            "allow": sorted([*agent.skills, *REPORT_TOOLS]),
            # May be requested through the grant flow. Never held.
            "ask": sorted(agent.grants),
            # Already granted by the operator, on the named non-production target only.
            "pregranted": sorted(agent.pregrant),
            "deny": sorted(agent.deny),
        },
        "policy": {"scope": agent.scope, "isolation": agent.isolation, "masking": agent.masking},
        "budget": dict(sorted(agent.budget.items())),
        "escalation": {"channel": agent.report["channel"]},
        "report": dict(sorted(agent.report.items())),
        "source_sha256": agent.source_sha256,
    }


def decide(b: dict, tool: str, target: str | None = None, target_class: str | None = None, active_grants: tuple[str, ...] | list[str] = ()) -> tuple[str, str]:
    """(allow | ask | deny, reason) for one tool call under a bundle. Deny wins; a write is never
    allowed without a grant; a pre-grant never applies to a production target."""
    tools = b["tools"]
    if tool in tools["deny"]:
        return "deny", f"{tool} is denied to {b['id']}"
    if is_write(tool):
        if tool in tools["allow"] and b["policy"]["scope"] == "write":
            return "allow", "within write scope"
        if tool not in tools["ask"]:
            return "deny", f"{tool} changes things and {b['id']} may not even ask for it"
        scoped = f"{tool}@{target}" if target else tool
        if scoped in active_grants:
            return "allow", f"operator grant {scoped}"
        if scoped in tools["pregranted"]:
            if target_class == "production":
                return "ask", f"{target} is production; a pre-grant never covers production"
            return "allow", f"pre-granted on {target}"
        return "ask", f"{tool} needs a grant" + (f" on {target}" if target else "")
    if tool in tools["allow"]:
        return "allow", "in skills"
    plugin = tool.split(":", 1)[0]
    if plugin in tools["allow"]:
        return "allow", f"read tool of skill {plugin}"
    return "deny", f"{tool} is not among {b['id']}'s skills"


def subagent_markdown(agent: Agent) -> str:
    """A Claude Code subagent file. The tool list is the built-in read tools only, plus edit tools
    when the scope is `write`; skills arrive as plugin tools under the policy in the bundle."""
    tools = ["Read", "Grep", "Glob"] + (["Edit", "Write", "Bash"] if agent.scope == "write" else [])
    lines = [
        "---",
        f"name: {agent.id}",
        f"description: {json.dumps(agent.purpose)}",
        f"model: {agent.model}",
        f"tools: {', '.join(tools)}",
        "---",
        "",
        f"You are `{agent.id}`. {agent.purpose}.",
        "",
        "Skills you may use: " + ", ".join(f"`{s}`" for s in agent.skills) + ".",
    ]
    if agent.grants:
        lines.append("You may ask for, and never assume, these grants: " + ", ".join(f"`{g}`" for g in agent.grants) + ".")
    if agent.deny:
        lines.append("You may never use: " + ", ".join(f"`{d}`" for d in sorted(agent.deny)) + ".")
    lines += [
        f"Policy scope: {agent.scope}. Report through `{agent.report['channel']}`.",
        "Say what you checked and what you could not check. Propose; a person decides.",
        "",
    ]
    return "\n".join(lines)


def router_entry(agent: Agent) -> dict:
    return {
        "v": 1,
        "kind": "router.specialist",
        "id": agent.id,
        "purpose": agent.purpose,
        "model": agent.model,
        "events": list(agent.triggers.get("events", [])),
        "scope": agent.scope,
    }


def _json(value) -> str:
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def render(agent: Agent) -> dict[str, str]:
    """Relative path -> file content."""
    return {
        f"{agent.id}/headless.json": _json(bundle(agent)),
        f"{agent.id}/subagent.md": subagent_markdown(agent),
        f"{agent.id}/router.json": _json(router_entry(agent)),
    }


def write(agent: Agent, out_dir: Path) -> list[Path]:
    written = []
    for rel, content in render(agent).items():
        path = Path(out_dir) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        written.append(path)
    return written
