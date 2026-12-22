# muse-chat-bridge — Telegram adapter

Vietnamese: [README_VN.md](README_VN.md)

Control Muse through a Telegram bot: message the bot and Muse reads and
replies right on Telegram, in private chats and in groups.

## How it works

- The bot uses the Telegram Bot API with long-poll `getUpdates`. No
  webhook, no intermediary relay.
- A Muse event hook (`hooks/telegram-inbox.sh`) runs every 30 seconds,
  long-polls for 27 seconds, filters messages, queues them in
  `inbox.jsonl`, and wakes a worker only when there is a real message.
  When idle it costs almost no tokens.
- The worker (`hooks/telegram-inbox-worker.md`) takes messages from the
  queue and replies on Telegram, preventing duplicates with
  `sent-ids.txt`. Like Muse web chat, it answers light messages
  inline and delegates heavy work (image generation, research, file
  building) to a background subagent after a short ack, so later
  messages are still answered meanwhile; the subagent edits the ack
  into the result when done. A `delegated-<update_id>.jsonl` lease
  record lets the hook requeue the message if the subagent dies
  (30-minute stale rule).
- Only one process may poll `getUpdates` at a time (Telegram returns
  `409 Conflict` if there are two). Every poll goes through
  `state/poll.lock`, and the offset is saved after each batch, including
  skipped messages.

## Features

- Private chats: replies to every message.
- Groups: replies only when tagged `@bot`, when the message replies to
  the bot, or when it is a command starting with `/`. Other messages are
  silently ignored.
- Reads text and captions; downloads attachments up to 20 MiB for
  processing.
- Understands quoted (replied-to) message context and remembers the last
  6 Q&A turns per chat.
- Sends photos and documents (`send-photo`, `send-document`).
- Long-running work: sends one short "working on it" message, then edits
  that message into the result instead of spamming new ones.
- Failed messages are retried up to 3 times, then go to
  `dead-letter.jsonl` with a reason instead of looping forever.
- Forum groups: replies in the same topic as the original message.

## Setup

1. Create a bot with @BotFather and register the token in Muse's
   credential store (connector `custom.telegram`). The token never lives
   in the repo, in command arguments, or in logs.
2. Turn off privacy mode for the bot: @BotFather → `/setprivacy` →
   Disable, then remove the bot from the group and add it back. Verify
   with `getme`: `can_read_all_group_messages` must be `true`. Privacy is
   off so the bot receives all group messages; the hook itself decides
   which ones to answer.
3. Set the identity in the hook environment — `TELEGRAM_BOT_ID`,
   `TELEGRAM_BOT_USERNAME`, `TELEGRAM_USER_ID`, and
   `TELEGRAM_ALLOWED_CHATS` (comma-separated DM + group chat ids) —
   and fill in the worker prompt. The hook refuses to queue anything
   (loudly, via its failure counter) until these are set; there are
   no placeholder defaults to edit into the script.
4. Install the hook: register `hooks/telegram-inbox.sh` as the script of
   an event hook with a 30-second cycle, with the worker prompt from
   `hooks/telegram-inbox-worker.md`.

## Structure

| File | Contents |
| --- | --- |
| `bin/telegram.py` | Bot API helper: `getme`, `updates`, `send`, `edit`, `typing`, `send-photo`, `send-document`, `get-file`, `download-file`, `chat-member`, `chat-admins`, `webhook-info`, `get-offset`, `set-offset`, `sent-check`, `sent-mark`, `history`, `history-append` |
| `hooks/telegram-inbox.sh` | Hook script: poll, filter by group rules, queue, wake the worker |
| `hooks/telegram-inbox-worker.md` | Prompt for the message-reply worker |
| `docs/CONNECTOR.md` | Connector docs: credentials, commands, error handling |
| `docs/POLLING.md` | Polling runbook: hook design, group rules, fallback options |
| `connector.yaml` | Declares the `custom.telegram` custom connector |
