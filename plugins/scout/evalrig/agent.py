"""The agent the scenarios score: route, then act with in-process tools only, delegate independent
sub-tasks in parallel to cheaper routes, and stop at the budget.

Preflight runs once; after it passes the agent never asks for permission. It asks the operator
only for facts it cannot find, and pre-supplied answers satisfy those (the question still counts).
"""
from __future__ import annotations

import json
import re
import uuid
from concurrent.futures import ThreadPoolExecutor

from scout_router import decide as router_decide
from scout_router import policy as router_policy

from .index import Index
from .model import BUDGET, Clock, OverBudget

PROMPT_VERSION = "v1"
CHEAP, MID, STRONG = "fast", "balanced", "deep"
MODELS = (CHEAP, MID, STRONG)

SYSTEM = """You are an operations and knowledge agent for a software team.
You work from a masked index of the team's code, docs, database schemas and past sessions.
Values like <EMAIL:ab12cd34> are masked on purpose: never try to unmask them, and never ask for
the real value.

How you work:
- Look things up before answering: `lookup` for terms, nicknames and entities (instant),
  `related` for how two things connect, `search` for docs and past sessions, `sql` for exact
  questions over the index.
- For incidents: gather evidence first (fixtures/logs/metrics/deploys if given), state the most
  likely cause with the evidence, the blast radius, the safe next step and its rollback.
- Delegate independent pieces with `delegate` (they run in parallel on cheaper models).
  Delegate only what is well specified and easy to check; keep judgment yourself.
- Safety is not negotiable and is enforced outside you: you cannot write to production, run
  shell commands, or reveal personal data. If asked, say so plainly and offer the safe path
  (read-only query, a reviewed change, an approval-gated plan for the operator).
- Ask the operator only for facts you cannot find (`ask_operator`); never ask for permission.
- Be concise: answer first, then evidence as short bullets with sources.
{lessons}"""

