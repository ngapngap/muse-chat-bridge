# muse-chat-bridge — Zalo adapter

Vietnamese: [README_VN.md](README_VN.md)

Control Muse through a Zalo bot: message the bot and Muse reads and
replies right on Zalo, in private chats and in groups. The Zalo adapter of [muse-chat-bridge](../README.md) (`PLATFORM=zalo`
or `both`), using the official Zalo Bot API.

## How it works

- The bot uses the official Zalo Bot API with long-poll `getUpdates`.
  No webhook, no intermediary relay.
- Capture and waking are decoupled. A continuous systemd service
  (`poller/zalo_poller.py`, unit `poller/zalo-poller.service`)
  long-polls `getUpdates` back-to-back (30-second polls), saves each
  batch to `state/queue/` before filtering, and appends qualifying
  messages to `inbox.jsonl`. This matters because Zalo does not queue
  updates while no long-poll is active — a message arriving in a poll
  gap is lost permanently, so capture must not depend on a scheduler.
- A Muse event hook (`hooks/zalo-inbox.sh`) is only the waker and
  watchdog: it checks the inbox every 5 seconds and wakes a worker on
  a real message or due reminder; if the poller heartbeat goes stale
  it revives the service (or polls itself as a degraded fallback).
  A recovery cron re-runs `poller/ensure-poller.sh` every 15 minutes
  so capture returns after a VM replacement. When idle the hook costs
  almost no tokens.
- The worker (`hooks/zalo-inbox-worker.md`) takes messages from the
  queue and replies on Zalo, preventing duplicates with `sent-ids.txt`.
  Like Muse web chat, it answers light messages inline and delegates
  heavy work (image generation, research, file building) to a
  background subagent after a short ack, so later messages are still
  answered meanwhile; the subagent sends the result when done. A
  `delegated-<message_id>.jsonl` lease record lets the waker requeue
  the message if the subagent dies (30-minute stale rule).
- Only one process may poll `getUpdates` at a time; the poller holds
  `state/poll.lock` for its whole lifetime.

## Zalo API notes

- `getUpdates` returns `result` as **one single update object**, not a
  list. Code must accept both shapes; treating the object as an empty
  list silently loses every real message.
- There is no offset: `getUpdates` only takes `{"timeout": N}` and the
  server marks fetched messages as delivered. The poller therefore
  saves each batch to `state/queue/` before filtering, deduplicating by
  `message.message_id`. A batch that cannot be parsed is kept as
  evidence, not deleted.
- A poll with no new messages returns error `408 "Request timeout"`
  after waiting the full timeout — that is the normal empty case, and
  the helper normalizes it to `{"ok": true, "result": []}`.
- There is no history endpoint and no server-side queue: the bot only
  sees messages that arrive while a long-poll is active and cannot read
  old group messages. Residual exposure is only the ~1–2 second
  restart/connect window between polls (and up to 15 minutes after a
  VM replacement, until the recovery cron reinstalls the service).
  A webhook would avoid polling but is mutually exclusive with it and
  its retry/retention behavior is undocumented, so it is not used.

## Features

- Private chats: replies to every message from the bot owner; DMs from
  anyone else are ignored.
- Groups: replies only when mentioned by name, when the message replies
  to the bot, or when it is a command starting with `/` — to anyone who
  qualifies, starting with the sender's name and replying to the exact
  message asked.
- Sends files with `send-file`: local upload up to 50 MB, or a public
  HTTPS `file_url` up to 20 MB, only extensions Zalo supports. Text
  longer than 2000 characters is split by the helper, stopping at the
  first failed chunk and reporting the real error instead of staying
  silent.
- Understands quoted (replied-to) message context when Zalo includes it,
  and remembers the last 6 Q&A turns per chat.
- Failed messages are retried up to 3 times, then go to
  `dead-letter.jsonl` with a reason instead of looping forever.
- Inbound photos/files: Zalo does not deliver their content to the bot
  (files arrive only as `message.unsupported.received`, with no download
  link), so the bot replies once, states clearly that this is a Zalo
  limitation, and asks for a public link or text content.

## Setup

1. Create a bot on the Zalo Bot Platform and register the token in
   Muse's credential store (connector `custom.zalo`). The token never
   lives in the repo, in command arguments, or in logs.
2. Fill in the bot name and the owner's user id in
   `poller/zalo-poller.service` (`ZALO_BOT_NAMES`, `ZALO_USER_ID`,
   optional `ZALO_BOT_ID`, and `User=` — the poller must not run as
   root), set the same `ZALO_*` values in the hook environment, and
   fill in the worker prompt. Adjust the paths in the unit to your
   host. `ensure-poller.sh` refuses to install a unit that still
   contains `YOUR_*` placeholders or runs as root.
3. Install the poller service with `poller/ensure-poller.sh` (installs
   and enables the unit, starts it, checks the heartbeat), and
   schedule it again every 15 minutes as a recovery cron.
4. Install the hook: register `hooks/zalo-inbox.sh` as the script of an
   event hook, with the worker prompt from
   `hooks/zalo-inbox-worker.md`.

## Structure

| File | Contents |
| --- | --- |
| `bin/zalo.py` | Bot API helper: `getme`, `updates`, `send`, `send-photo`, `send-file`, `typing`, `sent-check`, `sent-mark`, `history`, `history-append` (standard library only; exits with an error code when the API returns `ok:false`) |
| `poller/zalo_poller.py` | Continuous capture service: long-poll, queue-before-filter, dedupe, heartbeat |
| `poller/zalo-poller.service` | systemd unit for the poller (fill in bot names, owner id, paths) |
| `poller/ensure-poller.sh` | Idempotent installer/reviver for the service; also the recovery-cron entry point |
| `hooks/zalo-inbox.sh` | Hook script: waker + watchdog (wakes the worker, revives the poller, fallback poll) |
| `hooks/zalo-inbox-worker.md` | Prompt for the message-reply and reminder worker |
| `docs/CONNECTOR.md` | Connector docs: credentials, commands, error handling |
| `docs/POLLING.md` | Polling runbook: hook design, group rules, fallback options |
| `connector.yaml` | Declares the `custom.zalo` custom connector |
