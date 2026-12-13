"""Which agents the operator has started, and how each is to run.

`start` validates the definition, checks its run configuration (`run_config`), writes its
generated bundle under the state directory and records the agent as `registered`. `stop` removes
the record. This file is the operator's intent; the rita daemon's supervisor
(`crates/cli/src/runner.rs`) reads it, fires the agent's triggers and runs it headless
(`runner.py`). Run history and schedule state live in the core store, not here.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import uuid
from pathlib import Path

from . import generate, schema

RUNNER = "rita daemon supervisor: runs headless on its triggers while the daemon is up (`rita agent status`)"
BACKENDS = ("fake", "command", "claude")
RUN_KEYS = {"backend", "script", "every_ms", "inputs", "argv", "bin", "model", "timeout_ms", "backoff_ms",
            "agents_dir", "plugin_dir", "claude_plugin_dir", "rita_bin", "workdir", "env"}
MIN_EVERY_MS = 500
MIN_BACKOFF_MS = 200


class RegistryError(Exception):
    pass


def _file(state_dir: Path) -> Path:
    return Path(state_dir) / "registry.json"


def _read(state_dir: Path) -> dict:
    try:
        data = json.loads(_file(state_dir).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise RegistryError(f"{_file(state_dir)} is not valid JSON ({exc}). Fix: repair or delete it.") from None
    return data if isinstance(data, dict) else {}


def _write(state_dir: Path, data: dict) -> None:
    Path(state_dir).mkdir(parents=True, exist_ok=True)
    tmp = _file(state_dir).with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, _file(state_dir))


def run_config(agent_id: str, agents_dir: Path, given: dict | None) -> dict:
    """How the supervisor runs this agent. Raises RegistryError naming the fix.

    `backend`: `fake` (a scripted model; `script` defaults to `agents/fake/<id>.toml`), `command`
    (`argv`) or `claude` (headless Claude Code; `bin`, `model`). `every_ms` overrides the
    definition's schedule with a fixed interval. `inputs` maps an input (`signals`, `feedback`,
    `infra`, `feedback_format`) to a file. `timeout_ms` bounds one run; `backoff_ms` is the first
    retry delay after a crash, doubled each time. `workdir` is the backend's working directory (and
    the sandbox's worktree); `env` names variables the backend is given beyond the allowlist."""
    cfg = dict(given or {})
    unknown = sorted(set(cfg) - RUN_KEYS)
    if unknown:
        raise RegistryError(f"unknown run settings {unknown}. Fix: use only {sorted(RUN_KEYS)}.")
    cfg.setdefault("backend", "fake")
    cfg["agents_dir"] = str(Path(cfg.get("agents_dir") or agents_dir).resolve())
    if cfg["backend"] not in BACKENDS:
        raise RegistryError(f"unknown backend {cfg['backend']!r}. Fix: one of {', '.join(BACKENDS)}.")
    if cfg["backend"] == "fake":
        script = Path(cfg.get("script") or Path(agents_dir) / "fake" / f"{agent_id}.toml")
        if not script.is_file():
            raise RegistryError(f"the fake backend needs a script; {script} does not exist. Fix: --script <file>.")
        cfg["script"] = str(script.resolve())
    if cfg["backend"] == "command" and not (isinstance(cfg.get("argv"), list) and cfg["argv"] and all(isinstance(a, str) for a in cfg["argv"])):
        raise RegistryError("the command backend needs a command. Fix: --command <program> [args...].")
    if cfg["backend"] == "claude" and not cfg.get("claude_plugin_dir"):
        raise RegistryError("the claude backend needs the rita Claude Code plugin (plugins/claude-code). Fix: run from a rita checkout.")
    for key, floor in (("every_ms", MIN_EVERY_MS), ("timeout_ms", 1000), ("backoff_ms", MIN_BACKOFF_MS)):
        if key in cfg and (isinstance(cfg[key], bool) or not isinstance(cfg[key], int) or cfg[key] < floor):
            raise RegistryError(f"{key} must be a whole number of milliseconds, at least {floor}; an agent never loops hot.")
    if "workdir" in cfg and not (isinstance(cfg["workdir"], str) and Path(cfg["workdir"]).is_dir()):
        raise RegistryError(f"workdir {cfg['workdir']!r} is not a directory. Fix: --workdir <dir>.")
    if "env" in cfg and not (isinstance(cfg["env"], list) and all(isinstance(n, str) and n.isidentifier() for n in cfg["env"])):
        raise RegistryError("env must be a list of variable names. Fix: --env NAME (once per name).")
    inputs = cfg.get("inputs") or {}
    if not isinstance(inputs, dict):
        raise RegistryError("inputs must map a name to a file")
    for name, path in inputs.items():
        if name != "feedback_format" and not Path(path).is_file():
            raise RegistryError(f"input {name}={path}: no such file.")
    cfg["inputs"] = {k: (v if k == "feedback_format" else str(Path(v).resolve())) for k, v in inputs.items()}
    return cfg


def start(agent_id: str, agents_dir: Path, state_dir: Path, *, now: str | None = None, run: dict | None = None) -> dict:
    """Raises `schema.DefinitionError` for an invalid definition: an invalid agent is never started."""
    agent = schema.load(agent_id, agents_dir)
    data = _read(state_dir)
    if agent.id in data:
        return {**data[agent.id], "already": True}
    cfg = run_config(agent.id, agents_dir, run)
    written = generate.write(agent, Path(state_dir) / "bundles" / agent.id)
    entry = {"id": agent.id, "state": "registered", "runner": RUNNER,
             "started_at": now or _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "instance": uuid.uuid4().hex, "run": cfg,
             "bundle": [str(p) for p in written]}
    data[agent.id] = entry
    _write(state_dir, data)
    return {**entry, "already": False}


def stop(agent_id: str, state_dir: Path) -> dict:
    data = _read(state_dir)
    if agent_id not in data:
        raise RegistryError(f"{agent_id} is not started. Fix: see `rita agent list`.")
    entry = data.pop(agent_id)
    _write(state_dir, data)
    return {**entry, "state": "stopped"}


def status(agents_dir: Path, state_dir: Path | None) -> list[dict]:
    """Every definition in the directory, with whether it is valid and whether it is registered."""
    started = _read(state_dir) if state_dir else {}
    rows = []
    for agent_id in schema.list_ids(agents_dir):
        try:
            schema.load(agent_id, agents_dir)
            valid = True
        except schema.DefinitionError:
            valid = False
        entry = started.get(agent_id)
        rows.append({"id": agent_id, "valid": valid, "state": entry["state"] if entry else "stopped",
                     "started_at": entry["started_at"] if entry else None})
    return rows
