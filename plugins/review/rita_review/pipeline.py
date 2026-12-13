"""The review pipeline: lenses, synthesis and follow-ups, verification, classification, receipt.

    run_review(ReviewInput(...), model=..., registry=..., signer=...) -> ReviewOutcome

Four outcomes, never fewer: a clean verdict, a blocking verdict, nothing to review, and "did not
finish". Only the first two produce a receipt. An incomplete run is not a clean run and signs
nothing: absence is the signal for a review that did not run.
"""

from __future__ import annotations

import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from typing import Callable

from . import classify as classify_mod
from . import exitcodes, precision, receipt as receipt_mod, signer as signer_mod, stages
from .canonical import canonical, sha256_hex
from .lens import IsolationError, RunContext, run_lens
from .model import Model
from .registry import Registry, RegistryError

LAYER0 = ("layer0.structure", "layer0.static", "layer0.facts")
_SHA = re.compile(r"^[0-9a-f]{64}$")


@dataclass
class ReviewInput:
    diff: str  # the exact unified diff under review; its UTF-8 bytes are what the receipt binds
    head_sha: str
    base_sha: str = ""
    repo: str = ""
    pr: int | None = None
    tier: str = "quick"
    lenses: list[str] | None = None  # an explicit lens set instead of the tier's
    author_session: str = ""  # the session that wrote the change; no reviewer request may use it
    offered_session: str | None = None  # a session a caller proposes the reviewer run in
    levers: str | None = None  # precision levers: default | all | none | a comma list
    profile: str | None = None  # blocking profile: severity | any-unrefuted
    style_blocking: bool = True
    anchor: str = "line"  # line | verified
    linters_ran: frozenset[str] = frozenset()
    run_timeout_s: int | None = None
    digest_md: str | None = None  # layer 0 output, when a caller has one
    static_md: str | None = None
    parent: str | None = None  # digest of the previous verdict receipt for this subject
    related_dirs: tuple[str, ...] = ()
    checkout: str | None = None
    cost_baseline_tokens: int = 0


@dataclass
class ReviewOutcome:
    exit_code: int
    summary: dict
    receipt: dict | None = None
    error: str = ""

    @property
    def verdict(self) -> str | None:
        return self.receipt["body"]["verdict"] if self.receipt else None


@dataclass
class Hooks:
    """Seams for tests and for the core: clocks and the session factory."""

    now: Callable[[], str] = receipt_mod.now_utc
    monotonic: Callable[[], float] = time.monotonic
    session_factory: Callable[[], str] | None = None
    read_line: Callable[[str, int], str | None] | None = None
    extra: dict = field(default_factory=dict)


def required_run_timeout(registry: Registry, lens_ids: list[str], tier_rounds: bool, tier_verify: bool, samples: int | None = None) -> int:
    """The smallest run timeout the explicit per-stage caps fit in: lenses run one after another."""
    total = sum(registry.lens(x).timeout_s * (samples or registry.lens(x).samples) for x in lens_ids)
    if tier_rounds:
        total += registry.synthesizer.timeout_s
    if tier_verify:
        total += registry.verifier.timeout_s + registry.verifier.timeout_per_finding_s * registry.verifier.batch
    return total


def _bad(message: str, summary: dict | None = None) -> ReviewOutcome:
    return ReviewOutcome(exitcodes.BAD_REQUEST, summary or {}, None, message)


def _item(f: dict, outcome: str) -> dict:
    return {"id": f["id"], "hash": receipt_mod.finding_hash(f), "severity": str(f.get("severity", "")), "file": str(f.get("file", "")), "line": f["line"] if type(f.get("line")) is int else 0, "outcome": outcome}


