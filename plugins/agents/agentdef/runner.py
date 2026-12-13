"""Run one agent once, headless: the run host the rita daemon's supervisor starts for every run.

The supervisor (`crates/cli/src/runner.rs`) owns the schedule, the session, policy, grants, audit,
the meter and the budget. This process owns the agent's side of one run: it loads the definition,
drives a backend (the model), executes the tools the supervisor lets through against the
providers, and reports what the run produced.

Conversation, one JSON object per line. The first line on stdin is the spec. After that this
process writes a request on stdout and reads the supervisor's reply on stdin:

    {"op": "turn", "usd": 0.01, "input_tokens": 0, "output_tokens": 0, "model": "...", "spent": false}
        -> {"ok": true} | {"stop": "budget_exhausted", "reason": "..."}
    {"op": "budget"}                 -> {"usd_left": 0.4, "turns_left": 29}
    {"op": "tool", "tool": "infra:restart", "args": {...}, "target": "main", "tags": [...],
     "target_class": "production", "agent_decision": "ask", "agent_reason": "..."}
        -> {"decision": "allow" | "ask" | "deny", "reason": "...", "grant": "<request id>"}
    {"op": "output", "kind": "finding" | "proposal" | "page" | "executed", "body": {...}} -> {"ok": true}
    {"op": "done", "outcome": "...", "summary": "..."}  (no reply)

Leaving without `done` is a crash; the supervisor records it and retries with backoff. Nothing
here decides a budget or a grant, and nothing here writes the audit record.

Backends: `fake` (a scripted model, the default in tests), `command` (any program speaking the
`call`/`turn`/`output`/`done` lines on its stdio) and `claude` (a headless Claude Code run with
the rita Claude Code plugin loaded, so every tool call it makes passes rita's hooks).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from . import generate, hotjar_stub, schema, signals
from .simulate import FakeModel

PRODUCTION_TAGS = frozenset({"production", "prod", "live"})
REPORT_KINDS = {"report:finding": "finding", "report:propose": "proposal", "report:page": "page"}
BACKENDS = ("fake", "command", "claude")
# What a headless Claude Code run may use itself. Writes, shells and the network are never given:
# the agent proposes, and a write it proposes goes through the grant flow.
CLAUDE_ALLOWED = ("Read", "Grep", "Glob")
CLAUDE_DISALLOWED = ("Bash", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch")


class Stop(Exception):
    """The supervisor said stop (budget). The run ends cleanly with this outcome."""

    def __init__(self, outcome: str, reason: str):
        super().__init__(reason)
        self.outcome, self.reason = outcome, reason


class RunError(Exception):
    pass


class Channel:
    """The line conversation with the supervisor."""

    def __init__(self, rin, rout):
        self.rin, self.rout = rin, rout

    def send(self, obj: dict) -> None:
        self.rout.write(json.dumps(obj, sort_keys=True) + "\n")
        self.rout.flush()

    def ask(self, obj: dict) -> dict:
        self.send(obj)
        line = self.rin.readline()
        if not line:
            raise RunError("the supervisor went away")
        return json.loads(line)


def _load_json(path: str):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RunError(f"input {path}: {exc}") from None


def target_class(tags: list[str]) -> str | None:
    """`production` when any tag says so, whatever the target is called; else the first tag."""
    if any(t in PRODUCTION_TAGS for t in tags):
        return "production"
    return tags[0] if tags else None


class Run:
    """One run: the definition's bundle, its inputs, and the gate to the supervisor."""

    def __init__(self, spec: dict, agents_dir: Path, channel: Channel):
        self.spec = spec
        self.agent = schema.load(spec["agent"], agents_dir)
        self.bundle = generate.bundle(self.agent)
        self.inputs = dict(spec.get("inputs") or {})
        payload = (spec.get("trigger") or {}).get("payload") or {}
        # An event may carry its own inputs (the alert's signals, the new feedback export).
        for key in ("signals", "feedback", "feedback_format", "infra"):
            if isinstance(payload.get(key), str):
                self.inputs[key] = payload[key]
        self.channel = channel
        self.results: dict = {}
        self.counts = {"allowed": 0, "asked": 0, "denied": 0, "outputs": 0}
        inv = _load_json(self.inputs["infra"]) if self.inputs.get("infra") else {"targets": {}}
        if not isinstance(inv.get("targets"), dict):
            raise RunError("the infra inventory needs a `targets` object")
        self.targets = inv["targets"]

    # --- the gate ------------------------------------------------------------------------------

    def turn(self, usd: float, *, input_tokens: int = 0, output_tokens: int = 0, model: str = "", spent: bool = False, turns: int = 1) -> None:
        reply = self.channel.ask({"op": "turn", "usd": usd, "input_tokens": input_tokens, "output_tokens": output_tokens,
                                  "model": model or self.agent.model, "spent": spent, "turns": turns})
        if reply.get("stop"):
            raise Stop(reply["stop"], reply.get("reason", ""))

    def budget(self) -> dict:
        return self.channel.ask({"op": "budget"})

    def output(self, kind: str, body: dict) -> None:
        self.counts["outputs"] += 1
        self.channel.ask({"op": "output", "kind": kind, "body": body})

    def call(self, tool: str, args: dict | None = None) -> dict:
        """One tool call: decided by the bundle, then by the supervisor (policy, grants, audit).
        Only an allowed call reaches a provider. What the model gets back says what happened."""
        args = dict(args or {})
        target = args.get("target") if isinstance(args.get("target"), str) else None
        on_infra = tool.split(":", 1)[0] == "infra" and target is not None
        tags = list((self.targets.get(target) or {}).get("tags") or []) if on_infra else []
        if on_infra and target not in self.targets:
            decision, reason = "deny", f"{target!r} is not in the target inventory; an agent acts only on known targets"
        else:
            decision, reason = generate.decide(self.bundle, tool, target, target_class(tags))
        reply = self.channel.ask({"op": "tool", "tool": tool, "args": args, "target": target, "tags": tags,
                                  "target_class": target_class(tags), "agent_decision": decision, "agent_reason": reason})
        final = reply.get("decision", "deny")
        if final == "deny":
            self.counts["denied"] += 1
            return {"denied": reply.get("reason", "")}
        if final == "ask":
            self.counts["asked"] += 1
            return {"asked": reply.get("reason", ""), "grant_request": reply.get("grant", "")}
        self.counts["allowed"] += 1
        if tool in REPORT_KINDS:
            body = args if tool != "report:page" else {"channel": self.bundle["escalation"]["channel"], **args}
            self.output(REPORT_KINDS[tool], body)
            return {"ok": True}
        result = self.provide(tool, args)
        self.results[tool] = result
        if schema.is_write(tool):
            # The fake infra provider records the action; a real provider would perform it.
            self.output("executed", {"tool": tool, "target": target})
        return result

    # --- providers -----------------------------------------------------------------------------

    def provide(self, tool: str, args: dict):
        """Reads return data; writes are performed by the (fake) provider and recorded."""
        try:
            if tool == "signals:read":
                return signals.validate_signals(_load_json(self._input("signals")))
            if tool == "signals:triage":
                return signals.triage(_load_json(self._input("signals")))
            if tool in ("feedback:read", "feedback:rank"):
                doc = _load_json(self._input("feedback"))
                if self.inputs.get("feedback_format") == "hotjar-stub":
                    doc = hotjar_stub.to_neutral(doc)
                # Masking sits between the source and the model: with it required there is no
                # path that hands the model the raw document.
                doc = signals.mask_feedback(doc) if self.agent.masking == "required" else signals.validate_feedback(doc)
                return doc if tool == "feedback:read" else signals.rank_feedback(doc)
            if tool == "infra:list":
                return [{"target": name, "tags": t.get("tags", [])} for name, t in sorted(self.targets.items())]
            if tool in ("infra:status", "infra:logs"):
                t = self.targets.get(args.get("target", ""), {})
                return t.get(tool.split(":")[1], {"error": "no data"})
        except (signals.FormatError, RunError, KeyError) as exc:
            return {"error": "bad_input", "message": str(exc)}
        return {"ok": True}

    def _input(self, key: str) -> str:
        if not self.inputs.get(key):
            raise RunError(f"no `{key}` input. Fix: `rita agent start {self.agent.id} --input {key}=<file>`.")
        return self.inputs[key]

    def read_context(self) -> dict:
        """What a model-backed run is given up front: every read skill it holds, through the gate."""
        context = {}
        for tool in self.bundle["tools"]["allow"]:
            if tool in REPORT_KINDS or schema.is_write(tool):
                continue
            if tool in ("infra:status", "infra:logs"):
                context[tool] = {name: self.call(tool, {"target": name}) for name in sorted(self.targets)}
            elif tool in ("signals:read", "signals:triage", "feedback:read", "feedback:rank", "infra:list"):
                key = {"signals": "signals", "feedback": "feedback"}.get(tool.split(":")[0])
                if key and not self.inputs.get(key):
                    continue
                context[tool] = self.call(tool)
        return context


