# Zalo polling runbook

## Current design (since 2026-11-19) — hook, not a listener agent

- Hook `zalo-inbox` (script `~/hooks/scripts/zalo-inbox.sh`, every 30s) long-polls `getUpdates`, saves every non-empty batch to `state/queue/` first (Zalo has no offset — the server marks fetched updates delivered), filters with the group rule, and queues qualifying messages to `~/hooks/state/zalo/inbox.jsonl`. A worker wakes ONLY on real messages (or due reminders) and replies via `zalo.py send`. Idle polls cost zero tokens.
- The worker prompt is configured on the hook. It drains the inbox atomically, re-checks the group rule, replies in groups with `--reply-to` + the sender's display name, sends the fixed image/file reply, honours the GitHub-links rule and the ACK rule, dedupes via `sent-ids.txt`, and never calls `getUpdates`.
- Disabled the same day: crons `zalo-poll-replies` (was every 1m) and `zalo-listener-watchdog` (was every 5m); the listener subagent was closed the same day. Definitions kept, restorable.
- Why: the old design burned ~284M tokens/day on the two crons alone (24h before the cutover: zalo-poll-replies 236.8M, watchdog 47.1M), plus the listener's unmetered burn (est. ~3B over ~8.5 days). After the cutover the crons read 0 and one answered message costs ~235k tokens.
- Verified 2026-11-19: dry run (real 25s poll, empty) silent; offline filter test 8 sample updates → 5 queued, 3 ignored; end-to-end self-test — a fabricated inbox entry was answered on the user's Zalo DM ("Hook chạy ok nhé."), 234,905 tokens for that wake, inbox drained, sent-ids recorded.
- Rollback: disable the hook, re-enable the two crons; the watchdog respawns a listener within ~5 minutes. The listener + cron design below is kept as reference.
- Differences from the Telegram hook: no offset (queue files instead), chat_id is a string, dedup by message.message_id, reminders are woken from state/reminders.json, group replies go to anyone who mentions/replies/commands.

- Fix 2026-12-22 (result shape): Zalo `getUpdates` returns ONE update object in `result`, not a list (official docs). The filter written 2026-11-19 assumed a list, coerced a dict to `[]`, and silently discarded every real message while polls looked healthy; fabricated-inbox tests never exercised the real shape. The filter now accepts both a dict and a list, the fresh-batch counter counts a dict as 1, ignored updates are logged with counts, and a non-empty batch the filter parses as zero updates is kept in `state/queue/` as evidence instead of being deleted.
- Upgrade 2026-12-22 (ported from the Telegram bridge P0+P1, live the same day): `send-file` (official `sendFile`, verified both paths — see CONNECTOR.md); queued items carry `quoted` (replied-to message, when Zalo includes it) and an `attempt` counter — at most 3 worker attempts, then `dead-letter.jsonl` with a reason instead of endless requeue; stale processing threshold raised 10m → 30m and the worker touches its processing file during heavy work (the old 10m rule could requeue a live worker and duplicate replies); long-poll 25s → 27s in the 30s cycle; helper exits non-zero on any API `ok:false` (including a bad-token `getUpdates`, which the hook now counts as a poll failure instead of silently filtering), `send` stops at the first failed chunk, `--text-file` added; `sent-check`/`sent-mark` + per-chat `history` (6 turns) so the worker dedupes and has context like Telegram. NOT portable from Telegram: attachment download (Zalo delivers no inbound files), edit-ack progress (no edit API), topics/threads (none on Zalo).

Bot: **YOUR_BOT_DISPLAY_NAME** (`YOUR_BOT_ACCOUNT_NAME`, id `YOUR_BOT_ID`, BASIC, can join groups). Direct polling only, no webhook, no Cloudflare Worker.

## Helper

`python3 ~/workspace/custom-connectors/custom.zalo/bin/zalo.py <command>`

