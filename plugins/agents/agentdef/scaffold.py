"""`new <id> --from <parent>`: write a definition, a scenario stub and, if asked, a skill skeleton."""

from __future__ import annotations

from pathlib import Path

from . import schema

TEMPLATE = "template"

BARE = '''[agent]
id = "{id}"
purpose = "Describe in one sentence what {id} watches and what it produces"
model = "alias:general"
profile = "default"

[triggers]
events = ["{event}"]

[skills]
use = ["signals:read"]

[policy]
scope = "read-only"

[budget]
usd_per_run = 1

[report]
channel = "log:stdout"
ledger = "findings/{id}/"
'''

CHILD = '''[agent]
id = "{id}"
extends = "{parent}"
purpose = "{purpose}"

# Everything else is inherited from {parent}. Add tables here to narrow it:
# a specialist may drop skills, lower the budget, add denies and tighten the scope.
# It may not widen any of them.
'''

SCENARIO_STUB = '''# Scenario stub for {id}. `stub = true` means: this runs, and it proves nothing.
# `agent test {id}` reports it as a stub, never as a pass. Replace it with a real scenario:
# steps the fake model takes, and what must and must not happen.

[[scenario]]
name = "{id}-first-scenario"
stub = true
trigger = "{trigger}"

[scenario.expect]
outcome = "idle"
'''

SKILL_SKELETON = '''---
name: {id}
description: What this skill lets {id} do, and when to use it
---

# {id}

Say what the skill reads, what it returns, and what it must never do.
Tools it offers are read-only unless the agent's policy lists a grant for them.
'''


class ScaffoldError(Exception):
    pass


def new(agent_id: str, source: str, agents_dir: Path, *, skill: bool = False) -> list[Path]:
    """Create agents/<id>.toml and agents/scenarios/<id>.toml. Returns the files written.
    Refuses to overwrite, and validates what it wrote before returning."""
    agents_dir = Path(agents_dir)
    if not isinstance(agent_id, str) or not schema.ID.match(agent_id) or agent_id == TEMPLATE:
        raise ScaffoldError(f"{agent_id!r} is not a usable agent id (lower-case words joined by '-')")
    definition = agents_dir / f"{agent_id}.toml"
    scenario = agents_dir / "scenarios" / f"{agent_id}.toml"
    skill_file = agents_dir / "skills" / agent_id / "SKILL.md"
    targets = [definition, scenario] + ([skill_file] if skill else [])
    for path in targets:
        if path.exists():
            raise ScaffoldError(f"{path.relative_to(agents_dir)} already exists")
    if source == TEMPLATE:
        text = BARE.format(id=agent_id, event=f"{agent_id.replace('-', '_')}.requested")
        trigger = f"{agent_id.replace('-', '_')}.requested"
    else:
        try:
            parent = schema.load(source, agents_dir)
        except schema.DefinitionError as exc:
            raise ScaffoldError(f"cannot copy {source!r}: {'; '.join(exc.problems)}") from None
        text = CHILD.format(id=agent_id, parent=parent.id, purpose=parent.purpose.replace('"', "'"))
        events = parent.triggers.get("events") or []
        trigger = events[0] if events else ("loop" if parent.triggers.get("loop") else "schedule")
    written = []
    try:
        for path, content in [(definition, text), (scenario, SCENARIO_STUB.format(id=agent_id, trigger=trigger))] + (
            [(skill_file, SKILL_SKELETON.format(id=agent_id))] if skill else []
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            written.append(path)
        schema.load(agent_id, agents_dir)
    except (OSError, schema.DefinitionError) as exc:
        for path in written:
            path.unlink(missing_ok=True)
        raise ScaffoldError(f"the scaffold did not validate and was removed: {exc}") from None
    return written
