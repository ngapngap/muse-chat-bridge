> **Send this repo link to your Muse bot:** https://github.com/ngapngap/muse-chat-bridge/

# muse-chat-bridge

Vietnamese: [README_VN.md](README_VN.md)

Control Muse through a chat bot: message the bot on Telegram and/or Zalo,
and Muse reads and replies right there, in private chats and in groups.

One repository, one shared pattern, two platform adapters. Each Muse
instance enables only the platform(s) it actually uses — the other adapter
is never installed, never started, and needs no token or config.

## Choose your mode

Set `PLATFORM` to exactly one of:

| `PLATFORM` | What runs | What you need |
| --- | --- | --- |
| `telegram` | Telegram adapter only (`telegram/`) | Telegram bot token |
| `zalo` | Zalo adapter only (`zalo/`) | Zalo bot token |
| `both` | Both adapters, side by side | Both tokens |

Check what a mode enables before installing anything:

```bash
PLATFORM=telegram ./bin/platform.sh check
PLATFORM=zalo     ./bin/platform.sh check
PLATFORM=both     ./bin/platform.sh check
```

`platform.sh` only reports and validates the selected adapter(s) — it does
not start bots, register hooks, or touch the other platform. Installing a
mode means installing only that adapter's hook (and, for Zalo, its poller
service) as described in that adapter's README. The two adapters keep
separate state (inbox, sent-ids, history), so `both` is just the two
single-platform setups running independently; switching modes later is
installing/removing one adapter, nothing else changes.

## How it works (shared pattern)

- Each bot uses its platform's official Bot API with long-poll
  `getUpdates`. No webhook, no intermediary relay.
- A Muse event hook polls/checks the inbox and wakes a worker only when
  there is a real message. When idle it costs almost no tokens.
- The worker takes messages from the queue and replies on the same
  platform, preventing duplicates with `sent-ids.txt`. Like Muse web
  chat, it answers light messages inline and delegates heavy work (image
  generation, research, file building) to a background subagent after a
  short ack, so later messages are still answered meanwhile. A
  `delegated-<id>.jsonl` lease record lets the hook requeue the message
  if the subagent dies (30-minute stale rule).
- Private chats: replies to the bot owner. Groups: replies only when
  tagged/mentioned, when the message replies to the bot, or when it is a
  command starting with `/`. Other messages are silently ignored.
- Understands quoted (replied-to) message context and remembers the last
  6 Q&A turns per chat.
- Failed messages are retried up to 3 times, then go to
  `dead-letter.jsonl` with a reason instead of looping forever.
- Tokens never live in this repo, in command arguments, or in logs; they
  are registered in Muse's credential store (`custom.telegram` /
  `custom.zalo`).

Platform specifics (attachment limits, Zalo's continuous poller service,
Telegram forum topics, API quirks) are documented per adapter.

## Setup

1. Pick a mode above and run `platform.sh check` for it.
2. Follow only the README of the adapter(s) you enabled:
   - Telegram: [telegram/README.md](telegram/README.md)
   - Zalo: [zalo/README.md](zalo/README.md)
3. Skip the other adapter entirely — no token, no hook, no service.

## Structure

| Path | Contents |
| --- | --- |
| `bin/platform.sh` | Mode selector/validator: `PLATFORM=telegram\|zalo\|both` |
| `.env.example` | The one shared setting: `PLATFORM` |
| `telegram/` | Telegram adapter: `bin/telegram.py` helper, `hooks/` poll hook + worker prompt, `docs/` connector + polling runbook, `connector.yaml` |
| `zalo/` | Zalo adapter: `bin/zalo.py` helper, `poller/` continuous capture service, `hooks/` waker/watchdog + worker prompt, `docs/` connector + polling runbook, `connector.yaml` |

This repository merges the former `telegram-muse-control` and
`zalo-muse-control` repositories; the adapters keep their original code
and behaviour, now under one name with a mode switch on top.
