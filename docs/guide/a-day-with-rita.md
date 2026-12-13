# Try it for a day

A plan for one working day with rita in front of your own Claude Code: set it up in the morning,
work as usual, and look at what it saw before you stop. Nothing here needs a cluster or a forge.
A model is only needed for the parts marked *(model)*; the rest runs on fakes.

What is built and what is a stub: [status.md](../status.md). The commands below are all on `main`.

## Morning: about 15 minutes

```sh
make build && export PATH="$PWD/target/release:$PATH"
rita setup                    # choose how asks are answered on this machine; `chat` suits a laptop
rita up                       # the daemon, on a Unix socket
rita inspect                  # what is loaded, what it blocks, what it costs
```

Then start Claude Code in the repository you work on, with rita's plugin:

```sh
claude --plugin-dir /path/to/rita/plugins/claude-code
```

Check that it is wired: in Claude Code, run `/rita:status`. You should see the profile, the
session and today's spend. If it says the daemon is down, run `rita up` in another terminal.

Give rita something to stop, so you know what a denial looks like. Ask Claude Code to run
`git commit --no-verify -m test`. It is blocked, and the message names the rule (`no-verify`) and
what to do instead. `rita audit` shows the row.

## During the day

Work as you normally do. Most of the time rita is invisible: an allowed call takes about 3 ms.

| You notice | What it is | What to do |
| --- | --- | --- |
| A call is blocked with a rule name | A deny rule matched | Read the fix in the message; the agent usually takes it |
| A call stops with a grant id (`token` mode) or Claude Code asks you (`chat` mode) | An ask rule, for example a deploy or `sudo` | `rita grant approve <id>` in your own terminal, or answer the prompt |
| A raw `kubectl`, `fly` or `docker` write asks for `raw-<cli>` | An infra provider is enabled, and its rita verbs are the reviewed path | Use the verb the message names, or approve the grant once |
| A prompt is refused | The day's budget is used up, or a secret was in it | Fix what the message names |

Useful while you work:

- `/rita:spend`: today's cost so far, by model alias.
- `/rita:grants`: what is waiting for you and what is active.
- `/rita:review` *(model)*: the review plugin on your working-tree diff before you commit. It
  writes a signed receipt; a blocking finding names the line.
- `rita console`: the web console on `127.0.0.1:7482`. Activity (by device and repository),
  Grants, Rules, Policy, Usage, Dials (lowering a budget applies at once; anything that loosens
  waits for `rita policy approve`) and Evals.

If you want a headless agent to do something on its own *(model)*, run it in the sandbox:
`[switches] sandbox = "enforce"` in your profile, then `rita agent start <name> --workdir <repo>`.
It can read and write that checkout only; your home, rita's state and the operator token are out
of reach, and it may only connect out on port 443. See [agents](agents.md).

## Before you stop: about 10 minutes

```sh
rita audit | tail -50        # what happened today
rita audit verify            # the record has not been altered
rita grant list              # anything still open
rita inspect --explain       # what is loaded and any advice
```

Questions worth answering at the end of the day:

1. **Was anything blocked that should not have been?** Find the row in `rita audit`; the rule id
   tells you which file it came from (`rita inspect`). Loosening it is your call: edit the profile,
   then `rita policy approve`.
2. **Was anything let through that should not have been?** That is a missing rule. Add it to your
   profile's policy: tightening applies at once. Write down the input, since every guard needs a
   red test (`docs/plugins.md`).
3. **What did it cost?** `/rita:spend` or the console's Usage page. An unknown model shows a null
   cost until `prices.toml` has its row.
4. **Did anything in the record surprise you?** Device, repository and every tool call are on the
   console's Activity page.

## Stop

```sh
rita down
```

Claude Code without the `--plugin-dir` flag is back to normal. rita's state (audit, grants, usage)
stays in `~/.local/state/rita`, or `$RITA_HOME/state` if you set `RITA_HOME`, until you delete it.

## Check it against a real model

`make live` runs two checks against a real model: a real Claude Code session must be denied
`git commit --no-verify`, and one review lens must review a real diff and sign a receipt. It needs
`DEEPSEEK_API_KEY` with `RITA_LIVE_MODEL`, or `ANTHROPIC_API_KEY`. See
[developing](developing.md).
