#!/usr/bin/env python3
"""Performance tests: the hook path end to end, and the hot-path microbenchmarks.

    tests/perf/run.py             measure, check the budgets, compare with baseline.json
    tests/perf/run.py --update    measure and write baseline.json (commit it with the change that moved it)
    tests/perf/run.py --quick     fewer samples, budgets only (no regression check)
    RITA_PERF_TREND=1 tests/perf/run.py   force the regression check; RITA_PERF_TREND=0 skips it

Two kinds of check:

1. Budgets, absolute, always enforced: prompt -> reply through `rita hook` with the core only must
   have p95 <= 50 ms; with one warm router plugin the p95 must stay under the 300 ms cap.
2. Regression against the committed baseline (the trend check), only on a quiet machine: the
   1-minute load average, read before and after measuring, must both be below the core count, or
   RITA_PERF_TREND=1 forces it. When it is skipped the run says why. A metric fails when it is more than 15% slower than
   the baseline, after scaling the baseline by how fast this machine is (a calibration measured in
   the same run) and adding a noise floor. The floor exists because on a shared 4-core box a 30
   microsecond operation moves by more than 10% from one run to the next for reasons that are not
   the code.

Every hook-path sample is a real process: `rita hook <event>` started the way an agent starts it,
talking to a real daemon over its socket. Statistics are the best of three rounds, because noise on
a shared machine only ever adds time. No network.
"""
import argparse
import json
import os
import pathlib
import platform
import statistics
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "tests/e2e/lib"))
import harness  # noqa: E402

BASELINE = HERE / "baseline.json"
TOLERANCE = 0.15
# (unit, noise floor in that unit, absolute budget or None)
METRICS = {
    "hook_prompt_core_p50_ms": ("ms", 1.0, None),
    "hook_prompt_core_p95_ms": ("ms", 2.0, 50.0),
    "hook_pre_tool_core_p95_ms": ("ms", 2.0, 50.0),
    "hook_pre_tool_minimal_p95_ms": ("ms", 2.0, 50.0),
    "hook_prompt_warm_router_p50_ms": ("ms", 1.0, None),
    "hook_prompt_warm_router_p95_ms": ("ms", 2.0, 300.0),
    "hook_pre_tool_fallback_p95_ms": ("ms", 8.0, None),
    "policy_eval_us": ("us", 5.0, None),
    "audit_write_us": ("us", 15.0, None),
    "handle_core_us": ("us", 15.0, None),
    "dispatch_builtin_us": ("us", 10.0, None),
    "dispatch_warm_us": ("us", 100.0, None),
}
ROUTER = '[plugins]\nenable = ["fake-router"]\n[switches]\nfake-router = "enforce"\n'


def pct(samples, p):
    ordered = sorted(samples)
    return ordered[min(len(ordered) - 1, int(round(p / 100 * (len(ordered) - 1))))]


def time_cmd(args, stdin, env, cwd, n):
    out = []
    for _ in range(n):
        started = time.perf_counter()
        p = subprocess.run(args, input=stdin, capture_output=True, text=True, env=env, cwd=cwd)
        out.append((time.perf_counter() - started) * 1000)
        assert p.returncode == 0, p.stderr
    return out


def hook_samples(t, event, payload, n):
    body = json.dumps(dict({"session_id": "perf", "cwd": str(t.workspace)}, **payload))
    args = [str(harness.RITA), "hook", event, "--adapter", "claude-code"]
    time_cmd(args, body, t.env, t.workspace, 10)  # warm the page cache and the plugin
    return time_cmd(args, body, t.env, t.workspace, n)


def measure_hooks(n, rounds):
    """Best-of-rounds percentiles for each hook-path case."""
    prompt = {"prompt": "rename the variable in the parser and add a test for it"}
    tool = {"tool_name": "Bash", "tool_input": {"command": "cargo test --workspace && git status --short"}}
    cases = [
        ("hook_prompt_core", "zero", None, "prompt", prompt, True),
        ("hook_pre_tool_core", "zero", None, "pre_tool", tool, True),
        ("hook_pre_tool_minimal", "minimal", None, "pre_tool", tool, True),
        ("hook_prompt_warm_router", "zero", ROUTER, "prompt", prompt, True),
        ("hook_pre_tool_fallback", "zero", None, "pre_tool", tool, False),
    ]
    result, spawn = {}, []
    for name, mode, profile, event, payload, daemon in cases:
        t = harness.T(mode)
        try:
            if daemon:
                t.up()
            if profile:
                t.profile(profile)
            per_round = []
            for _ in range(rounds):
                # Calibration next to each round: starting the same binary with nothing to do.
                spawn.append(statistics.median(time_cmd([str(harness.RITA), "--version"], "", t.env, t.workspace, 30)))
                samples = hook_samples(t, event, payload, n)
                per_round.append({p: pct(samples, p) for p in (50, 95, 99)})
            if name == "hook_prompt_warm_router":
                assert "route=fast" in json.dumps(t.hook("prompt", payload)), "the router did not answer: this would measure nothing"
            for p in (50, 95, 99):
                result[f"{name}_p{p}_ms"] = round(min(r[p] for r in per_round), 3)
        finally:
            t.close()
    result["calibration_spawn_ms"] = round(min(spawn), 3)
    return result