- `getme` — verify the token, prints bot id and names. Verified 2026-11-10: bot YOUR_BOT_DISPLAY_NAME, id YOUR_BOT_ID, BASIC, can join groups.
- `updates [--timeout N]` — long-polls for pending updates as JSON (default 30s). Unlike Telegram there is NO offset: `getUpdates` takes only `{"timeout": N}` and the server marks fetched updates delivered, so the helper keeps no offset file. A poll with no new messages returns error 408 "Request timeout" after the full wait; the helper normalizes that to `{"ok": true, "result": []}`. If the same update is ever delivered twice, the listener must dedup by `message.message_id` (record seen ids in `state/seen.json` — not implemented yet).
- `send --chat-id ID --text TEXT [--parse-mode MODE]` — send text; the helper splits text over 2000 chars into sequential messages.
- `send-photo --chat-id ID --photo-url URL [--caption TEXT]` — send a photo from a public URL.
- `send-file --chat-id ID (--file PATH | --file-url URL) [--file-name NAME] [--caption TEXT]` — send a file: local upload multipart (max 50MB) or public HTTPS URL (max 20MB), supported extensions only. Verified live 2026-12-22 both paths. See CONNECTOR.md "Send a file".
- `typing --chat-id ID` — show the typing indicator.
- `sent-check MESSAGE_ID` / `sent-mark MESSAGE_ID` — dedupe state in `~/hooks/state/zalo/sent-ids.txt` (exit 0 = already answered).
- `history --chat-id ID [--limit 6]` / `history-append --chat-id ID --user TEXT --assistant TEXT` — per-chat Q&A history (last 20 turns kept) in `~/hooks/state/zalo/history/`.

## Realtime listener (started 2026-11-10 ~13:25)

A long-running listener agent loops `updates --timeout 30` and replies immediately, writing its Unix time to `state/heartbeat.txt` each iteration. A 1-minute fallback cron (`zalo-poll-replies`) checks the heartbeat and only polls when it is older than 120 seconds.

## Queue — fetched updates survive a dying listener (added 2026-11-10 ~17:30)

Problem found 2026-11-10 afternoon: the listener died at ~16:54 (a watchdog-spawned run is cut off after ~60 minutes) and two tagged group messages (~16:42 "sai địa bàn", ~16:45 "vercel") never reached the bot. Updates that Zalo delivers but the agent dies before answering are lost forever, because `getUpdates` has no offset — the server marks fetched updates delivered.

Fix: every fetched batch is saved to disk the moment it arrives, before the agent processes it.

- `state/poll-once.sh` — one poll. Runs `zalo.py updates --timeout 30`; if the result is non-empty, writes the raw JSON to `state/queue/<epoch-nanoseconds>.json` first, then prints `UPDATES-QUEUED <file>: <json>`. Prints nothing when empty, `POLL-ERROR ...` on failure. One file per batch, so the writer never races a reader deleting processed files.
- `state/poll-loop.sh` — the realtime loop. Writes the heartbeat each iteration, then runs `poll-once.sh`. The listener runs this as ONE long-running background exec session and processes its stdout lines. Do NOT run `zalo.py updates` inline anymore — the loop is the only poller.
- Listener startup: drain `state/queue/*.json` oldest first (process each batch like a live one, same rules, dedup by `message.message_id` via `state/seen.json`, then `rm -f` the file) BEFORE starting the loop. For each live `UPDATES-QUEUED <file>` line: process, then delete that file. Never delete a queue file before its messages are answered.
- Fallback cron (`zalo-poll-replies`): drains the queue first (step 0.5), then polls via `poll-once.sh`. So a dead listener's fetched-but-unanswered messages get answered by the fallback within a minute.

Honest limits: the queue only saves updates Zalo actually delivered to `getUpdates`. Messages Zalo's Beta servers drop before delivery never arrive and cannot be recovered by any queue — the ~16:42 and ~16:45 messages above were lost that way (0 occurrences in the log while the listener was alive). Also, the heartbeat proves the loop runs, not that the agent processes messages; a stuck agent with a fresh heartbeat would still let files pile up in `state/queue/` — queue depth is the better diagnostic for that.

