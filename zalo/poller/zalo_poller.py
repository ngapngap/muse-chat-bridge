#!/usr/bin/env python3
"""Continuous Zalo getUpdates capture for the YOUR_BOT_DISPLAY_NAME bridge.

Why this exists (proven live): Zalo getUpdates does NOT retain
updates while no long-poll is active — a message arriving in a poll gap
is lost permanently (no offset, no server queue). Capture therefore
must not depend on the Muse hook scheduler, which pauses minutes to
~53 min between runs. This program runs as a systemd service
(zalo-poller.service) and long-polls back-to-back forever; the
zalo-inbox hook is now only a waker + watchdog that wakes a worker
when the inbox is non-empty and revives this service if it dies.

Single consumer: the process holds flock on state/poll.lock for its
whole lifetime and exits (code 75) if the lock is already held — the
service's Restart=always retries until the other consumer (old hook
run, or the hook's degraded fallback) releases it. Never run two
copies against the same state dir.

Durability: every non-empty batch is written to state/queue/ (fsync)
BEFORE filtering, because Zalo marks fetched updates delivered and
there is no offset to re-fetch them. The queue file is deleted only
after its messages were filtered into the inbox (append under
inbox.lock, fsync, dedupe by message_id against sent-ids.txt,
seen.json and the inbox itself — all read under the same lock so a
worker draining the inbox cannot race the dedupe check). A non-empty
batch that cannot be parsed is KEPT in the queue and logged once per
process, never deleted: it may be the only copy of a delivered
message. Leftover queue files are drained on startup and after every
poll.

Filter rules are EXACTLY the ones the zalo-inbox hook used before this
split: DM only from the owner; groups only on bot-name mention,
command, reply reference, or image/unsupported media event.

Backoff: zero sleep after an empty poll (408), a delivered batch, or
a gateway 502/504; other errors back off 1s doubling to a 5s cap;
auth errors (401/403) back off to a 60s cap so a dead token is not
hammered. Heartbeat (state/heartbeat.txt) and last-poll-ok are
written every iteration.

Configuration is by environment (no ids or secrets in this file):
  ZALO_USER_ID          owner user id (required)
  ZALO_BOT_NAMES        comma-separated bot display/account names (required)
  ZALO_BOT_ID           bot account id (optional; makes group
                        reply-to-bot detection exact instead of by name)
  ZALO_HELPER           path to zalo.py (default: connector bin)
  ZALO_STATE_DIR        connector state dir (queue/, poll.lock, heartbeat)
  ZALO_HOOK_STATE_DIR   hook state dir (inbox.jsonl, sent-ids.txt)
  ZALO_BRIDGE_DIR       this program's dir (log, last-poll-ok)
  ZALO_POLL_TIMEOUT_S   long-poll timeout, default 30

Modes:
  (default)             poll forever (systemd service)
  --max-runtime-s N     stop after N seconds (hook degraded fallback)
  --drain-only          drain the queue once and exit (tests/ops)
"""

import argparse
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
LOG_MAX_BYTES = 1024 * 1024


class Config:
    def __init__(self):
        self.user_id = os.environ.get("ZALO_USER_ID", "").strip()
        self.bot_names = tuple(
            n.strip() for n in os.environ.get("ZALO_BOT_NAMES", "").split(",")
            if n.strip())
        self.helper = os.environ.get(
            "ZALO_HELPER",
            str(HOME / "workspace/custom-connectors/custom.zalo/bin/zalo.py"))
        self.state_dir = Path(os.environ.get(
            "ZALO_STATE_DIR",
            str(HOME / "workspace/custom-connectors/custom.zalo/state")))
        self.hook_dir = Path(os.environ.get(
            "ZALO_HOOK_STATE_DIR", str(HOME / "hooks/state/zalo")))
        self.bridge_dir = Path(os.environ.get(
            "ZALO_BRIDGE_DIR", str(HOME / "workspace/zalo-bridge")))
        self.bot_id = os.environ.get("ZALO_BOT_ID", "").strip()
        try:
            self.poll_timeout = int(os.environ.get("ZALO_POLL_TIMEOUT_S", "30"))
        except ValueError:
            self.poll_timeout = 30
        # Zalo long-poll is ~30s; a 0/negative/huge value would spin
        # or hang capture, so clamp instead of trusting the env.
        self.poll_timeout = max(5, min(60, self.poll_timeout))

    @property
    def queue_dir(self):
        return self.state_dir / "queue"

    @property
    def poll_lock(self):
        return self.state_dir / "poll.lock"

    @property
    def heartbeat(self):
        return self.state_dir / "heartbeat.txt"

    @property
    def seen_json(self):
        return self.state_dir / "seen.json"

    @property
    def inbox(self):
        return self.hook_dir / "inbox.jsonl"

    @property
    def inbox_lock(self):
        return self.hook_dir / "inbox.lock"

    @property
    def sent_ids(self):
        return self.hook_dir / "sent-ids.txt"

    @property
    def log_file(self):
        return self.bridge_dir / "poller.log"

    @property
    def last_poll_ok(self):
        return self.bridge_dir / "last-poll-ok.txt"


