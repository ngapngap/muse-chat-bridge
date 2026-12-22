# Zalo

- `custom.zalo` connects Muse to Zalo through the official Zalo Bot API. It authenticates with the registered `api_key` credential and calls only `bot-api.zaloplatforms.com`.

- The bot token is placed in the URL path as `https://bot-api.zaloplatforms.com/bot<token>/METHOD`, the same shape as the Telegram Bot API. Helpers build that URL with the raw surrogate from `dynamic_credentials.py` and never quote it, because quoting the surrogate breaks the credential exchange (Telegram answered 404 for the same mistake).

- Helpers live in `~/workspace/custom-connectors/custom.zalo/bin/`. `zalo.py` runs `getme`, `updates`, `send`, `send-photo`, `send-file`, `typing`, `sent-check`, `sent-mark`, `history` and `history-append`. The polling runbook lives in `~/workspace/custom-connectors/custom.zalo/POLLING.md`.

- The Zalo API surface here is adapted from `moken627-hub/hermes-plugin-zalo` v2.2.2 (MIT), which is a Hermes Agent plugin and does NOT run on Muse directly. Only its pure API client was reused: base URL, endpoints, 2000-char limit, long-poll `getUpdates`. The Hermes adapter, its `register(ctx)` entry point and its pairing flow were not copied.

## Connect

- The connection was registered with `credentials.request_api_access` and these details. Reuse them to reconnect.

```json
{
  "provider": "zalo",
  "auth_scheme": "api_key",
  "placement": "url_path_segment:/bot{}",
  "api_hosts": ["bot-api.zaloplatforms.com"]
}
```

- The user creates the bot first at https://bot.zaloplatforms.com and copies its Bot Token (`numeric_id:secret`), then pastes it into the secure form. Never ask for the token in chat.

- Before the first change in a conversation, prove access with a harmless read:

```text
python3 ~/workspace/custom-connectors/custom.zalo/bin/zalo.py getme
```

- The read above was verified on 2026-11-10. It returned `ok: true` with bot `YOUR_BOT_DISPLAY_NAME`, id `YOUR_BOT_ID`, `account_name` `YOUR_BOT_ACCOUNT_NAME`, type `BASIC`, `can_join_groups: true`.

## Credentials

- The registered connection holds the credential. Helpers import `/opt/muse/skills/custom-connector-setup/bin/dynamic_credentials.py`, which returns an `hsurr:` surrogate and places it where the provider reads the key. Muse swaps in the real credential only on an approved request to a registered host.

- Never put a key, token, password or cookie in this doc, a helper, a command argument, an environment variable or a log. Never ask the user to paste one in chat.

- Keep redirects disabled on authenticated requests.

- On a 401 or 403, check the request first. Confirm that the helper attached the credential, that the host is registered and that the placement and scopes match.

- Only when a request that carried the credential is still rejected, call `credentials.request_api_access` with the details above and `"reconnect": true`.

## Check the bot identity

- `getme` is a read that tests the token and returns the bot user object.

```text
python3 ~/workspace/custom-connectors/custom.zalo/bin/zalo.py getme
```

## Read new messages

- `updates` is a read that long-polls for pending updates as JSON. `--timeout` defaults to 30 seconds (the Zalo long-poll timeout).

```text
python3 ~/workspace/custom-connectors/custom.zalo/bin/zalo.py updates --timeout 30
```

- Each update carries `event_name` and a `message` with `message_id`, `from.id`, `from.display_name`, `chat.id`, `chat.chat_type` (`PRIVATE` or `GROUP`) and `text`. The Zalo API has NO offset parameter, unlike Telegram: `getUpdates` takes only `{"timeout": N}` and the server marks fetched updates delivered. There is no offset file for this connector.
- `result` is ONE update object, not a list (official docs; the empty case is normalized to `[]` by the helper). Code consuming `updates` output must accept both shapes — assuming a list silently drops every real message (that bug shipped 2026-11-19 and was fixed in the hook 2026-12-22; see POLLING.md).

- A long-poll with no new messages comes back as `{"ok": false, "description": "Request timeout", "error_code": 408}` after the full timeout — that is the normal empty case, not an error, and the helper normalizes it to `{"ok": true, "result": []}`. Verified 2026-11-10: `updates --timeout 2` waited ~3s and returned an empty result; `updates --timeout 5` waited ~5.9s before the 408.


- **No server-side queue:** Zalo does not retain updates while no
  long-poll is active — a message arriving in a poll gap is lost
  permanently (proven live; see POLLING.md). Capture therefore runs
  in a continuous systemd service (`zalo-poller.service`, program
  `~/workspace/zalo-bridge/zalo_poller.py`, 30s long-polls
  back-to-back, `state/poll.lock` held for its lifetime,
  queue-before-filter with fsync, dedupe, heartbeat), NOT in the
  hook scheduler, which pauses minutes to ~53 min between runs. The
  `zalo-inbox` hook is waker + watchdog only (checks inbox every 5s
  up to 540s, wakes on new message/reminder, heartbeat >90s stale →
  `ensure-poller.sh` revive or degraded fallback poll with the same
  program). Cron `zalo-poller-recovery` every 15 min reinstalls the
  service after VM replacement (worst-case capture window ≤15 min).
  Residual exposure: ~1–2s restart/connect between polls. Webhook
  remains NOT deployed (mutually exclusive with polling;
  retry/retention undocumented). Do not call `updates` manually while
  the service runs — it is the single consumer.