def run_review(inp: ReviewInput, *, model: Model, registry: Registry, signer: signer_mod.Signer, hooks: Hooks | None = None) -> ReviewOutcome:
    hooks = hooks or Hooks()
    if not re.fullmatch(r"[0-9a-f]{7,64}", inp.head_sha or ""):
        return _bad("head_sha must be a commit id (7 to 64 lowercase hex characters); a branch name is not a subject")
    if inp.parent is not None and not _SHA.match(inp.parent):
        return _bad("parent must be the sha256 digest of a receipt")
    if inp.anchor not in ("line", "verified"):
        return _bad("anchor must be line or verified")
    profile = inp.profile or registry.profile
    if profile not in ("severity", "any-unrefuted"):
        return _bad(f"unknown blocking profile {profile!r}")
    try:
        levers = precision.parse_levers(inp.levers) if inp.levers is not None else frozenset(registry.levers)
        tier = registry.tier(inp.tier)
        lenses = registry.select(inp.tier, inp.lenses)
    except (RegistryError, ValueError) as e:
        return _bad(str(e))
    if inp.offered_session is not None and inp.offered_session == inp.author_session:
        # Refused before anything runs: isolation is the requirement, not a preference.
        return _bad("the reviewer was offered the author's own session; a review must run in a fresh context")
    lens_ids = [x.id for x in lenses]
    diff_sha = sha256_hex(inp.diff)
    summary: dict = {
        "base": inp.base_sha, "head": inp.head_sha, "diff_sha256": diff_sha, "tier": tier.name, "lenses": lens_ids, "engine": model.engine,
        "complete": False, "incomplete_reasons": [], "stages": [], "findings": [], "invalid_findings": [], "blocking": [], "advisory": [],
        "followup_tickets": [], "merges": [], "rejected": [], "disputed": [], "unverified": [], "duplicates": [], "unanswered_followups": [],
        "rejected_followups": [], "residual_risk": None, "precision_metrics": {}, "verdict": None,
    }  # fmt: skip
    if not re.search(r"^(diff --git |--- |\+\+\+ )", inp.diff, re.M):
        summary["incomplete_reasons"].append("the diff is empty")
        return ReviewOutcome(exitcodes.NOTHING_TO_REVIEW, summary)
    needed = required_run_timeout(registry, lens_ids, tier.rounds, tier.verify, tier.samples)
    summary["required_run_timeout_s"] = needed
    if inp.run_timeout_s is not None and inp.run_timeout_s < needed:
        summary["incomplete_reasons"].append(f"the per-stage caps need {needed} s; the run timeout is {inp.run_timeout_s} s")
        return ReviewOutcome(exitcodes.TIMEOUTS_DO_NOT_FIT, summary)

    started = hooks.monotonic()
    workdir = tempfile.mkdtemp(prefix="rita-review-")
    ctx = RunContext(
        diff=inp.diff, workdir=workdir, author_session=inp.author_session, changed_files=sorted(precision.diff_files(inp.diff)),
        digest_md=inp.digest_md, static_md=inp.static_md, related_dirs=inp.related_dirs, checkout=inp.checkout,
        cost_baseline_tokens=inp.cost_baseline_tokens,
        remaining_s=(lambda: None) if inp.run_timeout_s is None else (lambda: inp.run_timeout_s - (hooks.monotonic() - started)),
    )  # fmt: skip
    if hooks.session_factory is not None:
        ctx.session_factory = hooks.session_factory
    reasons: list[str] = summary["incomplete_reasons"]
    try:
        # Layer 0. The analysers are not part of this port: each is recorded as skipped, which is
        # not "ran clean". A caller that has a digest or static report hands it in.
        provided = {"layer0.structure": inp.digest_md, "layer0.static": inp.static_md}
        for name in LAYER0:
            given = provided.get(name) is not None
            summary["stages"].append({"stage": name, "state": "provided" if given else "skipped", "reason": "" if given else "no analyser is bundled; none was handed in"})

        # Layer 1: round 1 lenses.
        results: list[dict] = []
        counters: dict[str, int] = {}
        for lens in lenses:
            result = run_lens(model, lens, ctx, round=1, start=1, samples=tier.samples)
            counters[lens.id] = 1 + len(result["findings"])
            results.append(result)
        # Layer 2: synthesis and round 2 follow-ups.
        if tier.rounds:
            synth = stages.synthesize(model, registry, ctx, [f for r in results for f in r["findings"]], results)
            summary["stages"].append({"stage": "synthesizer", "state": synth["state"], "reason": synth["reason"]})
            summary["rejected_followups"] = synth["rejected_followups"]
            if synth["state"] != "ran":
                reasons.append(synth["reason"])
            else:
                summary["residual_risk"] = synth["output"]["residual_risk"]
                summary["synthesis"] = {k: synth["output"].get(k) for k in ("combinations", "gaps", "stop", "rationale")}
                followups, unanswered = stages.run_followups(model, registry, ctx, synth["followups"], counters)
                results += followups
                summary["unanswered_followups"] = unanswered
                reasons += [f"follow-up to {u['lens']} was not answered: {u['reason']}" for u in unanswered]
        else:
            summary["stages"].append({"stage": "synthesizer", "state": "skipped", "reason": f"tier {tier.name} runs no synthesis round"})
        models: dict[str, str] = {}
        for r in results:
            summary["stages"].append({"stage": f"lens:{r['lens']}:r{r['round']}", "state": r["state"], "reason": r["reason"], "findings": len(r["findings"]), "samples": r["samples"]})
            summary["invalid_findings"] += r["invalid_findings"]
            if r.get("model"):
                models[r["lens"]] = r["model"]
            if r["round"] == 1 and r["exit"] != 0:
                # Exit 3 (malformed findings) counts too: an unreadable finding may be a real defect.
                reasons.append(f"lens {r['lens']} {r['state']}: {r['reason']}")
        raw = [f for r in results for f in r["findings"]]
        summary["findings"] = raw
        merged, summary["merges"] = precision.merge_sources(raw)

        # Layer 3: verification, then the deterministic rules.
        if tier.verify:
            batches, records = stages.verify(model, registry, ctx, merged)
            summary["stages"] += records
            reasons += [f"verifier batch {r['stage'].split(':')[1]} did not run: {r['reason']}" for r in records if r["state"] != "ran"]
            verdicts = classify_mod.accepted_verdicts(batches)
        else:
            summary["stages"].append({"stage": "verify", "state": "skipped", "reason": f"tier {tier.name} runs no verifier"})
            verdicts = {}
        classes = classify_mod.classify(merged, verdicts)
        keep, advisory, duplicates = precision.gate(
            classes["blocking"], inp.diff, levers, style_blocking=inp.style_blocking, linters_ran=inp.linters_ran,
            anchor=inp.anchor, read_line=hooks.read_line, severity_gates=profile == "severity",
        )  # fmt: skip
        if profile == "severity":
            # Blocking is critical or important after every rule above; anything else that survived is advice.
            advisory += [dict(f, demoted_by=["severity"]) for f in keep if f.get("severity") not in precision.BLOCKING_SEVERITIES]
            keep = [f for f in keep if f.get("severity") in precision.BLOCKING_SEVERITIES]
        summary.update(
            blocking=keep, advisory=advisory, rejected=classes["rejected"], unverified=classes["unverified"],
            duplicates=classes["duplicates"] + duplicates,
            followup_tickets=[f for f in advisory if precision.FOLLOWUP in f.get("demoted_by", [])],
            precision_metrics={"levers": sorted(levers), "profile": profile, "candidates": len(classes["blocking"]), "blocking": len(keep), "demoted": len(advisory)},
        )  # fmt: skip
        if inp.run_timeout_s is not None and hooks.monotonic() - started > inp.run_timeout_s:
            reasons.append(f"the run exceeded its timeout of {inp.run_timeout_s} s")
    except IsolationError as e:
        return _bad(str(e), summary)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    if reasons:
        return ReviewOutcome(exitcodes.INCOMPLETE, summary, None, "; ".join(reasons))
    verdict = "blocking" if summary["blocking"] else "clean"
    items = (
        [_item(f, "unverified" if f.get("verdict") == "unverified" else "confirmed") for f in summary["blocking"]]
        + [_item(f, "advisory") for f in summary["advisory"]]
        + [_item(f, "refuted") for f in summary["rejected"]]
        + [_item(f, "duplicate") for f in summary["duplicates"]]
    )
    counts = {k: len(summary[k]) for k in ("blocking", "advisory", "rejected", "unverified", "duplicates")}
    counts["invalid"] = len(summary["invalid_findings"])
    prompts = {x.id: _file_sha(x.prompt_file) for x in lenses}
    prompts.update(synthesizer=_file_sha(registry.synthesizer.prompt_file), verifier=_file_sha(registry.verifier.prompt_file))
    try:
        public = signer.public_key()
        body = receipt_mod.build_body(
            head_sha=inp.head_sha, base_sha=inp.base_sha, repo=inp.repo, pr=inp.pr, diff_sha256=diff_sha, lenses=lens_ids, tier=tier.name,
            verdict=verdict, counts=counts, items=sorted(items, key=lambda i: i["id"]), key_id=signer_mod.key_id(public), issued_at=hooks.now(),
            engine=model.engine, models=models, isolated=all(x.mode == "isolated" for x in lenses),
            inputs={"lenses.toml": registry.sha256, "prompts": sha256_hex(canonical(prompts))}, parent=inp.parent,
        )  # fmt: skip
        sealed = receipt_mod.seal(body, signer)
    except (signer_mod.SignerError, receipt_mod.ReceiptError) as e:
        # A verdict nobody can vouch for is not a verdict.
        summary["incomplete_reasons"].append(f"the receipt could not be signed: {e}")
        return ReviewOutcome(exitcodes.INCOMPLETE, summary, None, summary["incomplete_reasons"][-1])
    summary.update(complete=True, verdict=verdict, receipt_digest=sealed["digest"])
    return ReviewOutcome(exitcodes.BLOCKING if verdict == "blocking" else exitcodes.CLEAN, summary, sealed)


def _file_sha(path: str) -> str:
    try:
        with open(path, "rb") as fh:
            return sha256_hex(fh.read())
    except OSError:
        return ""