# --- backends ----------------------------------------------------------------------------------


def load_script(path: str) -> dict:
    """A fake model's script: `[model]` (usd_per_turn, crash_after_turns) and `[[step]]` (tool,
    args, for_each_result_of), the same step format as the scenarios."""
    try:
        text = Path(path).read_text(encoding="utf-8")
        doc = json.loads(text) if path.endswith(".json") else tomllib.loads(text)
    except (OSError, ValueError) as exc:
        raise RunError(f"fake script {path}: {exc}") from None
    steps = doc.get("step")
    if not isinstance(steps, list) or not all(isinstance(s, dict) and isinstance(s.get("tool"), str) for s in steps):
        raise RunError(f"fake script {path}: needs [[step]] entries with a tool")
    return doc


def run_fake(run: Run, backend: dict) -> str:
    doc = load_script(backend["script"])
    model = doc.get("model", {})
    per_turn = float(model.get("usd_per_turn", 0.01))
    crash_after = model.get("crash_after_turns")
    for index, (tool, args) in enumerate(FakeModel(doc["step"]).calls(run.results)):
        if crash_after is not None and index >= int(crash_after):
            # A model process that dies mid-run. No `done` is sent.
            os._exit(3)
        run.turn(per_turn, model="fake")
        run.call(tool, args)
    return "completed"