## Send a message

- `send` posts one text message from the bot. Text longer than 2000 chars is split by the helper into sequential 2000-char messages.

```text
python3 ~/workspace/custom-connectors/custom.zalo/bin/zalo.py send --chat-id <chat_id> --text "hello"
```

- `chat_id` is a Zalo chat id STRING, never cast to int. Add `--parse-mode markdown` or `--parse-mode html` only when the text uses that markup.
- `--reply-to <message_id>` passes `reply_to_message_id` to sendMessage so a reply can quote the message being answered. **Unconfirmed:** the official Zalo Bot API docs list only `chat_id` and `text` for sendMessage (no reply parameter), and the hermes-zalo-bot README states the Bot API has no reply-quoting parameters. A live test (2026-11-10 ~15:22) sent a group message with `reply_to_message_id` set and the API returned `ok: true` — tolerated, not rejected — but only a human looking at the group in Zalo can confirm whether it renders as a quoted reply. Group replies therefore ALSO start with the sender's display name, so the group can see who is being answered even if Zalo ignores the reply parameter.

## Send a photo

- `send-photo` sends a photo from a public URL (Zalo takes a URL, not a file upload).

```text
python3 ~/workspace/custom-connectors/custom.zalo/bin/zalo.py send-photo --chat-id <chat_id> --photo-url https://example.com/image.png --caption "caption"
```

- Sending a photo is UNTESTED.

## Send a file

- `send-file` sends a document/file to a 1-1 chat or a group via the official `sendFile` API (present in the official docs by 2026-12-22; it did not exist when this connector was built on 2026-11-10). Two ways, exactly one per call: upload a local file as multipart/form-data (max 50MB), or pass a public HTTPS `file_url` (max 20MB, direct link, default port).

```text
python3 ~/workspace/custom-connectors/custom.zalo/bin/zalo.py send-file --chat-id <chat_id> --file /path/to/bao-cao.pdf --caption "Báo cáo tháng 12"
python3 ~/workspace/custom-connectors/custom.zalo/bin/zalo.py send-file --chat-id <chat_id> --file-url https://example.com/bao-cao.pdf --file-name bao-cao.pdf
```

- `--file-name` sets the display name (max 255 chars); `--caption` max 2000 chars. The helper validates before sending and exits 2 with the reason: missing/empty/oversize file, non-HTTPS URL, caption or file name too long, unsupported extension.
- Accepted extensions only: `.pdf .doc .docx .xls .xlsx .ppt .pptx .odt .ods .odp .rtf .txt .csv .zip .rar .7z .gz .png .jpg .jpeg .gif .webp .mp3 .m4a .aac .wav .mp4 .mov`. The extension of `--file-name` (or of the file/URL name) must be in that list and match the file. API errors: 431 bad `file_url`, 432 unsupported format, 433 over size. Each `sendFile` counts toward the monthly message quota.
- VERIFIED live 2026-12-22, both paths, to the user's DM: local upload returned `ok: true`, `message_type: CHAT_FILE` (message `YOUR_MESSAGE_ID`); `file_url` likewise (message `YOUR_MESSAGE_ID`). Official docs: https://docs.zaloplatforms.com/docs/BOT/apis/sendFile.md

## Bridge state helpers

`sent-check MESSAGE_ID` exits 0 when that message was already answered, 1 when not, 3 on a state error; `sent-mark MESSAGE_ID` records it (flock + fsync, last 5000 kept) in `~/hooks/state/zalo/sent-ids.txt`. `history --chat-id ID [--limit 6]` prints recent Q&A turns for that chat as JSON lines; `history-append --chat-id ID --user TEXT --assistant TEXT` appends one turn (each side truncated to 1000 chars, last 20 kept) under `~/hooks/state/zalo/history/`. Ported from the Telegram bridge 2026-12-22. `send` also accepts `--text-file PATH` instead of `--text` (safer for quotes/shell characters), and every API command exits non-zero when the API answers `ok:false` — `send` stops at the first failed chunk instead of delivering a reply with a hole in it.

## Typing indicator

```text
python3 ~/workspace/custom-connectors/custom.zalo/bin/zalo.py typing --chat-id <chat_id>
```

## Limits

- Text messages are limited to 2000 characters each (the helper splits longer text).
- Zalo Bot Platform free Basic (checked 2026-11-09): 3 bots, each max 50 users, 3,000 messages/month. Group support is Beta: the bot only receives group events when mentioned or when someone replies to its message.
- The bot cannot start a conversation. It can only message a user who messaged it first or a group it was added to.
- No webhook is set on this bot. Do not call `setWebhook` while polling, because webhook and long-polling are mutually exclusive.
- `send-photo` is untested. Sending text is VERIFIED: the listener answered the user's first two DM messages on 2026-11-10 ("ê ku", "kết nối hơi chậm"). `getme` and `updates` are verified (2026-11-10).
- Inbound files are still NOT supported by the Zalo Bot API: documents and videos arrive only as `message.unsupported.received` with no content or download link (verified live 2026-11-10). Images arrive with a photo URL. Outbound files ARE supported since the `sendFile` API appeared (verified live 2026-12-22, see Send a file above) — the bot can now send files, it still cannot receive/read them.

## Related skills

- Use `muse.skill_search` to find other skills and `muse.connector_search` to find other connectors.
