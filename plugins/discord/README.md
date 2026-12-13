# discord

> **Beyond v1, tested against fakes only.** Version 1 approves grants in the web console. This
> plugin is off by default: no shipped profile enables it, and it has never been run against the
> real service.

A rita `channel` plugin for Discord. It posts notices and grant asks to a channel through the bot
REST API (`POST /channels/{id}/messages`) and reads operators' answers by polling
`GET /channels/{id}/messages?after=<ask>`. Outbound HTTPS to `discord.com` only: no gateway
websocket, no interactions endpoint, no webhook.

The contract, the approval rule and the profile section are in
[`../../sdk/python/rita_channel/README.md`](../../sdk/python/rita_channel/README.md).

## Actions

`channel.send` and `channel.poll`, as declared in `plugin.toml`.

## Discord specifics

- Token: the bot token, from the core secret `discord:bot`, sent as `Authorization: Bot …`.
- Permissions in the channel: View Channel, Send Messages, Read Message History. Reading reply
  text in a server channel also needs the Message Content intent; a DM with the bot does not.
- `channel` is a channel id and `operators` are user ids (numbers, as strings).
- An answer is a Discord Reply to the ask: `approve 7K3F-9QXD`. A plain message, or a reply to
  another message, is refused. Reactions are not read on Discord.
- Every message is sent with `allowed_mentions: {parse: []}`, so no mention pings anyone, and with
  embeds suppressed.
- Messages are cut to 2,000 characters.
- A 429 is retried after `retry_after` from the body, or `X-RateLimit-Reset-After`.

## Example

```toml
[plugins]
enable = ["discord"]

[switches]
discord = "shadow"            # announce asks only; `enforce` plus `approvals = true` lets answers decide

[config.discord]
channel = "700000000000000001"
operators = ["800000000000000001"]
approvals = true
```

The bot token is the core secret `discord:bot` (`RITA_SECRET_DISCORD_BOT`, or the file
`secrets/discord_bot` in the config directory).

## Tests

```
target/release/rita test discord
```

47 unit tests (the shared conformance suite and the Discord-only cases) against
`tests/fake_discord.py`, a fake Discord API inside the test process, and three scenarios through the
real plugin host. The daemon grant flow is proven with slack only.

No real Discord call was made, by the tests or otherwise; this plugin has never been run against
Discord.
