#!/usr/bin/env python3
"""Zalo Bot API helper for the custom.zalo connector.

Uses the registered custom.zalo credential through a surrogate, so no
bot token ever appears in this file, in arguments, or in logs. The token
lives in the registered connection and is placed in the URL path as
https://bot-api.zaloplatforms.com/bot<token>/METHOD, which is how the
Zalo Bot API reads it — the same shape as the Telegram Bot API.

Modelled on the custom.telegram helper (~/workspace/custom-connectors/
custom.telegram/bin/telegram.py). Two lessons carried over from it:
- Attach the surrogate RAW (unquoted) to the URL path. Quoting it
  (url_with_surrogate_path_segment) made Telegram answer 404.
- Zalo always takes POST with a JSON body, even getMe (POST {}).

Zalo differences from Telegram:
- chat_id is a STRING, never cast to int.
- Text messages are limited to 2000 chars; `send` splits longer text
  into sequential 2000-char messages (same rule as hermes-plugin-zalo's
  _ZaloClient / _split_chunks).
- sendPhoto takes a photo URL, not a file upload.
- sendFile (added to the official docs by 2026-12-22) sends a file two
  ways: a public HTTPS `file_url` as JSON (max 20MB), or a local file
  uploaded as multipart/form-data in the `file` field (max 50MB).
  Exactly one of the two; `file_name` (max 255 chars) and `caption`
  (max 2000 chars) are optional. Only document/archive/image/audio/
  video extensions on Zalo's list are accepted (error 432 otherwise,
  431 for a bad file_url, 433 over size).
- getUpdates takes only {"timeout": N} — the Zalo API has no offset
  parameter (hermes-plugin-zalo's adapter never passes one either, it
  relies on the server marking fetched updates delivered). There is
  therefore no offset file; see POLLING.md for the untested assumption.

Commands:
  getme                              verify the token, print bot info
  updates [--timeout N]              long-poll for new messages as JSON
                                     (default 30, Zalo long-poll timeout)
  send --chat-id ID --text TEXT [--parse-mode MODE]
                                     send text, split into 2000-char chunks
  send-photo --chat-id ID --photo-url URL [--caption TEXT]
                                     send a photo from a URL
  send-file --chat-id ID (--file PATH | --file-url URL)
            [--file-name NAME] [--caption TEXT]
                                     send a file: local upload (<=50MB)
                                     or public HTTPS URL (<=20MB)
  typing --chat-id ID                show the typing indicator
  sent-check MESSAGE_ID              exit 0 if already answered, 1 if not
  sent-mark MESSAGE_ID               record an answered message_id (fsync)
  history --chat-id ID [--limit N]   recent Q&A turns for a chat as JSONL
  history-append --chat-id ID --user TEXT --assistant TEXT
                                     append one Q&A turn (or --user-file /
                                     --assistant-file)
  prep                               drain inbox atomically; print JSON
                                     {processing_file, items[]} with each
                                     item annotated already_sent + history
  reply --chat-id ID --message-id ID [--reply-to ID] [--typing]
        [--no-mark] [--cleanup-processing PATH]
                                     stdin JSON {text, user_text}: send,
                                     then sent-mark + history-append in
                                     the same process (fast path: one
                                     worker tool call instead of five)

Bridge state (sent-ids, history) lives in ~/hooks/state/zalo/, shared
with the zalo-inbox hook — ported from the Telegram bridge 2026-12-22.
Every API command exits non-zero when the API answers ok:false, so a
caller can never mistake a failed send for success.
"""

import argparse
import fcntl
import hashlib
import json
import mimetypes
import os
import re
import secrets
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import (
    DynamicCredentialError,
    dynamic_credential_entry,
    read_json_response,
)