## If Muse restarts

The listener dies when Muse or its VM restarts. Two safeguards cover
that:

1. **Fallback cron (1 minute).** It reads the heartbeat every minute;
   if the heartbeat is older than 120 seconds, it polls Zalo itself
   and answers. Replies keep working, just slower (within about a
   minute).
2. **Watchdog cron (5 minutes, job `zalo-listener-watchdog`).** It
   checks the heartbeat every 5 minutes; if it is older than 600
   seconds, it spawns a new realtime listener with the same brief.
   **PGREP GUARD (added 2026-11-10 ~17:30):** before anything else it
   runs `pgrep -f 'zalo.py update[s]'` — if any poll process is running,
   the listener is alive and the watchdog does nothing, even if the
   heartbeat looks stale. A running poll process is a stronger liveness
   signal than the heartbeat file, and this stops the double-loop race
   seen 2026-11-10 ~16:52. A spawned listener first checks the heartbeat
   itself: if it is less than 60 seconds old, another listener is already
   alive and it exits at once, so two listeners never poll at the same
   time. **60-MINUTE CAP:** a listener spawned by a scheduled run is cut
   off after ~60 minutes — expected, not a crash; the watchdog respawns a
   new one and the queue above covers the handover gap.

Same design as the Telegram bridge. Verified by test on 2026-11-10:
the live listener was stopped and the heartbeat backdated; the watchdog
respawned it, and the new listener kept polling on its own afterwards.

## Acknowledge first, then do heavy work (user set 2026-11-10 ~15:27)

When a message needs heavy work — reading a file/spreadsheet, web search, long analysis — send a SHORT acknowledgement first (under 10 words, e.g. "Ok, đang xem file, đợi tí nhé"), THEN do the heavy work, then send the result. Never work silently on a heavy task without saying anything, because the user thinks the bot is dead. The ack is also sent with `--reply-to` (in groups) and starts with the sender's name. This rule exists because the listener processes messages one at a time: while it grinds through a big spreadsheet it cannot reply to anything else, so the ack is the only thing that proves it is alive.

## Reply rule — reply TO the message being answered (user set 2026-11-10 ~15:21)

When the bot answers a message in a GROUP, it replies TO that message, not as a standalone message. Two parts:

1. Send with `--reply-to <message_id of the message being answered>` — the helper passes it as `reply_to_message_id` to the API. **Unconfirmed whether Zalo renders it as a quoted reply:** the official Zalo Bot API docs list only `chat_id` and `text` for sendMessage (no reply parameter), and the hermes-zalo-bot README states "the Bot API has no such parameters". A live test (2026-11-10 ~15:22) sent a group message with `reply_to_message_id` set and the API returned `ok: true` — the field is at least tolerated, not rejected — but only someone looking at the group in Zalo can confirm whether it renders as a quoted reply. Awaiting the user's check.
2. Always start a group reply with the sender's display name (e.g. "Hoàng Phương ơi, ...") so the group can see at a glance who is being answered — this part definitely shows, even if Zalo ignores the reply parameter. In the DM, send normally without `--reply-to`.

## Group reply rule — mention-only, enforced by the listener

Same rule as Telegram, and the Zalo Bot API already behaves this way in groups (Beta: the bot only receives group events on @mention or a reply to its message). Reply to a group message only if ANY of these is true: (a) its text contains the bot's account or display name, (b) it is a reply to one of the bot's own messages, (c) it is a command (text starts with '/'). Otherwise ignore it silently. The private DM is unaffected: reply to every message there. The 1-minute fallback cron applies the same rule.

RULE CHANGE (user set 2026-11-10 ~15:17, because many group members were messaging and getting no reply): in GROUPS, the bot now replies to ANYONE who mentions it / replies to it / sends a command — not only the user. The mention-only conditions above are unchanged. The private DM is unchanged: reply only to the user. When answering other group members, answer their question directly; do not volunteer the user's private context or memory.

