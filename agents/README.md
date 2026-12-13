# agents

Agent definitions: one file per agent, `agents/<id>.toml`. The format, the validator, the generator
and the test harness are the `agents` plugin (`plugins/agents/README.md`).

| Path | What |
| --- | --- |
| `<id>.toml` | A definition: purpose, model alias, triggers, skills, policy, budget, report channel |
| `scenarios/<id>.toml` | Its scenarios: a scripted fake model and what the control plane must let happen |
| `fixtures/` | Synthetic inputs: `signals/v1` files for on-call, `feedback/v1` exports for the advisor |
| `loops/` | `loop-spec/v1` files a definition's `[triggers] loop` points at |
| `fake/<id>.toml` | The fake model script a headless run uses by default (`rita agent start <id>`) |

```sh
rita agent list
rita agent test on-call
rita agent test improvement-advisor
rita agent new billing-sre --from on-call
```

Shipped: `on-call` and `improvement-advisor` (the first to be built), and `self-reviewer` (valid and
tested, beyond v1). `rita agent start` registers an agent and the daemon runs it headless on its
triggers; `rita agent status|runs` show what it found (`plugins/agents/README.md`, "Headless runs").

```sh
rita agent start on-call --every 5m \
  --input signals=agents/fixtures/signals-error-spike.json --input infra=agents/fixtures/infra-targets.json
rita agent start improvement-advisor && rita agent emit feedback.received --payload '{"feedback": "export.json"}'
```