ALLOWED_HOSTS = ["bot-api.zaloplatforms.com"]
CREDENTIAL = "custom.zalo"
HOOK_STATE = Path.home() / "hooks" / "state" / "zalo"
SENT_IDS_FILE = HOOK_STATE / "sent-ids.txt"
HISTORY_DIR = HOOK_STATE / "history"
HISTORY_KEEP = 20
HISTORY_TEXT_LIMIT = 1000
MAX_MESSAGE_LENGTH = 2000
MAX_UPLOAD_BYTES = 50 * 1024 * 1024   # sendFile multipart limit
MAX_FILE_NAME_LENGTH = 255
# Extensions Zalo accepts for sendFile (official docs, checked 2026-12-22).
ALLOWED_FILE_EXTENSIONS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".odt", ".ods", ".odp", ".rtf", ".txt", ".csv",
    ".zip", ".rar", ".7z", ".gz",
    ".png", ".jpg", ".jpeg", ".gif", ".webp",
    ".mp3", ".m4a", ".aac", ".wav", ".mp4", ".mov",
}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def method_url(method):
    entry = dynamic_credential_entry(CREDENTIAL)
    placement = entry.get("placement")
    if not (isinstance(placement, dict) and "url_path_segment" in placement):
        raise DynamicCredentialError(f"credential is not url_path_segment: {placement!r}")
    surrogate = str(entry["surrogate"]).strip()
    if not surrogate.startswith("hsurr:"):
        raise DynamicCredentialError("authd returned a non-surrogate value")
    return "https://bot-api.zaloplatforms.com/bot" + surrogate + "/" + method


def _post(method, data, content_type, http_timeout=30):
    """POST raw bytes to a Zalo Bot API method and return parsed JSON."""
    request = urllib.request.Request(
        method_url(method),
        data=data,
        headers={"Content-Type": content_type},
        method="POST",
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=http_timeout) as response:
            result = read_json_response(response)
            if not isinstance(result, dict):
                return {"ok": False, "error": "non-object JSON from API"}
            return result
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
            result = json.loads(body)
            if not isinstance(result, dict):
                return {"ok": False, "error": f"HTTP {exc.code}"}
            return result
        except (ValueError, UnicodeDecodeError):
            return {"ok": False, "error": f"HTTP {exc.code}"}
    except urllib.error.URLError as exc:
        return {"ok": False, "error": f"network error: {exc.reason}"}
    except (TimeoutError, OSError) as exc:
        return {"ok": False, "error": f"network error: {exc}"}


def call(method, payload=None, http_timeout=30):
    """POST a JSON body to a Zalo Bot API method and return parsed JSON."""
    data = json.dumps(payload if payload is not None else {}).encode("utf-8")
    return _post(method, data, "application/json", http_timeout=http_timeout)