## Personal GitHub links rule (user set 2026-11-10, because many people use Zalo)

In GROUPS, the bot must NOT read, open, download or process the user's personal GitHub links (github.com/YOUR_USERNAME/... and any GitHub link the user shared), and must NOT ask about them. If anyone in a group asks about the user's personal GitHub links/repos — asking for a link, about a repo's contents, to read code or download files — decline briefly in Vietnamese, WITHOUT sending the link, summarising contents, or reading code. Only in the PRIVATE DM with the user (user_id `YOUR_USER_ID`, "YOUR_NAME") is help with personal GitHub links allowed as normal. Other people's public GitHub links are unaffected. The fallback cron applies the same rule.

## Files — what the bot can and cannot receive

Zalo Bot API does NOT deliver document/video files to bots. A file sent to the bot arrives only as event `message.unsupported.received` with no content and no download link — confirmed live 2026-11-10 (user sent a file in a group and tagged the bot; only the text "@YOUR_BOT_DISPLAY_NAME file này nó gì" arrived, no file) and by independent docs. Images arrive with a photo URL, but the bot does not read them either (see rule below). Outbound is different now: the `sendFile` API exists and `zalo.py send-file` is verified live 2026-12-22 — the bot CAN send files, it still cannot receive/read them. The fixed reply below stays correct for inbound files.

RULE (user set 2026-11-10 ~13:55, wording strengthened ~14:04): when anyone sends an IMAGE or a FILE to the bot (DM with the user, or group when the bot is mentioned), reply ONCE, briefly, in Vietnamese, using exactly this text: "Mình không đọc được ảnh/file này — đây là giới hạn của Zalo, Zalo không gửi nội dung ảnh/file cho bot, không phải mình không biết đọc. Bạn gửi file dạng link công khai (Drive, GitHub...) hoặc dán nội dung ra text nhé." The reply must state clearly that the limitation is Zalo's, not the bot's, so people do not think the bot is dumb. Do not try to read the image, do not ask them to re-send the file or photo. This replaces the earlier wording that suggested sending a photo. Group messages without a mention stay ignored. The fallback cron applies the same rule.

## User

- User: "YOUR_NAME", user_id `YOUR_USER_ID`, DM chat id same (recorded in `state/user.json` 2026-11-10 ~13:27). First two DM messages answered by the listener: "ê ku" and "kết nối hơi chậm" — send is verified working.

## Image/file messages — bot cannot read them (rule 2026-11-10 ~13:55, REPLACES the earlier file wording)

Zalo Bot API delivers NO document/video files to bots (only `message.unsupported.received` with no content/link), and images are also NOT to be read by this listener.

- When someone sends an IMAGE (`message.image.received`) or a FILE (`message.unsupported.received`): in a DM with the user, or in a group when the bot is mentioned / the update is a reply to the bot / a command — reply ONCE, briefly, in Vietnamese, with this EXACT wording: "Mình không đọc được ảnh/file này — đây là giới hạn của Zalo, Zalo không gửi nội dung ảnh/file cho bot, không phải mình không biết đọc. Bạn gửi file dạng link công khai (Drive, GitHub...) hoặc dán nội dung ra text nhé." The point is to make it unmistakably clear the limitation is Zalo's, not the bot's.
- Do NOT try to read the image, do NOT ask them to re-send the file or photo to the bot.
- Group messages without a mention stay ignored, as before.
- Log these the same way as other handled messages, with event_name noted.

## Personal GitHub links rule (user-set 2026-11-10, because Zalo has many people)

