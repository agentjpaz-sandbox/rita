# tests/perf

Performance of the hook path (`rita hook <event>` as a real process against a real daemon) and
the core's hot-path microbenchmarks (`crates/core/benches/micro.rs`).

```sh
make perf                       # budgets always; the trend check only on a quiet machine
make perf-trend                 # budgets and the trend check, whatever the load
tests/perf/run.py --quick       # fewer samples, budgets only
tests/perf/run.py --self-test   # the quiet-machine rule, seen both ways
make perf-baseline              # re-measure and rewrite baseline.json; commit it with the change
```

## Two checks

1. **Absolute budgets, always enforced.** Prompt to reply p95 at most 50 ms with the core only
   (prompt and pre_tool, zero plugins and `minimal`); at most 300 ms with one warm router. A miss
   fails `make perf` on any machine.
2. **The trend check: no metric more than 15% slower than `baseline.json`.** The baseline is
   scaled by a calibration measured in the same run, and a noise floor is added per metric. It
   runs only when the machine is quiet: the 1-minute load average, read before and after
   measuring, must both be below the number of cores. Otherwise it is skipped and the run prints
   `trend check (regression vs baseline): skipped: ...` with the load it saw. `RITA_PERF_TREND=1`
   forces it; `RITA_PERF_TREND=0` skips it.

Never edit `baseline.json` to get green: re-run on a quiet machine, or re-measure with
`make perf-baseline` in the commit that changed the speed and say why.

## CI

`.github/workflows/check.yml` runs `make check` on every pull request with `RITA_PERF_TREND=0`, so
the budgets gate every change. A separate `perf-trend` job runs `make perf-trend` as advisory: a regression is a warning, not a failure, since shared runners are too noisy to block on it.
