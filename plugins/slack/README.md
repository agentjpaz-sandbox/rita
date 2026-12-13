# slack

> **Beyond v1, tested against fakes only.** Version 1 approves grants in the web console. This
> plugin is off by default: no shipped profile enables it, and it has never been run against the
> real service.

A rita `channel` plugin for Slack. It posts notices and grant asks with `chat.postMessage` and
reads operators' answers by polling `conversations.replies` (and `conversations.history`,
`reactions.get`). Outbound HTTPS to `slack.com` only: no Events API endpoint, no Socket Mode, no
incoming webhook.

The contract, the approval rule and the profile section are in
[`../../sdk/python/rita_channel/README.md`](../../sdk/python/rita_channel/README.md).

## Actions

`channel.send` and `channel.poll`, as declared in `plugin.toml`.

## Slack specifics

- Token: the bot token, from the core secret `slack:bot`.
- Scopes: `chat:write`; `channels:history` (or `groups:history`, `im:history`) to read replies;
  `reactions:read` only if operators answer with a reaction. Without it replies still work.
- `channel` is a channel id (`C…`, `G…`, `D…`), not a name. `operators` are Slack user ids (`U…`).
- An answer is a reply in the ask's thread: `approve 7K3F-9QXD`. Or the code alone in the thread
  plus a reaction on the ask from the same operator (`white_check_mark`/`+1`, `x`/`-1`, or
  `one`…`nine` by position).
- `&`, `<` and `>` are sent as entities, so `<!channel>`, `<@U…>` and link markup in a message are
  inert. Links are not unfurled.
- Messages are cut to 3,000 characters.

## Example

```toml
[plugins]
enable = ["slack"]

[switches]
slack = "shadow"            # announce asks only; `enforce` plus `approvals = true` lets answers decide

[config.slack]
channel = "C0123ABCD"
operators = ["U0OPER001"]
approvals = true
```

The bot token is the core secret `slack:bot` (`RITA_SECRET_SLACK_BOT`, or the file
`secrets/slack_bot` in the config directory).

## Tests

```
target/release/rita test slack
```

50 unit tests (the shared conformance suite and the Slack-only cases) against
`tests/fake_slack.py`, a fake Slack API inside the test process, and three scenarios through the
real plugin host. The grant flow through the real daemon is `tests/e2e/scenarios/70-channel-grant`.

No real Slack call was made, by the tests or otherwise; this plugin has never been run against
Slack.
