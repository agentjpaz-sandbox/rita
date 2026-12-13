"""The model behind an interface.

`Model.run(request)` is the only way the pipeline reaches a model. Two implementations:

- `FakeModel`: deterministic, for tests and scenarios. No process, no network, no credentials.
- `ChildProcessModel`: one fresh agent CLI child per request (the isolation the pipeline needs).
  Its argv builder is tested; running it needs a real CLI and model, which the tests do not have.

A request carries a prompt file, a task text and a directory of input files. It never carries the
authoring conversation: a reviewer reads the change, not the author's account of it.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from . import precision

ROLES = ("lens", "verifier", "synthesizer")
STATUSES = ("ok", "max_turns", "timeout", "stalled", "error")
READ_TOOLS = ("Read", "Grep", "Glob")
WRITE_TOOLS = ("Edit", "Write", "NotebookEdit")


@dataclass(frozen=True)
class ModelRequest:
    role: str  # lens | verifier | synthesizer
    agent: str  # the lens id, or the stage name
    kind: str  # judgment | general: a model KIND; the profile binds it to a model
    prompt_file: str
    task: str
    inputs_dir: str
    schema: dict | None = None
    mode: str = "isolated"
    session_id: str = ""
    tools: bool = True  # False: answer from what you have (the wrap-up after max_turns)
    resume: bool = False  # continue session_id instead of starting it
    bash: tuple[str, ...] = ()
    max_turns: int = 4
    timeout_s: int = 1800
    stall_s: int = 300
    round: int = 1
    sample: int = 1
    related_dirs: tuple[str, ...] = ()


@dataclass
class ModelReply:
    status: str  # ok | max_turns | timeout | stalled | error
    output: Any = None  # the parsed structured answer, when there is one
    model: str = ""
    input_tokens: int | None = None  # None: the engine reported no usage
    output_tokens: int | None = None
    error: str = ""


class Model(Protocol):
    engine: str

    def run(self, request: ModelRequest) -> ModelReply: ...


def _read(inputs_dir: str, name: str) -> str:
    try:
        with open(os.path.join(inputs_dir, name), encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


# ---------------------------------------------------------------------------------------------
# Fake model
# ---------------------------------------------------------------------------------------------

# What the fake lenses "notice": a pattern on an ADDED line, and the finding it yields. These are
# fixtures for a deterministic scenario, not a reviewer; nothing here is a substitute for a model.
DEFAULT_RULES: tuple[dict, ...] = (
    {
        "lens": "adversarial-reviewer",
        "pattern": r"\beval\(",
        "severity": "critical",
        "claim": "Untrusted input is passed to eval, so a caller can run arbitrary code.",
        "counterexample": "the input `__import__('os').system('id')` is executed instead of parsed",
        "harm": "Any caller who controls the value runs arbitrary code with the service's credentials.",
    },
    {
        "lens": "reliability-reviewer",
        "pattern": r"except\s*(Exception)?\s*:\s*pass\b",
        "severity": "important",
        "claim": "Every error on this path is swallowed, so a failed write is reported as success.",
        "counterexample": "a write that raises returns normally and the caller records success",
        "harm": "Failed writes are silently lost and the caller cannot retry or alert on them.",
    },
    {
        "lens": "structural-reviewer",
        "pattern": r"rita-seeded-defect",
        "severity": "important",
        "claim": "The guard added here is applied to this branch only; the sibling branch keeps the old behaviour.",
        "counterexample": "the sibling branch is reached with the same input and skips the guard",
        "harm": "Requests on the sibling branch bypass the guard and corrupt the stored total.",
    },
)


@dataclass
class FakeModel:
    """A deterministic model.

    `script` maps an agent (lens id, "verifier", "synthesizer") to a list of canned replies, used
    in order; the last one repeats. A reply is a ModelReply, a dict (a structured answer with
    status ok), None (an empty-handed run), or a callable taking the request. An agent with no
    script falls back to the rules: lenses match DEFAULT_RULES against added lines, the verifier
    confirms a finding exactly when its quote is the added line it cites, and the synthesizer
    stops with no follow-ups.
    """

    script: dict[str, list] = field(default_factory=dict)
    rules: tuple[dict, ...] = DEFAULT_RULES
    name: str = "fake-model"
    engine: str = "fake"
    calls: list[ModelRequest] = field(default_factory=list)
    _cursor: dict[str, int] = field(default_factory=dict)

    def run(self, request: ModelRequest) -> ModelReply:
        self.calls.append(request)
        diff = _read(request.inputs_dir, "diff.patch")
        usage = (len(diff.encode()) // 4 + len(request.task) // 4 + 200, 50)
        if request.agent in self.script:
            steps = self.script[request.agent]
            i = self._cursor.get(request.agent, 0)
            self._cursor[request.agent] = i + 1
            step = steps[min(i, len(steps) - 1)] if steps else None
            if callable(step):
                step = step(request)
            if isinstance(step, ModelReply):
                return step
            if step is None:
                return ModelReply("ok", None, self.name, *usage)
            return ModelReply("ok", json.loads(json.dumps(step)), self.name, *usage)
        if request.role == "lens":
            return ModelReply("ok", self._lens(request.agent, diff), self.name, *usage)
        if request.role == "verifier":
            return ModelReply("ok", self._verify(request, diff), self.name, *usage)
        return ModelReply("ok", self._synth(request), self.name, *usage)

    def _lens(self, lens: str, diff: str) -> dict:
        findings = []
        added = precision.added_lines(diff)
        for rule in self.rules:
            if rule["lens"] != lens:
                continue
            for file in sorted(added):
                for line, text in sorted(added[file].items()):
                    if re.search(rule["pattern"], text):
                        findings.append(
                            {
                                "severity": rule["severity"],
                                "file": file,
                                "line": line,
                                "claim": rule["claim"],
                                "evidence": f"{file}:{line}: {text.strip()}",
                                "quote": text.strip(),
                                "counterexample": rule["counterexample"],
                                "verification": "VERIFIED",
                            }
                        )
        lines = sum(len(v) for v in added.values())
        return {"findings": findings, "coverage": f"fake {lens}: read {lines} added line(s) in {len(added)} file(s)"}

    def _verify(self, request: ModelRequest, diff: str) -> dict:
        added = precision.added_lines(diff)
        batch = json.loads(_read(request.inputs_dir, "findings.json") or "[]")
        harm = {rule["claim"]: rule["harm"] for rule in self.rules}
        verdicts = []
        for f in batch:
            cited = added.get(f.get("file", ""), {}).get(f.get("line"))
            quote = " ".join(str(f.get("quote") or "").split())
            if cited is not None and quote and quote == " ".join(cited.split()):
                verdicts.append(
                    {
                        "id": f["id"],
                        "verdict": "real",
                        "severity_fair": True,
                        "reason": "the quoted line is the added line the finding cites",
                        "proof": f"{f['file']}:{f['line']}: {quote} | fails on: {f.get('counterexample', '')}",
                        "harm": harm.get(f.get("claim", ""), ""),
                    }
                )
            elif cited is None:
                verdicts.append({"id": f["id"], "verdict": "plausible", "severity_fair": True, "reason": "the cited line is not a line this diff adds", "proof": "", "harm": "", "condition": "depends on code outside the diff"})
            else:
                verdicts.append({"id": f["id"], "verdict": "false-positive", "severity_fair": False, "reason": "the quote is not the line the finding cites", "proof": "", "harm": ""})
        return {"verdicts": verdicts, "coverage": f"fake verifier: checked {len(batch)} finding(s) against the diff"}

    def _synth(self, request: ModelRequest) -> dict:
        bundle = json.loads(_read(request.inputs_dir, "bundle.json") or "{}")
        n = len(bundle.get("findings", []))
        return {"combinations": [], "gaps": [], "followups": [], "residual_risk": "medium" if n else "low", "stop": True, "rationale": f"fake synthesizer: {n} finding(s), no follow-up"}


# ---------------------------------------------------------------------------------------------
# Child process model
# ---------------------------------------------------------------------------------------------


def child_argv(request: ModelRequest, *, program: str = "claude", model: str | None = None, schema: str | None = None, budget_usd: float | None = None) -> list[str]:
    """The argv for one fresh reviewer child. The task goes on stdin: variadic flags swallow a trailing argument.

    isolated: user settings only, no MCP servers, the prompt REPLACES the system prompt, read-only
    tools, write tools and every MCP tool disallowed, Bash limited to the registered prefixes.
    session: the prompt is APPENDED and the operator's MCP servers load; for lenses that need an
    organisation's own map. In both, the only files handed in are those in the inputs directory.
    """
    if request.mode not in ("isolated", "session"):
        raise ValueError(f"unknown mode {request.mode!r}")
    argv = [program, "-p", "--setting-sources", "user"]
    if request.resume:
        argv += ["--resume", request.session_id]
    elif request.session_id:
        argv += ["--session-id", request.session_id]
    else:
        argv += ["--no-session-persistence"]
    if model:
        argv += ["--model", model]
    isolated = request.mode == "isolated"
    if isolated or not request.tools:
        argv += ["--strict-mcp-config"]
    argv += ["--system-prompt-file" if isolated else "--append-system-prompt-file", request.prompt_file]
    if not request.tools:
        argv += ["--tools", ""]
    else:
        argv += ["--tools", ",".join(READ_TOOLS + (("Bash",) if request.bash else ()))]
    argv += ["--disallowedTools", *WRITE_TOOLS]
    if isolated or not request.tools:
        argv += ["mcp__*"]
    if request.tools:
        allowed = [f"Bash({prefix}:*)" for prefix in request.bash]
        if not isolated:
            allowed = [*READ_TOOLS, *allowed]
        if allowed:
            argv += ["--allowedTools", *allowed]
    argv += ["--add-dir", request.inputs_dir, "--output-format", "json"]
    if schema:
        # The schema itself, as JSON text: the CLI's --json-schema does not take a file path.
        argv += ["--json-schema", schema]
    if budget_usd is not None:
        argv += ["--max-budget-usd", f"{budget_usd:g}"]
    argv += ["--max-turns", str(request.max_turns)]
    for extra in request.related_dirs:
        argv += ["--add-dir", extra]
    return argv


@dataclass
class ChildProcessModel:
    """Runs each request as a fresh child of an agent CLI. NOT exercised against a real CLI by the tests.

    `models` maps a model kind (judgment, general) to the alias the child is started with; the
    profile owns that binding. `runner` is the seam the tests use in place of subprocess.run.
    Supervision is by `timeout_s` only: the stall detector (silence longer than `stall_s`
    mid-request) needs the stream output format and is not ported.
    """

    program: str = "claude"
    models: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    env: dict[str, str] | None = None
    budget_usd: float | None = None
    runner: Callable[..., Any] = subprocess.run
    engine: str = "child"

    def run(self, request: ModelRequest) -> ModelReply:
        model = self.models.get(request.kind)
        schema = None if request.schema is None else json.dumps(request.schema, separators=(",", ":"))
        argv = child_argv(request, program=self.program, model=model, schema=schema, budget_usd=self.budget_usd)
        try:
            done = self.runner(argv, input=request.task, capture_output=True, text=True, timeout=request.timeout_s, cwd=self.cwd, env=self.env, check=False)
        except subprocess.TimeoutExpired:
            return ModelReply("timeout", model=model or "", error=f"no answer within {request.timeout_s} s")
        except OSError as e:
            return ModelReply("error", model=model or "", error=f"cannot start {self.program}: {e}")
        return parse_child_output(done.returncode, done.stdout, done.stderr, model or "")


def parse_child_output(returncode: int, stdout: str, stderr: str, model: str = "") -> ModelReply:
    """Read the CLI's JSON result envelope. Anything unreadable is an error, never an empty review."""
    try:
        env = json.loads(stdout)
        if not isinstance(env, dict):
            raise ValueError("not an object")
    except ValueError:
        return ModelReply("error", model=model, error=f"child exited {returncode} without a JSON result: {(stderr or stdout).strip()[:300]}")
    usage = env.get("usage") if isinstance(env.get("usage"), dict) else {}
    tokens_in = usage.get("input_tokens")
    if type(tokens_in) is int:
        tokens_in += sum(v for k in ("cache_read_input_tokens", "cache_creation_input_tokens") if type(v := usage.get(k)) is int)
    reply = ModelReply("ok", model=str(env.get("model") or model), input_tokens=tokens_in if type(tokens_in) is int else None, output_tokens=usage.get("output_tokens") if type(usage.get("output_tokens")) is int else None)
    if env.get("subtype") == "error_max_turns":
        reply.status = "max_turns"
        return reply
    if returncode != 0 or env.get("is_error"):
        reply.status = "error"
        reply.error = str(env.get("result") or env.get("subtype") or f"child exited {returncode}")[:300]
        return reply
    out = env.get("structured_output")
    if out is None and isinstance(env.get("result"), str):
        out = _json_answer(env["result"])
        if out is None:
            reply.error = "answer was not JSON: " + env["result"].strip()[:200]
    reply.output = out
    return reply


def _json_answer(text: str) -> Any:
    """The answer as JSON: bare, or inside one Markdown code fence (a tool-less wrap-up answers in
    prose, and models fence it). Anything else is None; the stage's schema check still applies."""
    text = text.strip()
    if text.startswith("```") and text.endswith("```") and text.count("```") == 2:
        text = text[3:-3].strip()
        if text.startswith("json"):
            text = text[4:]
    try:
        return json.loads(text)
    except ValueError:
        return None