def _multipart_body(fields, file_field, file_name, file_bytes):
    """Build a multipart/form-data body; returns (body, content_type)."""
    boundary = "----zalo" + secrets.token_hex(16)
    # A quote or CRLF in the filename would break the part headers.
    safe_name = file_name.replace('"', "_").replace("\r", "_").replace("\n", "_")
    content_type = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
    parts = []
    for name, value in fields:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{file_field}"; '
        f'filename="{safe_name}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
    )
    parts.append(file_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def send_file(chat_id, file_path=None, file_url=None, file_name=None,
              caption=None):
    """sendFile via local upload (multipart) or public HTTPS URL (JSON).

    Raises ValueError with a user-facing message on invalid input, before
    any request is sent. Returns the parsed API response otherwise.
    """
    if bool(file_path) == bool(file_url):
        raise ValueError("exactly one of --file or --file-url is required")
    if caption is not None and len(caption) > MAX_MESSAGE_LENGTH:
        raise ValueError(f"caption is {len(caption)} chars, max {MAX_MESSAGE_LENGTH}")
    if file_name is not None:
        # Display name only — never let a path leak into it.
        file_name = Path(file_name.replace("\\", "/")).name
        if len(file_name) > MAX_FILE_NAME_LENGTH:
            raise ValueError(
                f"file name is {len(file_name)} chars, max {MAX_FILE_NAME_LENGTH}")

    if file_url:
        parsed = urllib.parse.urlparse(file_url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("file_url must be a public HTTPS URL")
        effective_name = file_name or Path(urllib.parse.unquote(parsed.path)).name
    else:
        path = Path(file_path)
        if not path.is_file():
            raise ValueError(f"file not found: {file_path}")
        size = path.stat().st_size
        if size == 0:
            raise ValueError(f"file is empty: {file_path}")
        if size > MAX_UPLOAD_BYTES:
            raise ValueError(
                f"file is {size / 1024 / 1024:.1f}MB, upload limit is 50MB")
        effective_name = file_name or path.name

    extension = Path(effective_name).suffix.lower()
    if extension not in ALLOWED_FILE_EXTENSIONS:
        raise ValueError(
            f"unsupported file extension {extension or '(none)'!r} for "
            f"{effective_name!r}; Zalo accepts: "
            + ", ".join(sorted(ALLOWED_FILE_EXTENSIONS))
            + " (use --file-name with a supported extension if the "
              "URL/path has none)")

    if file_url:
        payload = {"chat_id": chat_id, "file_url": file_url}
        if file_name:
            payload["file_name"] = file_name
        if caption:
            payload["caption"] = caption
        return call("sendFile", payload=payload, http_timeout=120)

    fields = [("chat_id", chat_id)]
    if caption:
        fields.append(("caption", caption))
    if file_name:
        fields.append(("file_name", file_name))
    body, content_type = _multipart_body(
        fields, "file", effective_name, Path(file_path).read_bytes())
    return _post("sendFile", body, content_type, http_timeout=300)


def emit(result):
    """Print an API result; exit 1 when the API said ok:false."""
    print(json.dumps(result, ensure_ascii=False))
    if not (isinstance(result, dict) and result.get("ok")):
        raise SystemExit(1)


def sent_ids():
    try:
        return {line.strip() for line in
                SENT_IDS_FILE.read_text(encoding="utf-8").splitlines()
                if line.strip()}
    except OSError:
        return set()


def mark_sent(message_id):
    HOOK_STATE.mkdir(parents=True, exist_ok=True)
    # Lock a sidecar file and replace atomically: truncating in place
    # let a concurrent sent_ids() reader (which takes no lock) observe
    # an empty file and pass the duplicate check.
    with open(str(SENT_IDS_FILE) + ".lock", "w") as lock_f:
        fcntl.flock(lock_f, fcntl.LOCK_EX)
        ids = [line.strip() for line in
               (SENT_IDS_FILE.read_text(encoding="utf-8").splitlines()
                if SENT_IDS_FILE.exists() else []) if line.strip()]
        if str(message_id) not in ids:
            ids.append(str(message_id))
        ids = ids[-5000:]
        fd, tmp_name = tempfile.mkstemp(dir=str(HOOK_STATE),
                                        prefix=".sent-ids-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("\n".join(ids) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, SENT_IDS_FILE)


def history_path(chat_id):
    # chat_id is an opaque string; sanitise for the filename and add a
    # short hash so two ids that sanitise alike never share a file.
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(chat_id))[:64] or "chat"
    digest = hashlib.sha1(str(chat_id).encode("utf-8")).hexdigest()[:8]
    return HISTORY_DIR / f"{safe}-{digest}.jsonl"


def read_history(chat_id, limit):
    try:
        lines = history_path(chat_id).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    turns = []
    if limit <= 0:
        return []
    for line in lines[-limit:]:
        try:
            turns.append(json.loads(line))
        except ValueError:
            continue
    return turns


def append_history(chat_id, user_text, assistant_text):
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    path = history_path(chat_id)
    turn = {
        "date": int(time.time()),
        "user": (user_text or "")[:HISTORY_TEXT_LIMIT],
        "assistant": (assistant_text or "")[:HISTORY_TEXT_LIMIT],
    }
    with open(str(path) + ".lock", "w") as lock_f:
        fcntl.flock(lock_f, fcntl.LOCK_EX)
        try:
            lines = [line for line in
                     path.read_text(encoding="utf-8").splitlines() if line.strip()]
        except OSError:
            lines = []
        lines.append(json.dumps(turn, ensure_ascii=False))
        lines = lines[-HISTORY_KEEP:]
        fd, tmp_name = tempfile.mkstemp(dir=str(HISTORY_DIR),
                                        prefix=".history-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    return turn


def resolve_text(value, file_path, label):
    if file_path:
        return Path(file_path).read_text(encoding="utf-8")
    if value is None:
        raise ValueError(f"missing --{label} or --{label}-file")
    return value


def split_chunks(text):
    """Split text into <=2000-char chunks, preferring line boundaries."""
    if not text.strip():
        return []
    chunks = []
    for line in text.split("\n"):
        while len(line) > MAX_MESSAGE_LENGTH:
            chunks.append(line[:MAX_MESSAGE_LENGTH])
            line = line[MAX_MESSAGE_LENGTH:]
        chunks.append(line)
    # Re-join short lines that were split only by the newline loop, keeping
    # each chunk within the limit.
    merged = []
    for piece in chunks:
        if merged and len(merged[-1]) + 1 + len(piece) <= MAX_MESSAGE_LENGTH:
            merged[-1] += "\n" + piece
        else:
            merged.append(piece)
    return [c for c in merged if c != ""]


def prep():
    """Drain the inbox in one call: flock, move to a unique processing
    file, annotate each item with already_sent and recent history.
    Replaces four sequential worker tool calls (read, drain,
    sent-check, history) whose model-turn latency dominated light
    reply time (measured 2026-12-22: 28-66s receipt-to-reply while
    every helper call itself took <=1.3s)."""
    HOOK_STATE.mkdir(parents=True, exist_ok=True)
    inbox = HOOK_STATE / "inbox.jsonl"
    lock_path = HOOK_STATE / "inbox.lock"
    processing_file = None
    items = []
    with open(lock_path, "w") as lock_f:
        fcntl.flock(lock_f, fcntl.LOCK_EX)
        if inbox.exists() and inbox.stat().st_size > 0:
            processing_file = HOOK_STATE / (
                f"processing-{int(time.time())}-{os.getpid()}-"
                f"{secrets.randbelow(900000) + 100000}.jsonl")
            os.replace(inbox, processing_file)
    if processing_file is not None:
        sent = sent_ids()
        history_cache = {}
        seen_in_batch = set()
        for line in processing_file.read_text(
                encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError:
                item = {"raw": line[:2000]}
            if isinstance(item, dict):
                mid = item.get("message_id")
                item["already_sent"] = (
                    str(mid) in sent
                    or (mid is not None and str(mid) in seen_in_batch))
                if mid is not None:
                    seen_in_batch.add(str(mid))
                chat_id = item.get("chat_id")
                if chat_id not in history_cache:
                    # Prep output is model input for the reply turn:
                    # 3 turns truncated to 300 chars/side, not 6 full
                    # turns (measured 2026-12-22: the reply model turn
                    # took 32s; stored history stays untouched).
                    history_cache[chat_id] = [
                        {"date": t.get("date"),
                         "user": (t.get("user") or "")[:300],
                         "assistant": (t.get("assistant") or "")[:300]}
                        for t in read_history(chat_id, 3)
                        if isinstance(t, dict)]
                item["history"] = history_cache[chat_id]
                item = {k: v for k, v in item.items() if v is not None}
            items.append(item)
    print(json.dumps({
        "processing_file": str(processing_file) if processing_file else None,
        "items": items,
    }, ensure_ascii=False, separators=(",", ":")))


def reply(args):
    """Send a reply and, on success only, sent-mark + history-append in
    the same process. stdin is JSON {text, user_text} so no shell
    quoting and no temp files. --no-mark is for acks (never marked,
    no history). Already-marked message_ids are skipped, not resent."""
    payload = json.loads(sys.stdin.read())
    text = payload.get("text") if isinstance(payload, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise ValueError('reply stdin JSON needs a non-empty "text"')
    if not args.no_mark and str(args.message_id) in sent_ids():
        print(json.dumps({"ok": True, "skipped": "already_sent"}))
        return
    if args.typing:
        call("sendChatAction",
             payload={"chat_id": args.chat_id, "action": "typing"})
    results = []
    for i, chunk in enumerate(split_chunks(text)):
        body = {"chat_id": args.chat_id, "text": chunk}
        if args.reply_to and i == 0:
            body["reply_to_message_id"] = args.reply_to
        result = call("sendMessage", payload=body)
        results.append(result)
        if not result.get("ok"):
            if i > 0 and not args.no_mark:
                # Earlier chunks already delivered: mark so a requeue
                # does not resend them (duplicate), and report exactly
                # which chunk failed so the remainder can be resent.
                mark_sent(args.message_id)
                print(json.dumps(
                    {"ok": False, "sent_chunks": i, "failed_chunk": i,
                     "error": result}, ensure_ascii=False))
            else:
                print(json.dumps(result, ensure_ascii=False))
            raise SystemExit(1)
    if not args.no_mark:
        try:
            mark_sent(args.message_id)
        except Exception as exc:  # already delivered; exiting non-zero
            # would requeue and duplicate. Warn loudly instead.
            print(f"warning: sent-mark failed: {exc}", file=sys.stderr)
        try:
            append_history(args.chat_id, payload.get("user_text", ""), text)
        except Exception as exc:  # already sent+marked; failing here
            # would requeue and duplicate the reply.
            print(f"warning: history-append failed: {exc}", file=sys.stderr)
    if args.cleanup_processing:
        from pathlib import Path as _P
        target = _P(args.cleanup_processing).resolve()
        if (target.parent == HOOK_STATE.resolve()
                and target.name.startswith("processing-")
                and target.suffix == ".jsonl"):
            try:
                target.unlink()
            except OSError:
                pass
        else:
            print(f"warning: refusing cleanup of {target}", file=sys.stderr)
    print(json.dumps({"ok": True, "chunks": len(results),
                      "marked": not args.no_mark}))


def main():
    parser = argparse.ArgumentParser(description="Zalo Bot API helper")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("getme")
    updates = sub.add_parser("updates")
    updates.add_argument("--timeout", type=int, default=30,
                         help="Long-poll timeout in seconds (default 30)")
    send = sub.add_parser("send")
    send.add_argument("--chat-id", required=True)
    send.add_argument("--text", default=None)
    send.add_argument("--text-file", default=None,
                      help="Read the text from a file instead of --text "
                           "(safer for quotes/shell characters)")
    send.add_argument("--parse-mode", default=None,
                      help='"markdown" or "html", optional')
    send.add_argument("--reply-to", default=None,
                      help="Message id to reply to (reply_to_message_id). "
                           "The official Zalo Bot API docs list only "
                           "chat_id/text for sendMessage, and the "
                           "hermes-zalo-bot README states the Bot API has "
                           "no reply-quoting parameters — this is passed "
                           "through so a live test can settle it. The API "
                           "ignores unknown fields (send still succeeds); "
                           "only the first chunk carries it.")
    send_photo_parser = sub.add_parser("send-photo")
    send_photo_parser.add_argument("--chat-id", required=True)
    send_photo_parser.add_argument("--photo-url", required=True,
                                   help="Public image URL to send")
    send_photo_parser.add_argument("--caption", default=None)
    send_photo_parser.add_argument("--parse-mode", default=None)
    send_file_parser = sub.add_parser("send-file")
    send_file_parser.add_argument("--chat-id", required=True)
    source = send_file_parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--file", default=None,
                        help="Local file to upload (multipart, max 50MB)")
    source.add_argument("--file-url", default=None,
                        help="Public HTTPS URL of the file (max 20MB)")
    send_file_parser.add_argument("--file-name", default=None,
                                  help="Display name in chat (max 255 chars); "
                                       "its extension must be supported")
    send_file_parser.add_argument("--caption", default=None,
                                  help="Caption (max 2000 chars)")
    typing = sub.add_parser("typing")
    typing.add_argument("--chat-id", required=True)
    sent_check = sub.add_parser("sent-check")
    sent_check.add_argument("message_id")
    sent_mark = sub.add_parser("sent-mark")
    sent_mark.add_argument("message_id")
    history = sub.add_parser("history")
    history.add_argument("--chat-id", required=True)
    history.add_argument("--limit", type=int, default=6)
    history_append = sub.add_parser("history-append")
    history_append.add_argument("--chat-id", required=True)
    history_append.add_argument("--user", default=None)
    history_append.add_argument("--user-file", default=None)
    history_append.add_argument("--assistant", default=None)
    history_append.add_argument("--assistant-file", default=None)
    sub.add_parser("prep")
    reply_parser = sub.add_parser("reply")
    reply_parser.add_argument("--chat-id", required=True)
    reply_parser.add_argument("--message-id", required=True)
    reply_parser.add_argument("--reply-to", default=None)
    reply_parser.add_argument("--typing", action="store_true",
                              help="send typing indicator first "
                                   "(off by default: it costs an API "
                                   "round trip before an instant reply)")
    reply_parser.add_argument("--no-mark", action="store_true",
                              help="ack only: no sent-mark, no history")
    reply_parser.add_argument("--cleanup-processing", default=None,
                              help="delete this processing file after "
                                   "a successful send")
    args = parser.parse_args()

    try:
        if args.command == "getme":
            emit(call("getMe"))
        elif args.command == "updates":
            timeout = max(0, min(60, args.timeout))
            result = call("getUpdates", payload={"timeout": timeout},
                          http_timeout=timeout + 15)
            # Zalo answers a long-poll with no new messages as
            # {"ok": false, "description": "Request timeout", "error_code": 408}
            # after holding the request for the full timeout — that is the
            # normal empty case, not an error.
            if result.get("error_code") == 408:
                result = {"ok": True, "result": []}
            # Any other ok:false (bad token, quota...) exits 1 so the hook
            # counts it as a poll failure instead of silently filtering it.
            emit(result)
        elif args.command == "send":
            text = resolve_text(args.text, args.text_file, "text")
            if not text.strip():
                raise ValueError("text is empty")
            results = []
            failed = False
            for i, chunk in enumerate(split_chunks(text)):
                payload = {"chat_id": args.chat_id, "text": chunk}
                if args.parse_mode:
                    payload["parse_mode"] = args.parse_mode
                if args.reply_to and i == 0:
                    payload["reply_to_message_id"] = args.reply_to
                result = call("sendMessage", payload=payload)
                results.append(result)
                if not result.get("ok"):
                    # Stop at the first failed chunk: sending the rest
                    # would deliver a reply with a hole in the middle.
                    failed = True
                    break
            print(json.dumps(results[0] if len(results) == 1 else results,
                             ensure_ascii=False))
            if failed:
                raise SystemExit(1)
        elif args.command == "send-photo":
            payload = {"chat_id": args.chat_id, "photo": args.photo_url}
            if args.caption:
                if len(args.caption) > MAX_MESSAGE_LENGTH:
                    raise ValueError(
                        f"caption is {len(args.caption)} chars, "
                        f"max {MAX_MESSAGE_LENGTH}; shorten it instead "
                        "of silently truncating")
                payload["caption"] = args.caption
            if args.parse_mode:
                payload["parse_mode"] = args.parse_mode
            emit(call("sendPhoto", payload=payload))
        elif args.command == "send-file":
            emit(send_file(args.chat_id, file_path=args.file,
                           file_url=args.file_url,
                           file_name=args.file_name,
                           caption=args.caption))
        elif args.command == "typing":
            emit(call("sendChatAction",
                      payload={"chat_id": args.chat_id, "action": "typing"}))
        elif args.command == "sent-check":
            try:
                found = str(args.message_id) in sent_ids()
            except Exception as exc:
                print(f"error: sent-check failed: {exc}", file=sys.stderr)
                raise SystemExit(3)
            raise SystemExit(0 if found else 1)
        elif args.command == "sent-mark":
            mark_sent(args.message_id)
            print(json.dumps({"ok": True, "message_id": str(args.message_id)}))
        elif args.command == "history":
            for turn in read_history(args.chat_id, args.limit):
                print(json.dumps(turn, ensure_ascii=False))
        elif args.command == "prep":
            prep()
        elif args.command == "reply":
            reply(args)
        elif args.command == "history-append":
            print(json.dumps(
                append_history(args.chat_id,
                               resolve_text(args.user, args.user_file, "user"),
                               resolve_text(args.assistant,
                                            args.assistant_file, "assistant")),
                ensure_ascii=False))
    except DynamicCredentialError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2)

if __name__ == "__main__":
    main()
