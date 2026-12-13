# delegate

Hands one bounded task to another model's command-line tool and returns a patch. Python 3.13,
standard library only.

What a run guarantees, and where each guarantee is enforced:

| Guarantee | Enforced by |
| --- | --- |
| Work happens in a fresh detached worktree at a pinned commit, never in the caller's checkout | `runner.run` |
| Model, effort, sandbox mode, network off, no approvals, user config ignored | flags on the argv (`clis.build_argv`), not a config file |
| The task is never in argv | it is written to the child's stdin |
| The child's environment is a short list of names; credential-shaped names are refused | `clis.pass_env_names`, `clis.child_env` |
| Obvious pushes, commits, cluster and secret-store writes and credentials in argv are blocked | `guard.py`, given to the CLI as a pre-tool hook (exit 2 blocks) |
| The delegate returns a patch, not commits | after the run, `HEAD` must still be the base commit, or the run is `failed` |
| The caller's verify command runs only in a sandbox | `sandbox.BwrapSandbox`; no sandbox → the check fails with `sandbox_unavailable`, it is never run unsandboxed |
| A failed check is a failed run | `verify.state` decides, whatever the CLI's last message says |
| The patch hash is the hash of the bytes on disk | `diff_sha256`, `diff_bytes` |
| A full slot cap refuses; nothing queues | `slots.SlotPool` (one `flock` per slot per session; the kernel frees a dead holder's slot) |
| Every CLI invocation emits one spend row | `meter.spend_row` through a `Meter` |

The guard is lexical. A command built at run time (a script written and then executed) is not
seen by it. The CLI's own sandbox and the worktree are the boundary; the guard stops the obvious
and explains why.

## Actions

Served through the SDK (`main.py`); invoke one with
`rita plugin invoke delegate <action> --args '{...}'`. Replies are `{"id","result"}` or
`{"id","error":{"code","message"}}`. The actions themselves are in `delegate/wire.py`.

| Action | Args | Result |
| --- | --- | --- |
| `run` | `brief` | `delegate-result/v1` |
| `status` | `run_id` | the stored result |
| `guard` | `command` | `{decision: "deny", reason}` or `{decision: "none"}` |
| `argv` | `brief` | `{argv}` |

`run` takes the brief and nothing else. The operator's slot limit is
`operator_limit = {default, sessions{}, expires_at}` under `[config.delegate]` in the profile; a
caller cannot pass it. Job files, worktrees and the spend JSONL live under the core's per-plugin
state directory. Each CLI call that reports usage is also recorded on the core's meter.

A plugin process gets only `PATH`, `HOME`, `LANG` and `TMPDIR` from the core, so `pass_env` can
only hand on those.

Brief (`delegate-brief/v1`; unknown fields are refused): `task`, `repo`, `model`, `session`
(required); `base` (default `HEAD`), `effort`, `binary` (default `codex`), `timeout_s` (10..3600,
default 900), `verify_cmd` (argv list), `verify_rounds` (0..10, default 2), `verify_timeout_s`,
`slot_cap` (0..16, default 2), `pass_env` (extra variable names), `billing`
(`plan`|`metered`|`none`), `price_per_mtok {input, cached_input, output, source}`.

Result: `status` (`ok | failed | timeout | refused`), `reason`, `run_id`, `base_sha`, `worktree`,
`diff_path`, `diff_sha256`, `diff_bytes`, `final_message`, `verify {command, state, exit_code,
output_tail, timed_out, sandbox, sandbox_unavailable, rounds}`, `usage`, `invocations`.

Spend row: `ts, session, run_id, provider, model, effort, invocation (start|resume), billing,
partial, exit_code, usage_known, input_tokens, cached_input_tokens, output_tokens,
reasoning_output_tokens, usd_micros, equivalent_usd_micros, price_source`. Costs are integer
micro-dollars. A plan login is 0 with a separate list-price estimate. No price → no estimate
(`null`). No usage reported → tokens and cost are `null` and `usage_known` is false.

## Test

```sh
target/release/rita test delegate      # unit tests and scenarios/*.json
tests/e2e/run.py delegate-guard        # through the real binary and daemon
```

45 unit tests (one skipped without bubblewrap) and three scenarios. The external CLI is a scripted
fake, or a small script run as a real child process. The e2e scenario `15-delegate-guard` covers
the guard, a refused brief stored across a daemon restart, and the caller-cannot-raise-limits
rule; it starts no external CLI.

## Stubbed, untested or not done

- **No real sandbox run is tested.** Bubblewrap is not installed where these tests were written,
  so `test_real_bwrap_runs_the_check_without_network_or_home` is skipped there. What is tested:
  the bwrap argv, and that a missing sandbox fails the check without running it. Verify-round
  logic is tested with `FakeSandbox`, which has no isolation and is named `fake-unsandboxed`.
- **No real model CLI is run.** The argv follows the `codex exec` flags of the source this was
  ported from; it has not been run against that tool here.
- **A full delegated run through the core is not tested.** The e2e scenario stops at a refused
  brief; a run that starts a CLI and verifies its work is covered by unit tests with fakes only.
- Not ported: the detached start/status/continue/park/stop job model (this `run` blocks to the
  end), the 80% handoff turn, child-thread usage, the weekly usage band, worktree reaping
  (worktrees are left in place), probe rounds, fetching the base from a remote (the base is
  resolved in the local repository), MCP transport.
