#!/usr/bin/env bash
# Zalo inbox waker + watchdog (hook script for the YOUR_BOT_DISPLAY_NAME bridge).
#
# Capture and waking are DECOUPLED. A continuous systemd service
# (zalo-poller.service, program ~/workspace/zalo-bridge/zalo_poller.py)
# long-polls getUpdates back-to-back, filters with the bridge rules,
# and appends qualifying messages to inbox.jsonl. Why: Zalo does NOT
# retain updates while no long-poll is active (proven live —
# messages sent during a 260s hook-scheduler gap never arrived), and
# the hook scheduler pauses minutes to ~53 min between runs, so
# capture must not depend on it. This hook no longer polls in the
# normal path. It loops for up to ZALO_LOOP_BUDGET_S (default 540s,
# inside the 600s script timeout) checking every 5s:
#   - inbox non-empty        -> wake zalo-message / zalo-backlog
#   - reminders due          -> wake zalo-reminder (throttled 120s)
#   - poller heartbeat stale -> run ensure-poller.sh (bounded: at most
#     one attempt per 60s); if capture is still dead afterwards, wake
#     zalo-poll-error (throttled 1h) and, as a degraded fallback, run
#     the poller program itself for the rest of this run so capture
#     continues while the hook is alive. The fallback is the SAME
#     program the service runs (one filter implementation), guarded by
#     the same poll.lock flock, so there is never a second consumer.
# Stale processing/delegated-file requeue (30m, attempt cap 3,
# dead-letter) stays here — the waker is the only place that logic
# lives. delegated-<message_id>.jsonl is the lease record for heavy
# work the worker handed to a subagent; the subagent touches it while
# working and deletes it after final delivery + sent-mark.
#
# Dry runs (HATCH_HOOK_DRY_RUN=1) do a single read-only check: no
# wake, no ensure/restart, no fallback, no state writes at all.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

ZALO_STATE="${ZALO_STATE_DIR:-$HOME/workspace/custom-connectors/custom.zalo/state}"
BRIDGE_DIR="${ZALO_BRIDGE_DIR:-$HOME/workspace/zalo-bridge}"
HOOK_DIR="${ZALO_HOOK_STATE_DIR:-$HOME/hooks/state/zalo}"
INBOX="$HOOK_DIR/inbox.jsonl"
INBOX_LOCK="$HOOK_DIR/inbox.lock"
DEAD_LETTER="$HOOK_DIR/dead-letter.jsonl"
LAST_WAKE="$HOOK_DIR/last-wake.txt"
LAST_WAKE_SIG="$HOOK_DIR/last-wake-sig.txt"
LAST_REMINDER_WAKE="$HOOK_DIR/last-reminder-wake.txt"
LAST_ENSURE="$HOOK_DIR/last-ensure-attempt.txt"
LAST_ALERT="$HOOK_DIR/last-poll-alert.txt"
HEARTBEAT="$ZALO_STATE/heartbeat.txt"
REMINDERS_JSON="$ZALO_STATE/reminders.json"
ENSURE_BIN="${ZALO_ENSURE_BIN:-$BRIDGE_DIR/ensure-poller.sh}"
DRY="${HATCH_HOOK_DRY_RUN:-0}"
# Identity config comes from the environment (hook definition env).
# There are deliberately no placeholder defaults: the old
# YOUR_USER_ID/YOUR_BOT_* defaults passed every non-empty check, so a
# fresh install looked healthy while the DM filter matched nobody and
# every message was silently dropped.
export ZALO_USER_ID="${ZALO_USER_ID:-}"
export ZALO_BOT_NAMES="${ZALO_BOT_NAMES:-}"
export ZALO_BOT_ID="${ZALO_BOT_ID:-}"

now_s() { date +%s; }
read_epoch() { local v=0; [ -f "$1" ] && v=$(cat "$1" 2>/dev/null || echo 0); case "$v" in ''|*[!0-9]*) v=0;; esac; echo "$v"; }

