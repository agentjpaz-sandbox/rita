"""The lens registry (lenses.toml) as validated data. A lens that is not registered is refused."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from typing import Any

from .canonical import sha256_hex

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_PATH = os.path.join(PLUGIN_DIR, "lenses.toml")
KINDS = ("judgment", "general")
MODES = ("isolated", "session")
PROFILES = ("severity", "any-unrefuted")
_ID = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_LENS_KEYS = {"kind", "mode", "rounds", "followup_targets", "timeout_s", "samples", "max_turns", "stall_s", "bash", "bash_if", "prompt"}
_TIER_KEYS = {"lenses", "rounds", "verify", "samples"}
_TOP_KEYS = {"defaults", "stages", "blocking", "tiers", "lenses"}
# Subcommands that can write a file through an option (--output) are never allowed prefixes.
_BASH_REFUSED = ("git log", "git show", "git diff", "git format-patch", "git archive", "git bundle")


class RegistryError(ValueError):
    """lenses.toml is wrong. The message names the key."""


@dataclass(frozen=True)
class Lens:
    id: str
    kind: str
    mode: str
    rounds: tuple[int, ...]
    followup_targets: tuple[str, ...]
    timeout_s: int
    samples: int
    max_turns: int
    stall_s: int
    bash: tuple[str, ...]
    bash_if: tuple[tuple[str, tuple[str, ...]], ...]
    prompt_file: str


@dataclass(frozen=True)
class Stage:
    prompt_file: str
    kind: str
    timeout_s: int
    batch: int = 1
    timeout_per_finding_s: int = 0
    max_turns: int = 4


@dataclass(frozen=True)
class Tier:
    name: str
    lenses: tuple[str, ...]
    rounds: bool
    verify: bool
    samples: int | None = None


@dataclass(frozen=True)
class Registry:
    lenses: dict[str, Lens]
    synthesizer: Stage
    verifier: Stage
    tiers: dict[str, Tier]
    profile: str
    levers: tuple[str, ...]
    sha256: str = ""
    path: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def lens(self, lens_id: str) -> Lens:
        if lens_id not in self.lenses:
            raise RegistryError(f"lens {lens_id!r} is not registered; registered: {', '.join(sorted(self.lenses))}")
        return self.lenses[lens_id]

    def tier(self, name: str) -> Tier:
        if name not in self.tiers:
            raise RegistryError(f"tier {name!r} is not defined; defined: {', '.join(sorted(self.tiers))}")
        return self.tiers[name]

    def select(self, tier: str, lenses: list[str] | None = None) -> list[Lens]:
        """The lenses of a run, in registry order: an explicit list (each registered), else the tier's."""
        wanted = list(lenses) if lenses else list(self.tier(tier).lenses)
        if not wanted:
            raise RegistryError("no lens selected")
        chosen = {self.lens(x).id for x in wanted}
        return [lens for lens in self.lenses.values() if lens.id in chosen and 1 in lens.rounds]

    def followup_ids(self, ran: list[str]) -> list[str]:
        """The enum for the synthesizer's `followups[].lens`: targets of the lenses that ran, able to run in round 2."""
        out: list[str] = []
        for lens_id in ran:
            for target in self.lens(lens_id).followup_targets:
                if target not in out and 2 in self.lenses[target].rounds:
                    out.append(target)
        return out


def _int(value: Any, key: str, minimum: int = 1) -> int:
    if type(value) is not int or value < minimum:
        raise RegistryError(f"{key} must be an integer >= {minimum}")
    return value


def _strings(value: Any, key: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(x, str) and x for x in value):
        raise RegistryError(f"{key} must be a list of non-empty strings")
    return tuple(value)


def _bash(value: Any, key: str) -> tuple[str, ...]:
    prefixes = _strings(value, key)
    for prefix in prefixes:
        folded = " ".join(prefix.split())
        if any(folded == bad or folded.startswith(bad + " ") for bad in _BASH_REFUSED):
            raise RegistryError(f"{key}: {prefix!r} can write a file through --output and is never an allowed prefix")
        if re.search(r"[;&|`$<>\n]", prefix):
            raise RegistryError(f"{key}: {prefix!r} contains a shell metacharacter")
    return prefixes


def _prompt(name: Any, key: str, base: str) -> str:
    if not isinstance(name, str) or not _ID.match(name):
        raise RegistryError(f"{key} must be a prompt id (lowercase letters, digits, dashes)")
    return os.path.join(base, "lenses", name + ".md")


def _stage(raw: Any, name: str, base: str) -> Stage:
    if not isinstance(raw, dict):
        raise RegistryError(f"stages.{name} is required")
    unknown = set(raw) - {"prompt", "kind", "timeout_s", "batch", "timeout_per_finding_s", "max_turns"}
    if unknown:
        raise RegistryError(f"stages.{name}: unknown key {sorted(unknown)[0]!r}")
    if raw.get("kind") not in KINDS:
        raise RegistryError(f"stages.{name}.kind must be one of {KINDS}")
    return Stage(
        prompt_file=_prompt(raw.get("prompt", name), f"stages.{name}.prompt", base),
        kind=raw["kind"],
        timeout_s=_int(raw.get("timeout_s"), f"stages.{name}.timeout_s"),
        batch=_int(raw.get("batch", 1), f"stages.{name}.batch"),
        timeout_per_finding_s=_int(raw.get("timeout_per_finding_s", 0), f"stages.{name}.timeout_per_finding_s", 0),
        max_turns=_int(raw.get("max_turns", 4), f"stages.{name}.max_turns"),
    )