- In GROUP: the bot must NOT read, open, download or process the user's personal GitHub links (github.com/YOUR_USERNAME/... and any GitHub link the user has shared), and must NOT ask about them. If anyone in a group asks about the user's personal GitHub link/repo — asking for the link, asking about repo contents, asking to read code or download files — refuse briefly in Vietnamese, WITHOUT sending the link, WITHOUT summarizing contents, WITHOUT reading code.
- In a PRIVATE DM with the user (user_id YOUR_USER_ID, "YOUR_NAME", chat_id same as user_id): personal GitHub links are handled normally, this restriction does not apply.
- This rule covers ONLY the user's personal GitHub links. Other public GitHub links are handled normally.
- The group mention-only rule above still applies.

## Polling job (every 1 minute — FALLBACK ONLY)

Step 0 of every run: read `state/heartbeat.txt`; if its Unix time is less than 120 seconds old, the listener is alive — finish silently and do nothing. Only when the file is missing or older than 120 seconds, run the steps below.

1. Run `updates --timeout 30` and read the returned updates.
2. For each update with a `message.text`: in groups, act on messages from anyone meeting the tag rule above; in the DM, only act on messages from the user. Ignore DMs from anyone else, and ignore non-text updates.
3. When replying in a group, reply TO the message being answered: send with `--reply-to <its message_id>` and start the reply text with the sender's display name. In the DM, send normally.
3. Answer as Muse, with the user's full context from memory. Reply with `send` to the same `chat.id`. Keep replies short; the helper splits anything over 2000 chars.
4. If `getme` or `updates` returns 401/403, stop and report it — do not retry the same call unchanged. The token may need reconnecting.

## Notes

- No webhook is set on this bot, so `getUpdates` works. Do not call `setWebhook` — it would stop `getUpdates` from returning updates.
- In groups the bot only sees messages that mention it or are commands, unless the group's settings change.
- This bot does no mail work. The mail-code Worker (`resend-code-filter`) is separate and must not be touched by this bridge.
- Only one active `getUpdates` consumer: the parent must STOP calling `updates` manually while the listener runs, and read the listener log instead (same 409 lesson as Telegram).

## No server-side queue: messages sent while no long-poll is active are lost (proven live)