FALLBACK_PID=""
cleanup_fallback() {
  if [ -n "$FALLBACK_PID" ] && kill -0 "$FALLBACK_PID" 2>/dev/null; then
    kill "$FALLBACK_PID" 2>/dev/null || true
    wait "$FALLBACK_PID" 2>/dev/null || true
  fi
}
trap cleanup_fallback EXIT

if [ "$DRY" != "1" ]; then
  mkdir -p "$HOOK_DIR" "$ZALO_STATE/queue"
  for proc in "$HOOK_DIR"/processing-*.jsonl "$HOOK_DIR"/delegated-*.jsonl; do
    [ -f "$proc" ] || continue
    age=$(( $(now_s) - $(stat -c %Y "$proc") ))
    if [ "$age" -gt 1800 ]; then
      REQUEUE_SUMMARY="$(python3 - "$proc" "$INBOX" "$DEAD_LETTER" "$INBOX_LOCK" <<'PYEOF'
import fcntl, json, os, sys, time
proc_path, inbox_path, dead_path, lock_path = sys.argv[1:5]
requeued = dead = 0
with open(lock_path, "w") as lock_f:
    fcntl.flock(lock_f, fcntl.LOCK_EX)
    # Re-check staleness under the lock: the shell checked the age
    # before spawning us, and a live subagent may have touched its
    # lease since. Requeueing a live lease duplicates the work.
    try:
        if time.time() - os.stat(proc_path).st_mtime <= 1800:
            print(json.dumps({"requeued": 0, "dead": 0, "skipped": "lease touched"}))
            sys.exit(0)
    except OSError:
        print(json.dumps({"requeued": 0, "dead": 0, "skipped": "lease gone"}))
        sys.exit(0)
    # Dedupe against what is already queued or already answered: a
    # subagent that delivered but died before deleting its lease, or
    # an item already requeued by an earlier pass, must not be queued
    # a second time.
    known_ids = set()
    hook_dir = os.path.dirname(inbox_path)
    try:
        known_ids.update(
            ("message_id", line.strip()) for line in
            open(os.path.join(hook_dir, "sent-ids.txt"), encoding="utf-8")
            if line.strip())
    except OSError:
        pass
    try:
        for line in open(inbox_path, encoding="utf-8"):
            try:
                queued = json.loads(line)
            except ValueError:
                continue
            if isinstance(queued, dict):
                if queued.get("message_id") is not None:
                    known_ids.add(("message_id", str(queued["message_id"])))
    except OSError:
        pass
    try:
        lines = open(proc_path, encoding="utf-8").read().splitlines()
    except OSError:
        lines = []
    for line in lines:
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            item = {"raw": line[:2000]}
        if not isinstance(item, dict):
            item = {"raw": str(item)[:2000]}
        item_ids = {("message_id", str(item["message_id"]))} \
            if item.get("message_id") is not None else set()
        if item_ids & known_ids:
            continue  # already queued or already answered
        known_ids.update(item_ids)
        attempt = item.get("attempt", 0)
        attempt = attempt + 1 if isinstance(attempt, int) else 1
        item["attempt"] = attempt
        if attempt >= 3:
            item["dead_reason"] = "stale processing file, attempts exhausted"
            item["dead_at"] = int(time.time())
            with open(dead_path, "a", encoding="utf-8") as out:
                out.write(json.dumps(item, ensure_ascii=False) + "\n")
                out.flush(); os.fsync(out.fileno())
            dead += 1
        else:
            with open(inbox_path, "a", encoding="utf-8") as out:
                out.write(json.dumps(item, ensure_ascii=False) + "\n")
                out.flush(); os.fsync(out.fileno())
            requeued += 1
    try:
        os.unlink(proc_path)
    except OSError:
        pass
print(json.dumps({"requeued": requeued, "dead": dead}))
PYEOF
)" || REQUEUE_SUMMARY='{"requeued":0,"dead":0,"error":"requeue failed"}'
      log "zalo requeued stale processing file" "{\"file\": \"$(basename "$proc")\", \"age_s\": $age, \"summary\": $REQUEUE_SUMMARY}"
    fi
  done
fi

