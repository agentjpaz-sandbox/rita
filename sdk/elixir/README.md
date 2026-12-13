# rita SDK for Elixir

> **Beyond v1.** The owner deferred the Elixir SDK until an Elixir plugin is needed. It is kept here,
> tested where Elixir is installed and skipped where it is not; nothing in v1 depends on it.

Write rita plugins in Elixir: `on(event)`, `deny`, `context`, `route`, `api` and `simulate` over
wire protocol v1 (JSON, one object per line on stdio; see `proto/README.md`). No dependencies, so
it builds and tests without Hex and without the network. Meant for long-running supervised
plugins: channels, infra watchers.

Status: **tested** on Elixir 1.14.0 / Erlang/OTP 25 (the Ubuntu 24.04 packages). Not tested on
any newer Elixir or OTP.

```elixir
defmodule NoProdDb do
  use Rita.Plugin

  on :pre_tool, fn event ->
    if String.contains?(Rita.Event.command(event), "psql prod") do
      Rita.deny("Use the read replica.", rule: "no-prod-db", fix: "psql replica")
    end
  end

  on :session_start, fn _event -> Rita.context("greeting: #{Rita.Api.config("greeting")}") end

  action "status", fn _args -> %{"state" => "ok"} end
end

Rita.Stdio.run(NoProdDb)                    # serve until stdin closes

Rita.simulate(NoProdDb, :pre_tool, %{"tool_name" => "Bash", "tool_input" => %{"command" => "psql prod"}})
```

## Surface

| Piece | What it does |
| --- | --- |
| `use Rita.Plugin`, `on/2`, `action/2` | Register handlers for `session_start`, `prompt`, `pre_tool`, `post_tool`, `session_end` (dashes accepted). An unknown event name fails the build. Handlers run in the order written; the first answer wins |
| `Rita.deny/2`, `Rita.context/1`, `Rita.route/2`, `Rita.none/0` | Replies. `nil` is also no opinion. A deny on an event that cannot be denied, or a value that is not a reply, is a `handler_error` |
| `Rita.Api` | `config/1`, `path/1`, `secret/1`, `reveal/1`, `sign/2`, `public_key/1`, `meter/2`, `store_get/1`, `store_put/2`, `store_list/1`, `store_delete/1`, `call/2`. One request line and one reply line per call on the same pipes; call ids count `a1`, `a2`, ... within a request. A refusal raises `Rita.Api.Error` (`code`, `message`, `fix`) |
| `Rita.simulate/4`, `Rita.simulate_invoke/4` | Run handlers or an action in the calling process with a stub api (`config:` map, in-memory store). No port, no process |
| `Rita.Stdio.run/2` | The serving loop. Each request runs in its own monitored process: a raise, exit, throw, kill or missed `deadline_ms` costs one `handler_error` reply and the plugin keeps serving. `{Rita.Stdio, module: M}` is a child spec for the plugin's own supervision tree |
| `Rita.Json` | Vendored encoder and decoder. Integers stay integers, `null` is `nil`. Output is compact, keys sorted, ASCII only, so equal values give equal bytes; the conformance runners compare parsed values anyway |
| `mix rita.manifest <Module>` | Prints the `events` line and `[actions.*]` tables the module registers, to paste into `plugin.toml` |
| `Rita.Conformance` (`conformance/`) | The conformance plugin whose behaviour `proto/README.md` fixes |

## Test

```sh
sdk/elixir/test.sh        # mix test, then the shared conformance suite against bin/conformance-plugin
RITA_REQUIRE_ELIXIR=1 sdk/elixir/test.sh        # where the toolchain must exist: a missing one fails
```

`make conformance` (and so `make test` and `make check`) runs `sdk/elixir/test.sh`. Without
`elixir` and `mix` it prints one `SKIP` line and exits 0, so a machine without Elixir stays green;
with `RITA_REQUIRE_ELIXIR=1` the missing toolchain is a failure.

`mix test` runs 31 tests, plus one per shared conformance case when
`../../proto/conformance/cases` exists (or `RITA_CONFORMANCE_CASES` points at it); without the
cases that part is reported as skipped. Run here: 46 tests, 0 failures with the 15 cases, and the
shared runner reports 15/15 for `elixir`. Covered: integer versus float, `null` versus missing,
`\u` escapes and surrogate pairs, a 1 MB line, two requests before the first reply, end of input
mid-line, a handler that raises, exits, throws, is killed or runs past its deadline, api round
trips and refusals, and a real process on real pipes with non-ASCII bytes.

Installing Elixir on Ubuntu 24.04 (what was done here):

```sh
apt-get update && apt-get install -y --no-install-recommends erlang-base erlang-dev erlang-crypto \
  erlang-syntax-tools erlang-parsetools erlang-tools erlang-eunit erlang-inets erlang-ssl \
  erlang-public-key erlang-xmerl elixir
```

## Not done, and what the integrator must do

- CI does not install Elixir, so there the suite is skipped, not run. A CI job with the toolchain
  and `RITA_REQUIRE_ELIXIR=1` is not set up.
- `bin/conformance-plugin` compiles (prod) and then starts the BEAM, about a second per start.
  Fine for on-demand and warm plugins off the prompt path; do not put an Elixir plugin on it.
- The brief asked for a GenServer under a Supervisor inside the SDK. This SDK isolates each
  request in a monitored process instead and offers a child spec; the observable behaviour (a
  crash is one error reply, the plugin survives) is the same and is tested.
- The JSON module is always the vendored one. It does not switch to the built-in `JSON` (Elixir
  1.18) or `:json` (OTP 27), so behaviour is the same everywhere and only one path is tested.
- No loopback HTTP transport, no MCP transport, no Hex package, no CI job.
- The request has no deadline field in protocol v1; `deadline_ms` is an option of `run/2`.