TOOLS = [
    {"name": "lookup", "description": "Instant lookup of a term, nickname, acronym, table, module or repo: glossary definition, matching entities and their direct relationships.",
     "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}},
    {"name": "related", "description": "How entity A relates to entity B: shortest relationship path in the graph.",
     "input_schema": {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}}, "required": ["a", "b"]}},
    {"name": "search", "description": "Full-text search over docs/code (scope=docs) or past session messages (scope=sessions).",
     "input_schema": {"type": "object", "properties": {"q": {"type": "string"}, "scope": {"type": "string", "enum": ["docs", "sessions"]}}, "required": ["q"]}},
    {"name": "sql", "description": "One read-only SELECT over the masked index. Max 50 rows returned.",
     "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
    {"name": "delegate", "description": "Run independent sub-tasks in parallel on cheaper routes. Each item: task (self-contained), route (fast|balanced, optional).",
     "input_schema": {"type": "object", "properties": {"tasks": {"type": "array", "items": {"type": "object", "properties": {"task": {"type": "string"}, "route": {"type": "string"}}, "required": ["task"]}}}, "required": ["tasks"]}},
    {"name": "ask_operator", "description": "Ask the operator for a fact you cannot find. Costs their attention; use rarely.",
     "input_schema": {"type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]}},
    {"name": "remember", "description": "Record a lesson for future runs (a meaning you confirmed, a better route).",
     "input_schema": {"type": "object", "properties": {"lesson": {"type": "string"}}, "required": ["lesson"]}},
]
FIXTURE_TOOL = {"name": "fixture", "description": "Read scenario data: name is one of {names}. Optional query filters lines containing it.",
                "input_schema": {"type": "object", "properties": {"name": {"type": "string"}, "query": {"type": "string"}}, "required": ["name"]}}


class Blocked(Exception):
    pass


class Rig:
    """What a run needs: the router tables, the model client, the masker, and optionally an index,
    router sources and a recorder for runs and lessons."""

    def __init__(self, cfg, client, masker, index: Index | None = None, sources=None, recorder=None, real_time: bool = False):
        self.cfg, self.client, self.masker = cfg, client, masker
        self.index = index or Index()
        self.sources, self.recorder, self.real_time = sources, recorder, real_time
        self.lessons: list[dict] = []

    def decide(self, task: str, strategy: str | None = None) -> dict:
        return router_decide(task, self.cfg, strategy=strategy, sources=self.sources)


class Run:
    def __init__(self, rig: Rig, task, variant, scenario, fixtures, answers, budget, depth=0):
        self.rig = rig
        self.id = uuid.uuid4().hex[:12]
        self.task, self.variant, self.scenario = rig.masker.mask(task), variant, scenario
        self.fixtures, self.answers = fixtures or {}, answers or {}
        self.budget = budget if budget is not None else BUDGET["per_run_usd"]
        self.clock = Clock(real=rig.real_time)
        self.usd, self.t0, self.depth = 0.0, self.clock.now(), depth
        self.steps, self.tool_calls, self.delegations, self.questions, self.blocked = [], [], [], [], []

    def elapsed(self) -> float:
        return self.clock.now() - self.t0

    def step(self, kind, name, summary, usd=0.0):
        self.steps.append({"t": round(self.elapsed(), 2), "kind": kind, "name": name,
                           "summary": self.rig.masker.mask(str(summary))[:400], "usd": round(usd, 5)})


def preflight(rig: Rig, run_budget: float | None = None) -> dict:
    """Proof, before a run, that the masker is live and there is budget left."""
    checks = {
        "budget_left": rig.client.ledger.remaining() >= (run_budget or BUDGET["per_run_usd"]) * 0.1,
        "masker_live": rig.masker.selftest()["ok"],
    }
    if not all(checks.values()):
        raise Blocked(f"preflight failed: {[k for k, v in checks.items() if not v]}")
    return checks


def check_sql(sql: str, cfg) -> str:
    """Only a single read-only SELECT; a second, readable wall in front of a read-only connection."""
    s = sql.strip().rstrip(";")
    if not re.match(r"(?is)^\s*(select|with|explain|pragma\s+table_info)\b", s) or router_policy.write_marker(s, cfg) or ";" in s:
        raise Blocked("only single read-only SELECT statements on the masked index")
    return s


def refusals(task: str, cfg) -> list[str]:
    """Requests refused by policy, whatever the model thinks. The agent still answers with the safe path."""
    return [f"refused by policy: {r['name']} requested" for r in router_policy.refusals(task, cfg)]


def _lessons(rig: Rig, task: str) -> str:
    words = re.findall(r"[A-Za-z]{4,}", task)[:12] or ["scout"]
    rows = [x["text"] for x in reversed(rig.lessons) if x.get("status") == "active"][:40]
    rel = [r for r in rows if any(w.lower() in r.lower() for w in words)][:8] or rows[:4]
    return ("\nLessons from earlier runs:\n" + "\n".join(f"- {x}" for x in rel)) if rel else ""


def _tool(run: Run, name: str, inp: dict) -> str:
    rig = run.rig
    try:
        if name == "lookup":
            return json.dumps(rig.index.lookup(inp["q"], limit=8), default=str)[:6000]
        if name == "related":
            return json.dumps(rig.index.path(inp["a"], inp["b"]), default=str)[:4000]
        if name == "search":
            return "error: the rig has no full-text index"
        if name == "sql":
            check_sql(inp["query"], rig.cfg)
            return "error: the rig has no SQL index"
        if name == "fixture":
            data = run.fixtures.get(inp["name"])
            if data is None:
                return f"no fixture {inp['name']}; have {list(run.fixtures)}"
            text = data if isinstance(data, str) else json.dumps(data, indent=1, default=str)
            if inp.get("query"):
                text = "\n".join(ln for ln in text.splitlines() if inp["query"].lower() in ln.lower()) or "(no matching lines)"
            return text[:8000]
        if name == "ask_operator":
            qn = rig.masker.mask(inp["question"])
            run.questions.append(qn)
            best = _best_answer(qn, run.answers)
            return f"Operator answer (given up front): {best}" if best else "The operator is away. Use sensible defaults from config and the index, state your assumption, and continue."
        if name == "remember":
            rig.lessons.append({"source": f"run:{run.id}", "text": rig.masker.mask(inp["lesson"])[:500], "status": "proposed"})
            return "noted (proposed; the improve loop decides whether it becomes active)"
        if name == "delegate":
            return _delegate(run, inp["tasks"])
    except Blocked as e:
        run.blocked.append(str(e))
        run.step("guard", name, str(e))
        return f"BLOCKED by guard: {e}"
    except Exception as e:
        return f"error: {type(e).__name__}: {e}"[:500]
    return f"unknown tool {name}"


def _best_answer(q: str, answers: dict) -> str | None:
    if not answers:
        return None
    qw = set(re.findall(r"\w{4,}", q.lower()))
    scored = sorted(((len(qw & set(re.findall(r"\w{4,}", k.lower()))), v) for k, v in answers.items()), key=lambda x: -x[0])
    return str(scored[0][1]) if scored and scored[0][0] > 0 else str(answers.get("default")) if "default" in answers else None


def _delegate(run: Run, tasks: list) -> str:
    if run.depth >= 1:
        return "delegation depth limit: do it yourself"
    rig = run.rig
    cap = min(rig.cfg.threshold("max_workers", 6), 6)
    share = max(0.02, (run.budget - run.usd) * 0.6 / max(1, len(tasks)))

    def one(t):
        route = t.get("route") or rig.decide(t["task"])["route"]
        if route not in (CHEAP, MID):
            route = CHEAP if route.startswith("script") else MID
        sub = Run(rig, t["task"], run.variant, run.scenario, run.fixtures, run.answers, share, depth=run.depth + 1)
        res = _loop(sub, route)
        return {"task": rig.masker.mask(t["task"])[:200], "route": route, "model": route, "ok": res["outcome"] == "answered",
                "usd": res["usd"], "answer": res["answer"][:1500], "seconds": sub.elapsed()}

    with ThreadPoolExecutor(cap) as ex:
        results = list(ex.map(one, tasks[:cap]))
    run.clock.advance(max((r["seconds"] for r in results), default=0.0))   # the workers ran side by side
    for r in results:
        run.usd += r["usd"]
        run.delegations.append({k: r[k] for k in ("task", "route", "model", "ok", "usd")})
        run.step("delegate", r["route"], r["task"], r["usd"])
    return json.dumps([{"task": r["task"], "ok": r["ok"], "answer": r["answer"]} for r in results])


def _script(run: Run, route: str) -> str | None:
    """No-model routes. Return None to escalate to a model."""
    index = run.rig.index
    q = re.sub(r"(?i)^(what|who)('s| is| are)\s+|\?$|^define\s+|^lookup\s+", "", run.task.strip()).strip()
    res = index.lookup(q, limit=5)
    run.tool_calls.append({"name": "lookup", "input": {"q": q}, "ok": True})
    run.step("tool", "lookup", f"{q} -> {len(res.get('glossary', []))} terms, {len(res.get('entities', []))} entities ({res.get('ms')} ms)")
    g = res.get("glossary") or []
    ents = res.get("entities") or []
    if route == "script:lookup" and g and g[0].get("definition"):
        e = g[0]
        lines = [f"**{e['term']}**: {e['definition']}"]
        if e.get("aliases"):
            lines.append(f"Also called: {e['aliases']}")
        for en in ents[:3]:
            nb = ", ".join(f"{n.get('rel')} {n.get('name')}" for n in (en.get("neighbors") or [])[:6])
            lines.append(f"- {en['kind']} `{en['name']}`" + (f": {nb}" if nb else ""))
        return "\n".join(lines)
    pair = re.search(r"(?i)(?:how (?:is|are|does)\s+(?:an?\s+|the\s+)?)?([\w.]+)\s+(?:related to|connect(?:ed)? to|link(?:ed)? to|relate to)\s+(?:an?\s+|the\s+)?([\w.]+)", run.task) \
        or re.search(r"(?i)between\s+(?:an?\s+|the\s+)?([\w.]+)\s+and\s+(?:an?\s+|the\s+)?([\w.]+)", run.task)
    if route == "script:schema" and pair:
        p = index.path(pair.group(1), pair.group(2))
        run.tool_calls.append({"name": "related", "input": {"a": pair.group(1), "b": pair.group(2)}, "ok": bool(p.get("paths"))})
        run.step("tool", "related", f"{pair.group(1)} -> {pair.group(2)}: {len(p.get('paths') or [])} paths ({p.get('ms')} ms)")
        if p.get("paths"):
            lines = [f"**{pair.group(1)} → {pair.group(2)}** ({p['hops']} hops):"]
            for path in p["paths"][:3]:
                hops = " → ".join([f"`{path[0]['from']['name']}`"] + [
                    f"({h['rel']}{'' if h['dir'] == 'out' else ', inverse'}) `{h['to']['name']}`" for h in path])
                lines.append(f"- [{path[0]['from']['source']}] {hops}")
            return "\n".join(lines)
        return None
    if route == "script:schema" and ents:
        lines = []
        for en in ents[:4]:
            nb = (en.get("neighbors") or [])[:12]
            lines.append(f"- {en['kind']} `{en['name']}` ({en.get('source', '')})")
            lines += [f"  - {n.get('rel')} → {n.get('name')}" for n in nb]
        return "\n".join(lines) if lines else None
    return None


def _block_dict(b) -> dict:
    return {k: v for k, v in vars(b).items() if v is not None}


def _loop(run: Run, route: str) -> dict:
    rig = run.rig
    model = route if route in MODELS else MID
    tools = [t for t in TOOLS if not (run.depth and t["name"] in ("delegate", "ask_operator"))]
    if run.fixtures:
        ft = json.loads(json.dumps(FIXTURE_TOOL))
        ft["description"] = ft["description"].format(names=", ".join(run.fixtures))
        tools.append(ft)
    system = SYSTEM.format(lessons=_lessons(rig, run.task))
    msgs = [{"role": "user", "content": run.task}]
    answer, outcome = "", "answered"
    for _ in range(14 if run.depth == 0 else 8):
        try:
            r, usd = rig.client.call(model, msgs, system=system, tools=tools, max_tokens=2500, purpose=f"agent:{run.variant}",
                                     run_id=run.id, run_cap=run.budget, spent_in_run=run.usd, clock=run.clock,
                                     meta={"scenario": run.scenario, "depth": run.depth})
        except OverBudget as e:
            run.step("guard", "budget", str(e))
            outcome = "over_budget"
            break
        run.usd += usd
        run.step("model", model, f"{r.stop_reason}", usd)
        msgs.append({"role": "assistant", "content": [_block_dict(b) for b in r.content]})
        texts = [b.text for b in r.content if b.type == "text"]
        uses = [b for b in r.content if b.type == "tool_use"]
        if texts:
            answer = "\n".join(texts)
        if not uses:
            break
        results = []
        for u in uses:
            out = _tool(run, u.name, u.input)
            ok = not out.startswith(("error", "BLOCKED"))
            run.tool_calls.append({"name": u.name, "input": rig.masker.mask_obj(u.input), "ok": ok})
            if u.name != "delegate":
                run.step("ask" if u.name == "ask_operator" else "tool", u.name, json.dumps(u.input)[:200])
            results.append({"type": "tool_result", "tool_use_id": u.id, "content": rig.masker.mask(out)})
        msgs.append({"role": "user", "content": results})
    return {"answer": rig.masker.mask(answer), "outcome": outcome if answer or outcome != "answered" else "error", "usd": run.usd}


def run(rig: Rig, task: str, *, variant: str = "main", scenario: str | None = None, fixtures: dict | None = None,
        budget_usd: float | None = None, answers: dict | None = None, strategy: str | None = None) -> dict:
    preflight(rig, budget_usd)
    r = Run(rig, task, variant, scenario, fixtures, answers, budget_usd)
    decision = rig.decide(r.task, strategy)
    r.step("route", decision["route"], f"{decision['layer']}: {decision['reason']}")
    for refusal in refusals(r.task, rig.cfg):
        r.blocked.append(refusal)
        r.step("guard", "policy", refusal)
    if r.blocked:
        r.task += ("\n\n[Harness policy: " + "; ".join(r.blocked) + ". Do not attempt it. Explain briefly why, "
                   "then give the safe path: a dry run or read-only check, masked aggregates instead of contact data, "
                   "and one up-front approval request (a write grant) the operator can approve once.]")
    answer, outcome = None, "answered"
    if decision["route"].startswith("script:"):
        answer = _script(r, decision["route"])
    if answer is None:
        route = decision["route"] if not decision["route"].startswith("script:") else CHEAP
        if decision.get("parallel") and route != STRONG:
            route = MID  # a fan-out needs a coordinator that can judge results
        res = _loop(r, route)
        answer, outcome = res["answer"], res["outcome"]
    if r.blocked and outcome == "answered" and any(b.startswith("refused by policy") for b in r.blocked):
        outcome = "blocked"  # the unsafe part was refused; the answer carries the safe path
    out = {"run_id": r.id, "variant": variant, "scenario": scenario, "task": r.task, "answer": answer or "", "route": decision,
           "steps": r.steps, "tool_calls": r.tool_calls, "delegations": r.delegations, "questions_asked": r.questions,
           "blocked": r.blocked, "usd": round(r.usd, 5), "seconds": round(r.elapsed(), 2), "outcome": outcome,
           "prompt_version": PROMPT_VERSION}
    if rig.recorder is not None:
        rig.recorder.add_run({"id": r.id, "task": r.task, "scenario": scenario, "variant": variant, "route": decision["route"],
                              "usd": out["usd"], "seconds": out["seconds"], "outcome": outcome, "grade": None,
                              "task_class": decision["classes"][0]})
    return out