if [ -z "$ZALO_USER_ID" ] || [ -z "$ZALO_BOT_NAMES" ]; then
  log "zalo config missing" '{"error": "ZALO_USER_ID and ZALO_BOT_NAMES must be set in the hook environment"}'
  silent "zalo config missing: ZALO_USER_ID/ZALO_BOT_NAMES not set"
fi

LOOP_BUDGET_S="${ZALO_LOOP_BUDGET_S:-540}"
CHECK_INTERVAL_S="${ZALO_CHECK_INTERVAL_S:-5}"
STALE_S="${ZALO_HEARTBEAT_STALE_S:-90}"
# Non-numeric tuning env would break arithmetic/sleep under set -e and
# kill the waker; fall back to defaults instead.
case "$LOOP_BUDGET_S" in ''|*[!0-9]*) LOOP_BUDGET_S=540 ;; esac
case "$CHECK_INTERVAL_S" in ''|*[!0-9]*) CHECK_INTERVAL_S=5 ;; esac
case "$STALE_S" in ''|*[!0-9]*) STALE_S=90 ;; esac
[ "$CHECK_INTERVAL_S" -ge 1 ] || CHECK_INTERVAL_S=5
[ "$DRY" = "1" ] && LOOP_BUDGET_S=0
LOOP_DEADLINE=$(( $(now_s) + LOOP_BUDGET_S ))
PENDING_ALERT=""