Two user DMs sent during a 260s hook-scheduler gap (14:26:06–14:30:26, no poll running) never arrived: the first poll after the gap ran the full timeout with total=0, and every later poll was empty, while messages sent during an active poll returned early with total=1 (14:19/14:20/14:21, and "1" at 14:33:56 in 1.9s). Conclusion: Zalo getUpdates does not retain/queue updates for a bot that is not currently long-polling (unlike Telegram's offset queue); a message arriving in a poll gap is gone permanently. The hook scheduler pauses minutes to ~50min between runs (151 gaps >60s in 18–22/12 log, ~53% poll coverage; Telegram hook gaps at the same times, restarts cluster at :37:44/:26:55 — runtime throttling, not the script).

Fix same day: `zalo-inbox.sh` now loops long-polls back-to-back inside one run for up to 540s (ZALO_LOOP_BUDGET_S, script timeout 600s), waking immediately on a qualifying message; dry runs stay single-iteration. Remaining exposure is only the gap between a run ending (wake/budget) and the next run starting. Same precedent earlier: two group messages lost while the listener was dead.

## Anti-message-loss redesign: capture decoupled from waking

Capture no longer depends on the hook scheduler. A systemd service
`zalo-poller.service` (canonical unit + program in
`~/workspace/zalo-bridge/`: `zalo_poller.py`, `zalo-poller.service`,
`ensure-poller.sh`) long-polls `getUpdates --timeout 30` back-to-back
forever, holds `state/poll.lock` for its lifetime (single consumer;
exits 75 if held, `Restart=always` retries every 2s), saves each
non-empty batch to `state/queue/` (fsync) before filtering with the
exact old hook rules, appends qualifying messages to
`~/hooks/state/zalo/inbox.jsonl` under `inbox.lock` with dedupe vs
sent-ids/seen/inbox, deletes the queue file only after filtering, and
keeps unparseable batches. Zero sleep after empty/batch/502/504;
error backoff 1s→5s cap; auth 401/403 backoff to 60s cap. Heartbeat
`state/heartbeat.txt` + `~/workspace/zalo-bridge/last-poll-ok.txt`
every iteration; bounded log `~/workspace/zalo-bridge/poller.log`.

The `zalo-inbox` hook (15s interval) is now waker + watchdog only: it
loops ≤540s checking inbox every 5s (new arrivals wake immediately,
unchanged backlog re-wakes after 180s), reminders (120s throttle),
and heartbeat staleness >90s → runs `ensure-poller.sh` (≤1 attempt/
60s), wakes `zalo-poll-error` (1h throttle) if capture stays dead,
and meanwhile runs the same poller program as a degraded fallback
for the rest of the run (flock-guarded, never a second consumer).
Stale processing requeue (30m/attempt 3/dead-letter) stays in the
hook. Worker prompt unchanged. Cron `zalo-poller-recovery` (15m)
runs ensure and reports only on failure — this is also the VM-
replacement recovery path (/etc is volatile; canonical files in
~/workspace survive, ensure reinstalls the unit; worst case capture
is down until the first recovery cron or hook watchdog run after
boot, ≤15m, and messages in that window are lost — Zalo does not
queue).

Cutover: service installed while the old hook held the
lock (poller exit-75 restart-looped, hook kept capturing); hook
disabled so its current run finished without a successor grabbing
the lock; service took over; hook updated to waker, dry-run silent,
re-enabled. Sampler (0.5s) longest no-poll stretch across cutover:
1.1s. Kill -9 restart: new MainPID in ~2.1s. Exposure before: hook
runs ≤540s then scheduler gaps up to ~53min (~53% coverage measured
18–22/12). After: continuous poll; residual gaps are restart windows
(~2s) and the ~1s helper-spawn/connection setup between 30s polls.

Rollback: `systemctl disable --now zalo-poller.service`, restore the
old polling hook script (repo `hooks/zalo-inbox.sh` pre-redesign),
set hook interval back to 30s, disable cron `zalo-poller-recovery`.
Webhook option remains NOT deployed (mutually exclusive with
polling; retry/retention undocumented).

## Heavy work delegates to a subagent (like Muse web chat)

The worker answers light messages inline and delegates heavy work
(image generation, research, file building, >~30s) to a background
subagent after a short ack, so later messages are answered meanwhile.
Ownership: worker writes `delegated-<message_id>.jsonl` lease record
in `~/hooks/state/zalo/` before ack+spawn; subagent touches it while
working, sends the final result itself, then sent-mark +
history-append, then deletes the record. Ack is never sent-marked.
If the subagent dies, the record goes stale after 30m and the waker
requeues attempt+1 (dead-letter at cap); sent-check prevents a
duplicate final answer. Light replies may overtake heavy results.

## Light-reply fast path (worker latency)

Receipt was fast but trivial replies took 28-66s (measured
2026-12-22): each sequential worker tool call costs a full model
turn, while helper calls themselves take <=1.3s (API) / ~0.14s
(local). The worker prompt now requires exactly two tool calls for a
single light message: `zalo.py prep` (atomic drain + already-sent +
history in one process) then `zalo.py reply` (send + sent-mark +
history-append in one process, stdin JSON, no typing indicator, no
MEMORY/connector re-reads — context already carries them). Acks use
`reply --no-mark`. Expected receipt-to-reply: agent startup +
2 model turns + ~1.3s API, roughly 10-20s instead of 28-66s; the
remaining floor is agent startup/model turn time, not the bridge.

Follow-up (same day): a 50s light reply despite two tool calls showed
the two model turns themselves dominate (13s + 32s; the second was
inflated by the worker writing a timestamp wrapper script). `prep`
now returns only 3 history turns truncated to 300 chars/side (stored
history untouched), the worker prompt is trimmed, and it forbids
commentary between tool calls and wrapper/timestamp scripts around
`reply`. Median light reply that afternoon was ~16s; the floor is
model-turn time, not helper or receipt latency.
