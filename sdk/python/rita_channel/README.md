# rita_channel

> **Beyond v1, tested against fakes only.** Version 1 approves grants in the web console. The
> channel plugins are off by default: no shipped profile enables them, and they have never been run against the
> real service.

The shared contract for rita `channel` plugins, and the code both `plugins/slack` and
`plugins/discord` run. Standard library only. It sits next to `rita_sdk.py` so every plugin
process finds it on the `PYTHONPATH` the core sets.

A channel carries notices and grant asks to operators in a chat service and brings back their
answers. It is outbound-only: the plugin makes HTTPS calls to the provider and finds replies by
polling the provider's API. It has no listener, no public webhook endpoint and no websocket.

## Actions

| Action | Args | Result |
| --- | --- | --- |
| `channel.send` | `{id, kind, title, body?, severity?, action?, dedupe_key?, target?, ask?}` | `{delivered, channel, channel_msg_id?, updated?, duplicate?, redacted?, error?}` |
| `channel.poll` | `{ask_id}` | `{ask_id, state, answer?, refused, ignored, awaiting_option, error?}` |

- `kind`: `grant_ask` (a pending grant), `deny`, `gate_verdict`, `alert` (on-call), `info`.
- `severity`: `info`, `warning`, `error`, `critical`.
- `ask` (only with `grant_ask`): `{ask_id, code, options: [{id, label}], expires_at}`. `code` is the
  one-time code the core or the console made for this ask; the agent never sees it. `expires_at`
  is Unix seconds.
- `target`: a name under `channels` in the profile; without it the message goes to `channel`.
- `state`: `pending`, `answered` (returned once, with `answer`), `consumed` (already handed over),
  `expired`.
- `answer`: `{option_id, sender, message_id, ts, channel, via}`: what the core records with the grant.
- `refused`: `[{message_id?, sender, reason}]`, each reported once, never with the message text.
- A send that fails returns `delivered: false` with `error: {code, message, retry_after?}` so the
  core can spool and retry; a channel being down never raises.

Unknown arguments are errors, so an allowlist or a token cannot be passed in a call.

## When a reply counts

All of these, or it is refused (`approval.py`):

1. The sender id is in `operators` in the profile (`sender_not_allowed`).
2. The message is a reply to the ask's own message: a Slack thread reply, a Discord reply
   (`not_a_reply`).
3. It carries the ask's one-time code (`wrong_code`), in the form `<option> <code>`, for example
   `approve 7K3F-9QXD`. Free text answers nothing (`not_an_answer`).
4. The ask is pending and not past `expires_at` (`expired`), and was not answered before
   (`consumed`). A code backs one ask only (`code_reused` at send), and a message that answered one
   ask cannot answer another (`replayed`).

On Slack an operator may instead reply with the code alone and pick the option with a reaction on
the ask (a tick, a cross, or a number). A reaction with no code never counts
(`reaction_without_code`). The first valid answer wins; the ask's message is then edited to show
who answered, and no longer shows the code.

The plugin keeps a digest of the code, not the code. An answer is written to the store before it
is returned; if that write fails, nothing is approved.

## Profile section

```toml
[config.slack]                      # or [config.discord]
channel = "C0123ABCD"               # a channel id
operators = ["U0OPER001"]           # channel user ids allowed to answer
channels = { ops = "C0999ZZZZ" }    # optional named targets
token_secret = "slack:bot"          # optional; the secret name, never a value
dedupe_window_s = 3600              # optional
api_url = "https://slack.com/api"   # optional; must be the provider's host over https, or loopback
approvals = true                    # read by the daemon: answers in this channel decide grants
poll_s = 5                          # read by the daemon: how often it polls for answers
ask_ttl_s = 900                     # read by the daemon: how long an ask can be answered
```

## How the core uses it

The daemon (`crates/cli/src/commands/channel.rs`) watches pending grants. For each one, and each
enabled channel plugin, it makes a one-time code, calls `channel.send` with a `grant_ask`, then
calls `channel.poll` every `poll_s`. An `answered` result with option `approve` or `deny` is
applied through the same function as `rita grant approve` and `rita grant deny`: the grant is
stored with a signed receipt, scoped to the session that asked, capped at eight hours, and audited
(`grant_approved`, with the channel, the sender and the message id in `detail`; `decided_by` is
`channel:<plugin>:<sender id>`).

- The switch decides how far it goes: `shadow` announces asks and decides nothing; answers decide
  grants only with `enforce` and `approvals = true`.
- The code is passed in that one `channel.send` call and shown in the channel message. The core
  does not store it, the audit row holds only a hash of the arguments, and no hook reply, `rita
  grant list`, `rita audit`, `rita inspect` or `rita channel` output carries it.
- A send that fails is tried again after a minute. The operator's terminal always works.
- `rita channel` lists what was announced where.

## Rules enforced here

- Tokens: resolved through the core (`secrets.handle`, `secrets.reveal`) at the point of use. No
  code reads the environment, proxy variables included; a test scans the sources for it.
- Hosts: a request goes only to the provider's host over HTTPS (plain HTTP only to loopback, for
  the fakes). Redirects are not followed.
- Redaction: every caller-supplied field passes `redact.py` (keys, tokens, URL passwords, emails,
  the bot token itself) and is refused as `leak` if a secret shape is still there. Tokens the
  core's masker already put in place (`<secret:kind:hash>`) are carried unchanged. It cannot be
  switched off.
- Rate limits: a 429 is retried after the wait the provider names (`Retry-After`, Discord's JSON
  `retry_after`, `X-RateLimit-Reset-After`); a wait longer than the call's budget is handed back as
  `rate_limited` with `retry_after`. A failed read is retried with exponential backoff. A failed
  post is not retried, so nothing is posted twice.
- Length: the body is cut to the provider's limit; an ask's options and code always survive.
- Dedupe: a notice with a `dedupe_key` seen within the window edits the earlier message.

## Layout

| File | Purpose |
| --- | --- |
| `contract.py` | Argument validation, message wording, code digests |
| `approval.py` | The rule above |
| `redact.py` | Redaction and the leak check |
| `transport.py` | The transport interface, the urllib transport, retry and backoff |
| `service.py` | `send` and `poll` over a `Provider` |
| `shim.py` | Registers the two actions with `rita_sdk`: the only file that knows the wire |
| `testing.py` | Fakes: in-process transport, loopback server, secrets, store, clock |
| `conformance.py` | The suite every channel runs |

## Tests

```
python3 -m unittest discover -s sdk/python/tests      # the shared code
target/release/rita test slack                        # conformance, Slack cases, scenarios
target/release/rita test discord
tests/e2e/run.py channel                              # the grant flow through the real daemon
```

No test makes a real Slack or Discord call, and neither plugin has ever been run against the real
service. The providers are fake objects in the test process. One test per channel, and the e2e
scenario, serve the fake on 127.0.0.1 so the real urllib transport and the real plugin process are
used; the per-channel test checks through `/proc` that the plugin process holds no listening socket.

## Not built

- `notify`/`ask`/`identify` under those names, incoming webhooks, Slack Socket Mode, the Discord
  gateway, buttons.
- A spool for failed notices. Only grant asks are sent by the core today; deny, gate verdict and
  alert notices are accepted by `channel.send` but nothing in the core emits them yet.
- The e2e scenario covers Slack. Discord runs the same conformance suite against its fake, and
  was not run through the daemon.