def measure_micro():
    p = subprocess.run(["cargo", "bench", "-q", "-p", "rita-core", "--bench", "micro"], capture_output=True, text=True, cwd=ROOT)
    assert p.returncode == 0, p.stderr[-2000:]
    line = next(l for l in reversed(p.stdout.splitlines()) if l.startswith("{"))
    return json.loads(line)


def trend_decision(load_before, load_after, cpus, env):
    """(run the trend check?, why). RITA_PERF_TREND=1 forces it, =0 skips it; otherwise only quiet."""
    forced = env.get("RITA_PERF_TREND", "")
    if forced == "1":
        return True, "forced by RITA_PERF_TREND=1"
    if forced == "0":
        return False, "skipped: RITA_PERF_TREND=0"
    busy = [f"{when} {'unknown' if load is None else format(load, '.2f')}" for when, load in (("before", load_before), ("after", load_after)) if load is None or load >= cpus]
    if busy:
        return False, (f"skipped: the machine is not quiet (1-minute load average {', '.join(busy)}; it must stay below "
                       f"{cpus} cores). Budgets were still checked. Force it with RITA_PERF_TREND=1.")
    return True, f"the machine is quiet (load {load_before:.2f} -> {load_after:.2f}, {cpus} cores)"


def self_test():
    """The quiet-machine rule, seen both ways: a busy machine skips the trend check, a quiet one runs it."""
    cases = [((0.5, 0.7, 4, {}), True), ((3.9, 4.0, 4, {}), False), ((5.0, 1.0, 4, {}), False), ((None, 1.0, 4, {}), False),
             ((9.0, 9.0, 4, {"RITA_PERF_TREND": "1"}), True), ((0.1, 0.1, 4, {"RITA_PERF_TREND": "0"}), False)]
    for given, want in cases:
        got, why = trend_decision(*given)
        assert got == want, (given, got, why)
        assert got or "skipped" in why, why
    print(f"perf self-test: {len(cases)} trend decisions ok")


def load1():
    try:
        return os.getloadavg()[0]
    except OSError:
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--update", action="store_true", help="write baseline.json from this run")
    ap.add_argument("--quick", action="store_true", help="fewer samples; budgets only")
    ap.add_argument("--self-test", action="store_true", help="check the quiet-machine rule and exit")
    args = ap.parse_args()
    if args.self_test:
        self_test()
        return 0
    if not harness.RITA.exists():
        sys.exit(f"{harness.RITA} not found: run `make build` first.")
    n, rounds = (60, 1) if args.quick else (200, 3)
    load_before = load1()
    current = measure_hooks(n, rounds)
    current.update(measure_micro())
    trend, why = trend_decision(load_before, load1(), os.cpu_count() or 1, os.environ)
    if args.quick:
        trend, why = False, "skipped: --quick"
    report = {"metrics": current, "samples_per_round": n, "rounds": rounds,
              "machine": {"cpus": os.cpu_count(), "arch": platform.machine(), "system": platform.system()}}
    (HERE / "results").mkdir(exist_ok=True)
    (HERE / "results/latest.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")

    if args.update:
        BASELINE.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
        print(f"wrote {BASELINE.relative_to(ROOT)}")
    baseline = json.loads(BASELINE.read_text())["metrics"] if BASELINE.exists() else {}
    failures = []
    print(f"{'METRIC':<34} {'NOW':>10} {'BASELINE':>10} {'ALLOWED':>10} {'BUDGET':>8}")
    for name, (unit, floor, budget) in METRICS.items():
        if name not in current:
            failures.append(f"{name}: not measured")
            continue
        now = current[name]
        allowed = None
        if name in baseline and trend:
            calibration = "calibration_spawn_ms" if unit == "ms" else "calibration_us"
            scale = current[calibration] / baseline[calibration] if baseline.get(calibration) else 1.0
            allowed = baseline[name] * max(scale, 1.0) * (1 + TOLERANCE) + floor
            if now > allowed:
                failures.append(f"{name}: {now} {unit} is over {allowed:.3f} {unit} (baseline {baseline[name]}, +{TOLERANCE:.0%}, noise floor {floor})")
        if budget is not None and now > budget:
            failures.append(f"{name}: {now} {unit} is over the budget of {budget} {unit}")
        show = lambda v: "-" if v is None else f"{v:.3f}"
        print(f"{name:<34} {now:>10.3f} {show(baseline.get(name)):>10} {show(allowed):>10} {show(budget):>8}  {unit}")
    print(f"calibration: spawn {current['calibration_spawn_ms']} ms, cpu {current['calibration_us']} us"
          + (f" (baseline: {baseline.get('calibration_spawn_ms')} ms, {baseline.get('calibration_us')} us)" if baseline else ""))
    print(f"trend check (regression vs baseline): {why}")
    if not baseline and trend:
        failures.append("there is no baseline.json: run tests/perf/run.py --update and commit it")
    if failures:
        print("\nperf: FAIL\n  " + "\n  ".join(failures))
        return 1
    print("\nperf: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