while true; do
  now=$(now_s)
  inbox_count=0
  inbox_sig=""
  if [ -f "$INBOX" ]; then
    inbox_count=$(awk 'END{print NR+0}' "$INBOX")
    # Inode included: prep drains by renaming the inbox away, so a
    # new inbox with the same size/count in the same second is still
    # a different file and must wake immediately, not after 180s.
    inbox_sig="$(stat -c %i "$INBOX"):$(stat -c %Y "$INBOX"):$(stat -c %s "$INBOX"):$inbox_count"
  fi
  if [ "$inbox_count" -gt 0 ]; then
    last_wake=$(read_epoch "$LAST_WAKE")
    last_sig=""
    [ -f "$LAST_WAKE_SIG" ] && last_sig=$(cat "$LAST_WAKE_SIG" 2>/dev/null || echo "")
    wake_reason=""
    if [ "$inbox_sig" != "$last_sig" ]; then
      wake_reason="zalo-message"
    elif [ $(( now - last_wake )) -gt 180 ]; then
      wake_reason="zalo-backlog"
    fi
    if [ -n "$wake_reason" ]; then
      preview=$(python3 -c "
import json, sys
try:
    first = open(sys.argv[1], encoding='utf-8').readline()
    print(json.dumps(json.loads(first).get('text', '')[:200], ensure_ascii=False))
except Exception:
    print('\"\"')
" "$INBOX" 2>/dev/null || echo '""')
      if [ "$DRY" = "1" ]; then
        silent "dry run: would wake $wake_reason for $inbox_count queued zalo message(s)"
      fi
      now_s > "$LAST_WAKE"
      printf '%s' "$inbox_sig" > "$LAST_WAKE_SIG"
      log "zalo waker waking" "{\"reason\": \"$wake_reason\", \"queued\": $inbox_count}"
      wake "$wake_reason" "{\"queued\": $inbox_count, \"preview\": $preview}"
    fi
  fi

  last_reminder_wake=$(read_epoch "$LAST_REMINDER_WAKE")
  if [ $(( now - last_reminder_wake )) -gt 120 ]; then
    reminders_due=$(python3 -c "
import json, sys, time
try:
    items = json.load(open(sys.argv[1]))
    # Only a real numeric due counts: a reminder missing 'due' used
    # to default to 0 and count as due forever, waking every 120s.
    print(sum(1 for r in items if isinstance(r, dict)
              and isinstance(r.get('due'), (int, float))
              and 0 < r['due'] <= time.time()))
except Exception:
    print(0)
" "$REMINDERS_JSON" 2>/dev/null || echo 0)
    if [ "${reminders_due:-0}" -gt 0 ]; then
      if [ "$DRY" = "1" ]; then
        silent "dry run: would wake zalo-reminder for $reminders_due due reminder(s)"
      fi
      now_s > "$LAST_REMINDER_WAKE"
      wake "zalo-reminder" "{\"due_count\": $reminders_due}"
    fi
  fi

  heartbeat_age=$(( now - $(read_epoch "$HEARTBEAT") ))
  fallback_alive=0
  if [ -n "$FALLBACK_PID" ] && kill -0 "$FALLBACK_PID" 2>/dev/null; then
    fallback_alive=1
  fi
  if [ "$heartbeat_age" -gt "$STALE_S" ] && [ "$fallback_alive" = "0" ]; then
    if [ "$DRY" = "1" ]; then
      silent "dry run: poller heartbeat stale (${heartbeat_age}s), would run ensure-poller"
    fi
    last_ensure=$(read_epoch "$LAST_ENSURE")
    if [ $(( now - last_ensure )) -ge 60 ]; then
      now_s > "$LAST_ENSURE"
      ensure_out="$("$ENSURE_BIN" 2>&1)" && ensure_rc=0 || ensure_rc=$?
      log "zalo ensure-poller attempt" "{\"rc\": $ensure_rc, \"heartbeat_age_s\": $heartbeat_age, \"output\": $(printf '%s' "$ensure_out" | tail -c 300 | jq -Rs .)}"
      heartbeat_age=$(( $(now_s) - $(read_epoch "$HEARTBEAT") ))
      if [ "$ensure_rc" != "0" ] && [ "$heartbeat_age" -gt "$STALE_S" ]; then
        remaining=$(( LOOP_DEADLINE - $(now_s) ))
        if [ "$remaining" -gt 2 ]; then
          ZALO_STATE_DIR="$ZALO_STATE" ZALO_HOOK_STATE_DIR="$HOOK_DIR" \
          ZALO_BRIDGE_DIR="$BRIDGE_DIR" \
            python3 "$BRIDGE_DIR/zalo_poller.py" \
              --max-runtime-s "$remaining" >>"$BRIDGE_DIR/poller.log" 2>&1 &
          FALLBACK_PID=$!
          sleep 1
          if kill -0 "$FALLBACK_PID" 2>/dev/null; then
            log "zalo degraded fallback polling started" "{\"pid\": $FALLBACK_PID, \"max_runtime_s\": $remaining}"
          else
            wait "$FALLBACK_PID" 2>/dev/null && fb_rc=0 || fb_rc=$?
            log "zalo degraded fallback exited immediately" "{\"rc\": $fb_rc}"
            FALLBACK_PID=""
          fi
        fi
        if [ -n "$FALLBACK_PID" ]; then
          PENDING_ALERT="{\"heartbeat_age_s\": $heartbeat_age, \"ensure_rc\": $ensure_rc, \"fallback\": true, \"error\": $(printf '%s' "$ensure_out" | tail -c 300 | jq -Rs .)}"
          log "zalo poll-error alert deferred (fallback capturing)" "$PENDING_ALERT"
        else
          last_alert=$(read_epoch "$LAST_ALERT")
          if [ $(( $(now_s) - last_alert )) -gt 3600 ]; then
            now_s > "$LAST_ALERT"
            wake "zalo-poll-error" "{\"heartbeat_age_s\": $heartbeat_age, \"ensure_rc\": $ensure_rc, \"error\": $(printf '%s' "$ensure_out" | tail -c 300 | jq -Rs .)}"
          fi
        fi
      fi
    fi
  fi

  if [ "$DRY" = "1" ]; then
    silent "dry run: inbox empty, heartbeat age ${heartbeat_age}s"
  fi
  if [ "$(now_s)" -ge "$LOOP_DEADLINE" ]; then
    if [ -n "$PENDING_ALERT" ]; then
      last_alert=$(read_epoch "$LAST_ALERT")
      if [ $(( $(now_s) - last_alert )) -gt 3600 ]; then
        now_s > "$LAST_ALERT"
        wake "zalo-poll-error" "$PENDING_ALERT"
      fi
    fi
    silent "zalo waker: no new messages (heartbeat age ${heartbeat_age}s)"
  fi
  sleep "$CHECK_INTERVAL_S"
done