def log(cfg, message):
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} pid={os.getpid()} {message}"
    print(line, flush=True)  # journal
    try:
        cfg.bridge_dir.mkdir(parents=True, exist_ok=True)
        if cfg.log_file.exists() and cfg.log_file.stat().st_size > LOG_MAX_BYTES:
            os.replace(cfg.log_file, str(cfg.log_file) + ".1")
        with open(cfg.log_file, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass  # journal still has it; never die over the log file


def write_epoch(path):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = str(path) + f".tmp{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(str(int(time.time())) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError:
        pass


def fsync_dir(path):
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def parse_results(data):
    """Return the update list, or raise ValueError if unparseable.

    Zalo getUpdates returns ONE update object in "result", not a list
    (official docs, verified live). Accept both shapes. A
    non-empty result that yields zero updates is an unknown shape —
    raise so the caller keeps the queue file instead of deleting the
    only copy of a delivered message.
    """
    if not isinstance(data, dict) or not data.get("ok"):
        desc = data.get("description") if isinstance(data, dict) else None
        raise ValueError(f"zalo api not ok: {str(desc)[:200]}")
    result = data.get("result", [])
    if isinstance(result, dict):
        results = [result] if result else []
    elif isinstance(result, list):
        results = result
    else:
        raise ValueError(f"unknown result shape: {type(result).__name__}")
    if result and not results:
        raise ValueError("non-empty result parsed as zero updates")
    return results


def filter_updates(cfg, results, seen):
    """Apply the bridge filter rules. Returns qualifying inbox items.

    `seen` is mutated: ids of qualifying items are added so a duplicate
    inside the same batch is queued once.
    """
    qualifying = []
    for upd in results:
        if not isinstance(upd, dict):
            continue
        msg = upd.get("message")
        if not isinstance(msg, dict):
            continue
        mid = msg.get("message_id")
        if not mid or mid in seen or str(mid) in seen:
            continue
        event = upd.get("event_name", "")
        chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
        chat_id = chat.get("id")
        chat_type = chat.get("chat_type", "")
        frm = msg.get("from") if isinstance(msg.get("from"), dict) else {}
        from_id = frm.get("id")
        from_name = frm.get("display_name", "")
        text = msg.get("text") if isinstance(msg.get("text"), str) else ""
        is_dm = (chat_type == "PRIVATE") or (chat_id == cfg.user_id)
        if is_dm:
            if from_id != cfg.user_id:
                continue
        else:
            # Group: mention, command, or a reply TO THE BOT. Any
            # reply used to qualify, so members replying to each
            # other triggered the bot; any image/file did too, so
            # every group photo got the "cannot read" reply. Media
            # now qualifies in DM only (handled above); in a group it
            # needs a mention/command like everything else.
            rtm0 = msg.get("reply_to_message") or msg.get("quoted_message")
            reply_to_bot = False
            if isinstance(rtm0, dict):
                q_from = rtm0.get("from") if isinstance(
                    rtm0.get("from"), dict) else {}
                if cfg.bot_id and str(q_from.get("id")) == cfg.bot_id:
                    reply_to_bot = True
                elif q_from.get("display_name") in cfg.bot_names:
                    reply_to_bot = True
            mentioned = any(name in text for name in cfg.bot_names)
            is_command = text.startswith("/")
            if not (mentioned or is_command or reply_to_bot):
                continue
        reply_to = None
        quoted = None
        rtm = msg.get("reply_to_message") or msg.get("quoted_message")
        if isinstance(rtm, dict):
            reply_to = rtm.get("message_id")
            q_from = rtm.get("from") if isinstance(rtm.get("from"), dict) else {}
            quoted = {
                "message_id": rtm.get("message_id"),
                "from_id": q_from.get("id"),
                "from_name": q_from.get("display_name", ""),
                "text": rtm.get("text") if isinstance(rtm.get("text"), str) else "",
            }
        elif msg.get("reply_to_message_id"):
            reply_to = msg.get("reply_to_message_id")
        qualifying.append({
            "message_id": mid,
            "chat_id": chat_id,
            "chat_type": chat_type,
            "from_id": from_id,
            "from_name": from_name,
            "text": text,
            "event_name": event,
            "reply_to_message_id": reply_to,
            "quoted": quoted,
            "attempt": 0,
        })
        seen.add(mid)
        seen.add(str(mid))
    return qualifying


def read_seen(cfg):
    """Ids already answered or queued. Caller holds inbox.lock."""
    seen = set()
    try:
        seen.update(line.strip() for line in
                    cfg.sent_ids.read_text(encoding="utf-8").splitlines()
                    if line.strip())
    except OSError:
        pass
    try:
        stored = json.loads(cfg.seen_json.read_text(encoding="utf-8"))
        if isinstance(stored, list):
            seen.update(str(x) for x in stored)
    except (OSError, ValueError):
        pass
    try:
        for line in cfg.inbox.read_text(encoding="utf-8").splitlines():
            try:
                seen.add(json.loads(line).get("message_id"))
            except ValueError:
                pass
    except OSError:
        pass
    seen.discard(None)
    return seen


def process_queue_file(cfg, path):
    """Filter one queue file into the inbox.

    Returns a summary dict. Raises ValueError/OSError when the batch
    cannot be processed — the caller keeps the file in that case.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    results = parse_results(data)
    cfg.hook_dir.mkdir(parents=True, exist_ok=True)
    with open(cfg.inbox_lock, "w") as lock_f:
        fcntl.flock(lock_f, fcntl.LOCK_EX)
        seen = read_seen(cfg)
        qualifying = filter_updates(cfg, results, seen)
        if qualifying:
            with open(cfg.inbox, "a", encoding="utf-8") as out:
                for item in qualifying:
                    out.write(json.dumps(item, ensure_ascii=False) + "\n")
                out.flush()
                os.fsync(out.fileno())
            # Persist queued ids to seen.json (capped): once the
            # worker drains the inbox, inbox+sent-ids no longer cover
            # an item that is being processed but not yet answered,
            # so a reprocessed queue file could queue it twice.
            try:
                stored = json.loads(
                    cfg.seen_json.read_text(encoding="utf-8"))
                if not isinstance(stored, list):
                    stored = []
            except (OSError, ValueError):
                stored = []
            for item in qualifying:
                mid = str(item["message_id"])
                if mid not in stored:
                    stored.append(mid)
            stored = stored[-5000:]
            cfg.state_dir.mkdir(parents=True, exist_ok=True)
            tmp = str(cfg.seen_json) + f".tmp{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(stored))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, cfg.seen_json)
    return {
        "total": len(results),
        "qualifying": len(qualifying),
        "ignored": len(results) - len(qualifying),
        "preview": qualifying[0]["text"][:200] if qualifying else "",
    }


_kept_logged = set()


def drain_queue(cfg):
    """Process every queue file oldest first; keep unparseable ones."""
    totals = {"files": 0, "total": 0, "qualifying": 0, "ignored": 0, "kept": 0}
    try:
        files = sorted(cfg.queue_dir.glob("*.json"))
    except OSError:
        return totals
    for path in files:
        try:
            summary = process_queue_file(cfg, path)
        except (ValueError, OSError) as exc:
            totals["kept"] += 1
            if path.name not in _kept_logged:
                _kept_logged.add(path.name)
                log(cfg, f"queue kept (unparseable batch): {path.name}: {exc}")
            continue
        totals["files"] += 1
        totals["total"] += summary["total"]
        totals["qualifying"] += summary["qualifying"]
        totals["ignored"] += summary["ignored"]
        if summary["total"]:
            log(cfg, f"batch {path.name}: total={summary['total']} "
                     f"qualifying={summary['qualifying']} "
                     f"ignored={summary['ignored']} "
                     f"preview={summary['preview']!r}")
        try:
            path.unlink()
        except OSError:
            pass
    return totals


def save_batch(cfg, raw_text):
    """Persist a non-empty batch to the queue BEFORE filtering."""
    cfg.queue_dir.mkdir(parents=True, exist_ok=True)
    name = f"{time.time_ns()}.json"
    tmp = cfg.queue_dir / (name + f".tmp{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(raw_text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, cfg.queue_dir / name)
    fsync_dir(cfg.queue_dir)
    return name


_child = None


def _terminate(signum, frame):
    # Kill the helper child too: an orphaned getUpdates would briefly
    # become a second consumer next to whoever takes poll.lock next.
    if _child is not None and _child.poll() is None:
        _child.kill()
    raise SystemExit(128 + signum)


def poll_once(cfg):
    """One long-poll. Returns (kind, detail).

    kind: "empty" | "batch" | "gateway" | "auth" | "error"
    """
    global _child
    try:
        _child = subprocess.Popen(
            [sys.executable, cfg.helper, "updates",
             "--timeout", str(cfg.poll_timeout)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except OSError as exc:
        return "error", f"helper spawn failed: {exc}"
    try:
        stdout, stderr = _child.communicate(timeout=cfg.poll_timeout + 20)
    except subprocess.TimeoutExpired:
        _child.kill()
        _child.communicate()
        return "error", f"helper timed out after {cfg.poll_timeout + 20}s"
    proc = _child
    raw = stdout.strip()
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        data = {}
    if proc.returncode == 0 and isinstance(data, dict) and data.get("ok"):
        result = data.get("result", [])
        if not result:
            return "empty", ""
        name = save_batch(cfg, raw)
        return "batch", name
    # Failure: classify for backoff. The helper exits non-zero on any
    # ok:false and prints the API JSON on stdout.
    code = data.get("error_code") if isinstance(data, dict) else None
    desc = ""
    if isinstance(data, dict):
        desc = str(data.get("description") or data.get("error") or "")[:200]
    if not desc:
        desc = (stderr.strip() or raw)[:200]
    if code in (401, 403):
        return "auth", f"error_code={code} {desc}"
    if code in (502, 504) or "HTTP 502" in desc or "HTTP 504" in desc:
        return "gateway", f"error_code={code} {desc}"
    return "error", f"rc={proc.returncode} error_code={code} {desc}"


def main():
    parser = argparse.ArgumentParser(description="Zalo continuous poller")
    parser.add_argument("--max-runtime-s", type=int, default=0,
                        help="stop after N seconds (0 = forever)")
    parser.add_argument("--drain-only", action="store_true",
                        help="drain the queue once and exit")
    args = parser.parse_args()

    cfg = Config()
    # Reject unset AND unfilled-placeholder config: a placeholder id
    # passes a non-empty check while the DM filter matches nobody, so
    # a fresh install silently drops every message.
    if (not cfg.user_id or not cfg.bot_names
            or cfg.user_id.startswith("YOUR_")
            or any(name.startswith("YOUR_") for name in cfg.bot_names)):
        print("ZALO_USER_ID and ZALO_BOT_NAMES must be set to real "
              "values (not YOUR_* placeholders)", file=sys.stderr)
        return 2
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    cfg.queue_dir.mkdir(parents=True, exist_ok=True)
    cfg.hook_dir.mkdir(parents=True, exist_ok=True)
    cfg.bridge_dir.mkdir(parents=True, exist_ok=True)

    if args.drain_only:
        totals = drain_queue(cfg)
        log(cfg, f"drain-only: {totals}")
        return 0

    # Single consumer: hold poll.lock for the process lifetime.
    lock_f = open(cfg.poll_lock, "w")
    try:
        fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log(cfg, "poll.lock held by another consumer; exiting")
        return 75
    signal.signal(signal.SIGTERM, _terminate)
    signal.signal(signal.SIGINT, _terminate)
    log(cfg, f"poller started: timeout={cfg.poll_timeout}s "
             f"max_runtime={args.max_runtime_s or 'forever'}")

    deadline = time.time() + args.max_runtime_s if args.max_runtime_s else None
    backoff = 1.0
    auth_backoff = 5.0
    empty_streak = 0
    drain_queue(cfg)  # leftovers from a crashed run / old hook
    while True:
        if deadline and time.time() >= deadline:
            log(cfg, "max runtime reached; exiting")
            return 0
        write_epoch(cfg.heartbeat)
        started = time.time()
        kind, detail = poll_once(cfg)
        elapsed = time.time() - started
        write_epoch(cfg.heartbeat)
        if kind in ("empty", "batch"):
            write_epoch(cfg.last_poll_ok)
            backoff = 1.0
            auth_backoff = 5.0
            if kind == "empty":
                empty_streak += 1
                if empty_streak % 100 == 0:
                    log(cfg, f"{empty_streak} empty polls in a row "
                             f"(last cycle {elapsed:.2f}s)")
            else:
                empty_streak = 0
                log(cfg, f"batch queued: {detail} (poll {elapsed:.2f}s)")
            drain_queue(cfg)
            if kind == "empty" and elapsed < 0.25:
                time.sleep(0.25 - elapsed)  # spin guard only
            continue  # zero sleep: next long-poll immediately
        empty_streak = 0
        if kind == "gateway":
            log(cfg, f"gateway error, repolling immediately: {detail}")
            if elapsed < 0.25:
                time.sleep(0.25 - elapsed)  # spin guard only
            continue  # zero sleep on 502/504
        if kind == "auth":
            log(cfg, f"AUTH error, backing off {auth_backoff:.0f}s: {detail}")
            sleep_s = auth_backoff
            auth_backoff = min(auth_backoff * 2, 60.0)
        else:
            log(cfg, f"poll error, backing off {backoff:.0f}s: {detail}")
            sleep_s = backoff
            backoff = min(backoff * 2, 5.0)
        if deadline:
            sleep_s = min(sleep_s, max(0.0, deadline - time.time()))
        time.sleep(sleep_s)


if __name__ == "__main__":
    sys.exit(main())