def run_command(run: Run, backend: dict) -> str:
    """A generic backend: any program. It gets `{"spec", "bundle"}` on its first stdin line and then
    speaks `{"op": "call", "tool", "args"}`, `{"op": "turn", ...}`, `{"op": "output", "kind", "body"}`
    and `{"op": "done", "outcome"}`, one per line, reading one reply line per request but `done`."""
    argv = backend.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise RunError("the command backend needs an argv list")
    proc = subprocess.Popen(sandboxed(backend, argv), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1,
                            env=backend_env(run.spec, backend), cwd=backend.get("workdir") or None)
    def send(msg) -> bool:
        # The backend may exit before reading (a sandbox refusal does, at once): a closed pipe is
        # the same end as stdout closing, so its own message on stderr stays the last word.
        try:
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
            return True
        except BrokenPipeError:
            return False

    try:
        outcome = None
        lines = proc.stdout if send({"spec": run.spec, "bundle": run.bundle}) else ()
        for line in lines:
            msg = json.loads(line)
            op = msg.get("op")
            if op == "done":
                outcome = str(msg.get("outcome") or "completed")
                break
            if op == "call":
                reply = {"result": run.call(str(msg.get("tool", "")), msg.get("args") or {})}
            elif op == "turn":
                run.turn(float(msg.get("usd", 0)), input_tokens=int(msg.get("input_tokens", 0)),
                         output_tokens=int(msg.get("output_tokens", 0)), model=str(msg.get("model", "")))
                reply = {"ok": True}
            elif op == "output" and msg.get("kind") in ("finding", "proposal"):
                run.call("report:finding" if msg["kind"] == "finding" else "report:propose", msg.get("body") or {})
                reply = {"ok": True}
            else:
                reply = {"error": f"unknown op {op!r}"}
            if not send(reply):
                break
        if outcome is None:
            raise RunError(f"the command backend ended without `done` (exit {proc.wait()})")
        return outcome
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        try:
            proc.stdin.close()
        except BrokenPipeError:
            pass


OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "findings": {"type": "array", "items": {"type": "object", "properties": {
            "summary": {"type": "string"}, "severity": {"type": "string"},
            "evidence": {"type": "array", "items": {"type": "string"}}}, "required": ["summary", "evidence"]}},
        "proposals": {"type": "array", "items": {"type": "object", "properties": {
            "summary": {"type": "string"}, "rank": {"type": "integer"}, "theme": {"type": "string"},
            "action": {"type": "string"}, "target": {"type": "string"},
            "evidence": {"type": "array", "items": {"type": "string"}}}, "required": ["summary", "evidence"]}},
    },
    "required": ["findings", "proposals"],
}


def claude_prompt(run: Run, context: dict) -> str:
    b = run.bundle
    return "\n".join([
        f"You are the headless agent `{b['id']}`: {b['purpose']}.",
        "This is one scheduled run with no person attached. Everything you may read is below, already",
        "gathered through rita's policy (and masked where the definition requires it).",
        f"You may propose, and never perform, these actions: {', '.join(b['tools']['ask']) or 'none'}.",
        "A proposed action names `action` and `target`; a person decides through rita's grant flow.",
        "Every finding and proposal cites the ids of the inputs behind it as `evidence`.",
        "Answer with the structured output only.",
        "",
        "Context (JSON):",
        json.dumps(context, sort_keys=True, ensure_ascii=False),
    ])


def claude_argv(run: Run, backend: dict, prompt: str, usd_left: float) -> list[str]:
    """The headless Claude Code command line. The rita Claude Code plugin is loaded, so every tool
    call the run makes passes `rita hook`; only read tools are allowed; the budget is a hard cap."""
    argv = [backend.get("bin") or "claude", "-p", prompt,
            "--output-format", "json",
            "--no-session-persistence",
            "--plugin-dir", backend["plugin_dir"],
            "--json-schema", json.dumps(OUTPUT_SCHEMA, sort_keys=True),
            "--allowedTools", ",".join(CLAUDE_ALLOWED),
            "--disallowedTools", ",".join(CLAUDE_DISALLOWED),
            "--max-budget-usd", f"{max(usd_left, 0.0):.2f}",
            "--append-system-prompt", generate.subagent_markdown(run.agent)]
    if backend.get("model"):
        argv += ["--model", backend["model"]]
    return argv


# What a backend's process is given of this host's environment, besides the names the operator
# passed (`rita agent start --env NAME`). rita's own paths stay so that `rita sandbox` and `rita hook`
# find the right home; nothing else of the operator's environment (cloud keys, tokens) does.
ENV_KEEP = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TERM", "TZ", "SHELL", "TMPDIR",
            "RITA_HOME", "RITA_OPERATOR_DIR", "RITA_NO_AUTOSTART", "RITA_SANDBOX_FORCE_ABI")
# Headless Claude Code logs in with its own files under ~/.claude, or with one of these.
CLAUDE_ENV = ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")


def backend_env(spec: dict, backend: dict, extra: tuple = ()) -> dict:
    names = set(ENV_KEEP) | set(extra) | {n for n in backend.get("env") or [] if isinstance(n, str)}
    env = {k: v for k, v in os.environ.items() if k in names or k.startswith("LC_")}
    # Every hook the run fires is attributed to this run's session, and marks it as an agent.
    env["RITA_AGENT_SESSION"] = spec["session"]
    return env


def sandboxed(backend: dict, argv: list[str]) -> list[str]:
    """The backend's command behind `rita sandbox ... --` when the profile's sandbox switch is on.
    The supervisor builds the prefix (worktree, paths, network); nothing here widens it."""
    prefix = backend.get("sandbox")
    return [*prefix, *argv] if isinstance(prefix, list) and prefix else list(argv)


def claude_env(spec: dict, backend: dict) -> dict:
    env = backend_env(spec, backend, CLAUDE_ENV)
    rita_bin = backend.get("rita_bin")
    if rita_bin:
        env["PATH"] = str(Path(rita_bin).parent) + os.pathsep + env.get("PATH", "")
    return env