def parse(raw: dict, *, base: str = PLUGIN_DIR, check_prompts: bool = True, sha256: str = "", path: str = "") -> Registry:
    from . import precision  # late: precision has no dependency on the registry

    if not isinstance(raw, dict):
        raise RegistryError("registry is not a table")
    unknown = set(raw) - _TOP_KEYS
    if unknown:
        raise RegistryError(f"unknown top-level key {sorted(unknown)[0]!r}")
    defaults = raw.get("defaults", {})
    unknown = set(defaults) - (_LENS_KEYS - {"prompt", "kind", "timeout_s"})
    if unknown:
        raise RegistryError(f"defaults: unknown key {sorted(unknown)[0]!r} (kind and timeout_s are per lens)")
    table = raw.get("lenses")
    if not isinstance(table, dict) or not table:
        raise RegistryError("lenses: at least one lens is required")
    lenses: dict[str, Lens] = {}
    for lens_id, spec in table.items():
        key = f"lenses.{lens_id}"
        if not _ID.match(lens_id):
            raise RegistryError(f"{key}: a lens id is lowercase letters, digits and dashes")
        if not isinstance(spec, dict):
            raise RegistryError(f"{key} must be a table")
        unknown = set(spec) - _LENS_KEYS
        if unknown:
            raise RegistryError(f"{key}: unknown key {sorted(unknown)[0]!r}")
        merged = {**defaults, **spec}
        if "timeout_s" not in spec:
            raise RegistryError(f"{key}.timeout_s is required")
        if merged.get("kind") not in KINDS:
            raise RegistryError(f"{key}.kind must be one of {KINDS}")
        if merged.get("mode", "isolated") not in MODES:
            raise RegistryError(f"{key}.mode must be one of {MODES}")
        rounds = merged.get("rounds", [1, 2])
        if not isinstance(rounds, list) or not rounds or any(r not in (1, 2) for r in rounds):
            raise RegistryError(f"{key}.rounds must be a non-empty list drawn from 1 and 2")
        bash_if = merged.get("bash_if", {})
        if not isinstance(bash_if, dict):
            raise RegistryError(f"{key}.bash_if must be a table of file name to prefixes")
        lenses[lens_id] = Lens(
            id=lens_id,
            kind=merged["kind"],
            mode=merged.get("mode", "isolated"),
            rounds=tuple(sorted(set(rounds))),
            followup_targets=_strings(merged.get("followup_targets", []), f"{key}.followup_targets"),
            timeout_s=_int(merged["timeout_s"], f"{key}.timeout_s"),
            samples=_int(merged.get("samples", 1), f"{key}.samples"),
            max_turns=_int(merged.get("max_turns", 4), f"{key}.max_turns"),
            stall_s=_int(merged.get("stall_s", 300), f"{key}.stall_s"),
            bash=_bash(merged.get("bash", []), f"{key}.bash"),
            bash_if=tuple((name, _bash(v, f"{key}.bash_if.{name}")) for name, v in sorted(bash_if.items())),
            prompt_file=_prompt(merged.get("prompt", lens_id), f"{key}.prompt", base),
        )
    for lens in lenses.values():
        for target in lens.followup_targets:
            if target not in lenses:
                raise RegistryError(f"lenses.{lens.id}.followup_targets names {target!r}, which is not registered")
    stages = raw.get("stages", {})
    synthesizer, verifier = _stage(stages.get("synthesizer"), "synthesizer", base), _stage(stages.get("verifier"), "verifier", base)
    tiers: dict[str, Tier] = {}
    for name, spec in (raw.get("tiers") or {}).items():
        key = f"tiers.{name}"
        unknown = set(spec) - _TIER_KEYS
        if unknown:
            raise RegistryError(f"{key}: unknown key {sorted(unknown)[0]!r}")
        ids = _strings(spec.get("lenses", []), f"{key}.lenses")
        if ids == ("*",):
            ids = tuple(lenses)
        for lens_id in ids:
            if lens_id not in lenses:
                raise RegistryError(f"{key}.lenses names {lens_id!r}, which is not registered")
        if not ids:
            raise RegistryError(f"{key}.lenses is empty")
        for flag in ("rounds", "verify"):
            if not isinstance(spec.get(flag, True), bool):
                raise RegistryError(f"{key}.{flag} must be true or false")
        samples = spec.get("samples")
        tiers[name] = Tier(name, ids, spec.get("rounds", True), spec.get("verify", True), None if samples is None else _int(samples, f"{key}.samples"))
    if not tiers:
        raise RegistryError("tiers: at least one tier is required")
    blocking = raw.get("blocking", {})
    profile = blocking.get("profile", "severity")
    if profile not in PROFILES:
        raise RegistryError(f"blocking.profile must be one of {PROFILES}")
    try:
        levers = tuple(sorted(precision.parse_levers(",".join(_strings(blocking["levers"], "blocking.levers")) or "none"))) if "levers" in blocking else tuple(sorted(precision.DEFAULT))
    except ValueError as e:
        raise RegistryError(f"blocking.levers: {e}") from e
    if check_prompts:
        for label, path_ in [(f"lenses.{x.id}", x.prompt_file) for x in lenses.values()] + [("stages.synthesizer", synthesizer.prompt_file), ("stages.verifier", verifier.prompt_file)]:
            if not os.path.isfile(path_):
                raise RegistryError(f"{label}: prompt file {os.path.relpath(path_, base)} does not exist")
    return Registry(lenses, synthesizer, verifier, tiers, profile, levers, sha256, path)


def load(path: str | None = None, *, check_prompts: bool = True) -> Registry:
    path = path or DEFAULT_PATH
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        raw = tomllib.loads(data.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise RegistryError(f"cannot read the lens registry {path}: {e}") from e
    return parse(raw, base=os.path.dirname(os.path.abspath(path)), check_prompts=check_prompts, sha256=sha256_hex(data), path=path)