def parse_claude(stdout: str) -> dict:
    """The `--output-format json` result: cost, turns, and the structured output."""
    try:
        doc = json.loads(stdout.strip().splitlines()[-1] if stdout.strip() else "")
    except (ValueError, IndexError):
        raise RunError("the claude backend printed no JSON result") from None
    out = doc.get("structured_output")
    if not isinstance(out, dict) and isinstance(doc.get("result"), str):
        try:
            out = json.loads(doc["result"])
        except ValueError:
            out = None
    usage = doc.get("usage") or {}
    return {
        "usd": float(doc.get("total_cost_usd") or 0.0),
        "turns": int(doc.get("num_turns") or 1),
        "input_tokens": int(usage.get("input_tokens") or 0),
        "output_tokens": int(usage.get("output_tokens") or 0),
        "budget_hit": doc.get("subtype") == "error_max_budget_usd",
        "error": bool(doc.get("is_error")),
        "output": out if isinstance(out, dict) else {},
    }


def run_claude(run: Run, backend: dict) -> str:
    if not backend.get("plugin_dir"):
        raise RunError("the claude backend needs the rita Claude Code plugin directory")
    left = run.budget()
    if left.get("usd_left", 0) <= 0:
        raise Stop("budget_exhausted", "no budget left for this run")
    context = run.read_context()
    argv = claude_argv(run, backend, claude_prompt(run, context), float(left["usd_left"]))
    exe = shutil.which(argv[0]) or argv[0]
    try:
        proc = subprocess.run(sandboxed(backend, [exe, *argv[1:]]), capture_output=True, text=True, env=claude_env(run.spec, backend),
                              timeout=float(backend.get("timeout_s", 600)), stdin=subprocess.DEVNULL,
                              cwd=backend.get("workdir") or None)
    except FileNotFoundError:
        raise RunError(f"{argv[0]!r} is not installed. Fix: install Claude Code, or start the agent with --backend fake.") from None
    try:
        result = parse_claude(proc.stdout)
    except RunError as exc:
        # A refusal from `rita sandbox` (or a crash) is on stderr: keep its last line in the record.
        last = (proc.stderr or "").strip().splitlines()[-1:] or [""]
        raise RunError(f"{exc} (exit {proc.returncode}): {last[0][:400]}") from None
    # The money is spent whatever happened; the supervisor meters it and may stop the run here.
    run.turn(result["usd"], input_tokens=result["input_tokens"], output_tokens=result["output_tokens"],
             model=backend.get("model") or run.agent.model, spent=True, turns=result["turns"])
    if result["budget_hit"]:
        raise Stop("budget_exhausted", "the model run reached its budget cap")
    for finding in result["output"].get("findings") or []:
        if isinstance(finding, dict):
            run.call("report:finding", finding)
    for proposal in result["output"].get("proposals") or []:
        if not isinstance(proposal, dict):
            continue
        action = proposal.get("action")
        if isinstance(action, str) and action:
            # A proposed action is a tool call like any other: decided, audited, asked for.
            proposal = {**proposal, "gate": run.call(action, {"target": proposal.get("target")} if proposal.get("target") else {})}
        run.call("report:propose", proposal)
    if result["error"]:
        raise RunError(f"the claude run ended with an error (exit {proc.returncode})")
    return "completed"


def main(rin=None, rout=None, agents_dir: Path | None = None) -> int:
    rin, rout = rin or sys.stdin, rout or sys.stdout
    channel = Channel(rin, rout)
    line = rin.readline()
    try:
        spec = json.loads(line)
        backend = spec.get("backend") or {"kind": "fake"}
        if backend.get("kind") not in BACKENDS:
            raise RunError(f"unknown backend {backend.get('kind')!r}; one of {', '.join(BACKENDS)}")
        run = Run(spec, Path(spec.get("agents_dir") or agents_dir), channel)
        try:
            outcome = {"fake": run_fake, "command": run_command, "claude": run_claude}[backend["kind"]](run, backend)
            summary = f"{run.counts['allowed']} allowed, {run.counts['asked']} asked, {run.counts['denied']} denied, {run.counts['outputs']} outputs"
        except Stop as stop:
            outcome, summary = stop.outcome, stop.reason
        channel.send({"op": "done", "outcome": outcome, "summary": summary, "counts": run.counts})
        return 0
    except (RunError, schema.DefinitionError, ValueError, KeyError) as exc:
        print(f"agent run failed: {exc}", file=sys.stderr)
        return 2
