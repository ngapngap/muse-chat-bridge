#!/usr/bin/env python3
"""Telegram Bot API helper for the custom.telegram connector.

Uses the registered custom.telegram credential through a surrogate, so no
bot token ever appears in this file, in arguments, or in logs. The token
lives in the registered connection and is placed in the URL path as
https://api.telegram.org/bot<token>/METHOD, which is how the Bot API reads it.

Commands:
  getme                              verify the token, print bot id/username
  updates [--offset N]               print pending updates as JSON; with no
                                     --offset, reads state/offset.txt
  send --chat-id ID (--text TEXT | --text-file PATH) [--thread-id N]
             [--reply-to-message-id N]
                                     send one text message (max 4096 chars)
  edit --chat-id ID --message-id N --text TEXT
                                     edit a message the bot sent
  typing --chat-id ID [--thread-id N]
                                     show the "typing" chat action
  send-photo --chat-id ID --photo PATH [--caption TEXT] [--thread-id N]
             [--reply-to-message-id N]
  send-document --chat-id ID --document PATH [--caption TEXT] [--thread-id N]
                [--reply-to-message-id N]
  get-file --file-id ID              print Telegram file metadata as JSON
  download-file --file-id ID --out PATH
                                     download a Telegram file (max 20 MiB)
  get-offset / set-offset N          read/store the getUpdates offset
  sent-check UPDATE_ID               exit 0 if already answered, 1 if not
  sent-mark UPDATE_ID                record an answered update_id (fsync)
  history --chat-id ID [--thread-id N] [--limit N]
                                     print recent Q&A turns as JSON lines
  history-append --chat-id ID [--thread-id N] --user TEXT --assistant TEXT
                                     append one Q&A turn, keep the last 20
  prep                               drain inbox atomically; print JSON
                                     {processing_file, items[]} annotated
                                     already_sent + history
  reply --chat-id ID --update-id ID [--thread-id N]
        [--reply-to-message-id N] [--no-mark]
        [--cleanup-processing PATH]
                                     stdin JSON {text, user_text}: send,
                                     then sent-mark + history-append in
                                     the same process (fast path)

Offset rule for the polling job: after handling every update returned by
`updates`, store max(update_id) + 1 with `set-offset`, even for updates
that were ignored, so they are not returned again.
"""

import argparse
import fcntl
import re
import tempfile
import json
import mimetypes
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import (
    DynamicCredentialError,
    dynamic_credential_entry,
    read_json_response,
)

ALLOWED_HOSTS = ["api.telegram.org"]
CREDENTIAL = "custom.telegram"
BASE_TEMPLATE = "https://api.telegram.org/bot{}/{}"
STATE_FILE = Path(__file__).resolve().parent.parent / "state" / "offset.txt"
HOOK_STATE = Path.home() / "hooks" / "state" / "telegram"
SENT_IDS_FILE = HOOK_STATE / "sent-ids.txt"
HISTORY_DIR = HOOK_STATE / "history"
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
HISTORY_KEEP = 20
HISTORY_TEXT_LIMIT = 1000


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
    return "https://api.telegram.org/bot" + surrogate + "/" + method


def file_url(file_path):
    """Download URL for a Telegram file_path, reusing the same surrogate.

    Telegram serves downloads at /file/bot<token>/<file_path>. The surrogate
    must stay unquoted in the bot path segment, exactly as in method_url.
    """
    base = method_url("")
    prefix = "https://api.telegram.org/bot"
    if not base.startswith(prefix):
        raise DynamicCredentialError("unexpected method url shape")
    return "https://api.telegram.org/file/bot" + base[len(prefix):] + file_path


def call(method, payload=None, query=None, http_timeout=30):
    url = method_url(method)
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data else {}
    request = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=http_timeout) as response:
            result = read_json_response(response)
    except urllib.error.HTTPError as exc:
        # Telegram answers 401/409/429 etc. as HTTP errors with a JSON
        # body; without this the error_code/retry_after below is dead
        # code and callers only see a traceback.
        try:
            result = json.loads(exc.read().decode("utf-8", errors="replace"))
        except (ValueError, UnicodeDecodeError):
            raise RuntimeError(f"telegram {method} failed: HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"telegram {method} network error: {exc}") from exc
    if not isinstance(result, dict):
        raise RuntimeError(f"telegram {method} returned non-object JSON")
    if result.get("ok") is False:
        retry = (result.get("parameters") or {}).get("retry_after")
        raise RuntimeError(
            f"telegram {method} failed: {result.get('error_code')} "
            f"{result.get('description')}" + (f" retry_after={retry}" if retry else ""))
    return result


def send_upload(chat_id, field_name, file_path, caption=None, thread_id=None,
                reply_to_message_id=None, method="sendDocument"):
    """POST a local file as multipart/form-data (photo or document)."""
    if not os.path.isfile(file_path):
        raise RuntimeError(f"file not found: {file_path}")
    if os.path.getsize(file_path) > 50 * 1024 * 1024:
        raise RuntimeError("file too large to upload (bot limit 50 MiB)")
    if caption and len(caption) > 1024:
        raise RuntimeError("caption over 1024 chars; shorten it instead of truncating")
    boundary = uuid.uuid4().hex
    body = b""

    def field(name, value):
        nonlocal body
        body += f"--{boundary}\r\n".encode("utf-8")
        body += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
        body += str(value).encode("utf-8") + b"\r\n"

    field("chat_id", chat_id)
    if caption:
        field("caption", caption)
    if thread_id is not None:
        field("message_thread_id", thread_id)
    if reply_to_message_id is not None:
        field("reply_parameters", json.dumps({"message_id": int(reply_to_message_id)}))
    filename = re.sub(r'["\r\n]', "_", os.path.basename(file_path))
    mime = mimetypes.guess_type(file_path)[0] or "application/octet-stream"
    with open(file_path, "rb") as handle:
        data = handle.read()
    body += f"--{boundary}\r\n".encode("utf-8")
    body += f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode("utf-8")
    body += f"Content-Type: {mime}\r\n\r\n".encode("utf-8")
    body += data + b"\r\n"
    body += f"--{boundary}--\r\n".encode("utf-8")
    request = urllib.request.Request(
        method_url(method),
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=120) as response:
            result = read_json_response(response)
    except urllib.error.HTTPError as exc:
        try:
            result = json.loads(exc.read().decode("utf-8", errors="replace"))
        except (ValueError, UnicodeDecodeError):
            raise RuntimeError(f"telegram {method} failed: HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"telegram {method} network error: {exc}") from exc
    if not isinstance(result, dict):
        raise RuntimeError(f"telegram {method} returned non-object JSON")
    if result.get("ok") is False:
        retry = (result.get("parameters") or {}).get("retry_after")
        raise RuntimeError(
            f"telegram {method} failed: {result.get('error_code')} "
            f"{result.get('description')}" + (f" retry_after={retry}" if retry else ""))
    return result


def download_file(file_id, out_path):
    info = call("getFile", payload={"file_id": file_id})
    result = info.get("result") or {}
    file_path = result.get("file_path")
    if not file_path:
        raise RuntimeError(f"getFile returned no file_path: {str(info)[:200]}")
    if ".." in file_path or not re.fullmatch(r"[A-Za-z0-9_./-]+", file_path):
        raise RuntimeError(f"refusing suspicious file_path: {file_path!r}")
    size = result.get("file_size")
    if isinstance(size, int) and size > MAX_DOWNLOAD_BYTES:
        raise RuntimeError(f"file too large: {size} bytes (limit {MAX_DOWNLOAD_BYTES})")
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(file_url(file_path), method="GET")
    total = 0
    fd, tmp_name = tempfile.mkstemp(dir=str(out.parent), prefix=".download-", suffix=".part")
    tmp = Path(tmp_name)
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=120) as response:
            with os.fdopen(fd, "wb") as handle:
                while True:
                    chunk = response.read(64 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise RuntimeError(f"download exceeded {MAX_DOWNLOAD_BYTES} bytes")
                    handle.write(chunk)
        tmp.replace(out)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return {"ok": True, "path": str(out), "bytes": total, "file_path": file_path}


def read_offset():
    try:
        return int(STATE_FILE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def sent_ids():
    try:
        return {line.strip() for line in SENT_IDS_FILE.read_text(encoding="utf-8").splitlines() if line.strip()}
    except OSError:
        return set()


def mark_sent(update_id):
    HOOK_STATE.mkdir(parents=True, exist_ok=True)
    # Lock a sidecar file and replace atomically: truncating in place
    # let a concurrent sent_ids() reader (which takes no lock) observe
    # an empty file and pass the duplicate check.
    with open(str(SENT_IDS_FILE) + ".lock", "w") as lock_f:
        fcntl.flock(lock_f, fcntl.LOCK_EX)
        ids = [line.strip() for line in
               (SENT_IDS_FILE.read_text(encoding="utf-8").splitlines()
                if SENT_IDS_FILE.exists() else []) if line.strip()]
        if str(update_id) not in ids:
            ids.append(str(update_id))
        ids = ids[-5000:]
        fd, tmp_name = tempfile.mkstemp(dir=str(HOOK_STATE),
                                        prefix=".sent-ids-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("\n".join(ids) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, SENT_IDS_FILE)


def history_path(chat_id, thread_id):
    return HISTORY_DIR / f"{int(chat_id)}-{int(thread_id) if thread_id else 0}.jsonl"


def read_history(chat_id, thread_id, limit):
    path = history_path(chat_id, thread_id)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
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


def append_history(chat_id, thread_id, user_text, assistant_text):
    import time
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    path = history_path(chat_id, thread_id)
    turn = {
        "date": int(time.time()),
        "user": (user_text or "")[:HISTORY_TEXT_LIMIT],
        "assistant": (assistant_text or "")[:HISTORY_TEXT_LIMIT],
    }
    with open(str(path) + ".lock", "w") as lock_f:
        fcntl.flock(lock_f, fcntl.LOCK_EX)
        try:
            lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        except OSError:
            lines = []
        lines.append(json.dumps(turn, ensure_ascii=False))
        lines = lines[-HISTORY_KEEP:]
        fd, tmp_name = tempfile.mkstemp(dir=str(HISTORY_DIR), prefix=".history-", suffix=".tmp")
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
        raise RuntimeError(f"missing --{label} or --{label}-file")
    return value


def checked_text(value, file_path):
    text = resolve_text(value, file_path, "text")
    if not text.strip():
        raise RuntimeError("text is empty")
    if len(text) > 4096:
        raise RuntimeError(f"text is {len(text)} chars, over the 4096 limit; split it into chunks")
    return text


def prep():
    """Drain the inbox in one call (see zalo.py prep for rationale:
    sequential worker tool calls, not helper latency, dominated
    light-reply time)."""
    import secrets
    import time
    HOOK_STATE.mkdir(parents=True, exist_ok=True)
    inbox = HOOK_STATE / "inbox.jsonl"
    processing_file = None
    items = []
    with open(HOOK_STATE / "inbox.lock", "w") as lock_f:
        fcntl.flock(lock_f, fcntl.LOCK_EX)
        if inbox.exists() and inbox.stat().st_size > 0:
            processing_file = HOOK_STATE / (
                f"processing-{int(time.time())}-{os.getpid()}-"
                f"{secrets.randbelow(900000) + 100000}.jsonl")
            os.replace(inbox, processing_file)
    if processing_file is not None:
        sent = sent_ids()
        cache = {}
        seen_in_batch = set()
        for line in processing_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError:
                item = {"raw": line[:2000]}
            if isinstance(item, dict):
                uid = item.get("update_id")
                # A re-polled batch (offset write failed / crash after
                # queueing) can put the same update in the inbox twice;
                # answering both copies is a duplicate reply.
                item["already_sent"] = (
                    str(uid) in sent or (uid is not None and uid in seen_in_batch))
                if uid is not None:
                    seen_in_batch.add(uid)
                key = (item.get("chat_id"), item.get("thread_id"))
                if key[0] is None:
                    cache[key] = []  # history_path would crash on int(None)
                if key not in cache:
                    # Same prep-output trim as zalo.py: 3 turns,
                    # 300 chars/side; stored history untouched.
                    cache[key] = [
                        {"date": t.get("date"),
                         "user": (t.get("user") or "")[:300],
                         "assistant": (t.get("assistant") or "")[:300]}
                        for t in read_history(key[0], key[1], 3)
                        if isinstance(t, dict)]
                item["history"] = cache[key]
                item = {k: v for k, v in item.items() if v is not None}
            items.append(item)
    print(json.dumps({
        "processing_file": str(processing_file) if processing_file else None,
        "items": items,
    }, ensure_ascii=False, separators=(",", ":")))


def reply(args):
    """Send + sent-mark + history-append in one process; stdin JSON
    {text, user_text}. --no-mark for acks. Prints the sendMessage
    result so the worker can capture ack message_id."""
    payload = json.loads(sys.stdin.read())
    text = payload.get("text") if isinstance(payload, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise RuntimeError("reply stdin JSON needs a non-empty \"text\"")
    if len(text) > 4096:
        raise RuntimeError(f"text is {len(text)} chars, over the 4096 limit; split it into chunks")
    if not args.no_mark and str(args.update_id) in sent_ids():
        print(json.dumps({"ok": True, "skipped": "already_sent"}))
        return
    body = {"chat_id": int(args.chat_id), "text": text}
    if args.thread_id is not None:
        body["message_thread_id"] = args.thread_id
    if args.reply_to_message_id is not None:
        body["reply_parameters"] = {"message_id": args.reply_to_message_id}
    result = call("sendMessage", payload=body)
    print(json.dumps(result, ensure_ascii=False))
    if not result.get("ok"):
        raise SystemExit(1)
    if not args.no_mark:
        try:
            mark_sent(args.update_id)
        except Exception as exc:  # already delivered; exiting non-zero
            # would requeue and duplicate. Warn loudly instead.
            print(f"warning: sent-mark failed: {exc}", file=sys.stderr)
        try:
            append_history(args.chat_id, args.thread_id,
                           payload.get("user_text", ""), text)
        except Exception as exc:  # reply already sent+marked; failing
            # here would requeue it and send a duplicate.
            print(f"warning: history-append failed: {exc}", file=sys.stderr)
    if args.cleanup_processing:
        # Only ever delete a processing file in the hook state dir,
        # never an arbitrary path a caller passes by mistake.
        target = Path(args.cleanup_processing).resolve()
        if (target.parent == HOOK_STATE.resolve()
                and target.name.startswith("processing-")
                and target.suffix == ".jsonl"):
            try:
                target.unlink()
            except OSError:
                pass
        else:
            print(f"warning: refusing cleanup of {target}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description="Telegram Bot API helper")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("getme")
    sub.add_parser("webhook-info")
    chat_member = sub.add_parser("chat-member")
    chat_member.add_argument("--chat-id", required=True)
    chat_member.add_argument("--user-id", required=True)
    chat_admins = sub.add_parser("chat-admins")
    chat_admins.add_argument("--chat-id", required=True)
    updates = sub.add_parser("updates")
    updates.add_argument("--offset", type=int, default=None)
    updates.add_argument("--timeout", type=int, default=0, help="Long-poll timeout in seconds (0-50, Telegram max 50)")
    send = sub.add_parser("send")
    send.add_argument("--chat-id", required=True)
    send.add_argument("--text", default=None)
    send.add_argument("--text-file", default=None, help="Read message text from this file instead of --text")
    send.add_argument("--thread-id", type=int, default=None)
    send.add_argument("--reply-to-message-id", type=int, default=None)
    edit = sub.add_parser("edit")
    edit.add_argument("--chat-id", required=True)
    edit.add_argument("--message-id", required=True, type=int)
    edit.add_argument("--text", default=None)
    edit.add_argument("--text-file", default=None)
    typing = sub.add_parser("typing")
    typing.add_argument("--chat-id", required=True)
    typing.add_argument("--thread-id", type=int, default=None)
    send_photo_parser = sub.add_parser("send-photo")
    send_photo_parser.add_argument("--chat-id", required=True)
    send_photo_parser.add_argument("--photo", required=True, help="Local image file path to upload")
    send_photo_parser.add_argument("--caption", default=None)
    send_photo_parser.add_argument("--thread-id", type=int, default=None)
    send_photo_parser.add_argument("--reply-to-message-id", type=int, default=None)
    send_doc_parser = sub.add_parser("send-document")
    send_doc_parser.add_argument("--chat-id", required=True)
    send_doc_parser.add_argument("--document", required=True, help="Local file path to upload")
    send_doc_parser.add_argument("--caption", default=None)
    send_doc_parser.add_argument("--thread-id", type=int, default=None)
    send_doc_parser.add_argument("--reply-to-message-id", type=int, default=None)
    get_file = sub.add_parser("get-file")
    get_file.add_argument("--file-id", required=True)
    download = sub.add_parser("download-file")
    download.add_argument("--file-id", required=True)
    download.add_argument("--out", required=True)
    sub.add_parser("get-offset")
    set_offset = sub.add_parser("set-offset")
    set_offset.add_argument("offset", type=int)
    set_offset.add_argument("--force", action="store_true",
                            help="allow moving the offset backwards")
    sent_check = sub.add_parser("sent-check")
    sent_check.add_argument("update_id")
    sent_mark = sub.add_parser("sent-mark")
    sent_mark.add_argument("update_id")
    history = sub.add_parser("history")
    history.add_argument("--chat-id", required=True)
    history.add_argument("--thread-id", type=int, default=None)
    history.add_argument("--limit", type=int, default=6)
    history_append = sub.add_parser("history-append")
    history_append.add_argument("--chat-id", required=True)
    history_append.add_argument("--thread-id", type=int, default=None)
    history_append.add_argument("--user", default=None)
    history_append.add_argument("--user-file", default=None)
    history_append.add_argument("--assistant", default=None)
    history_append.add_argument("--assistant-file", default=None)
    sub.add_parser("prep")
    reply_parser = sub.add_parser("reply")
    reply_parser.add_argument("--chat-id", required=True)
    reply_parser.add_argument("--update-id", required=True)
    reply_parser.add_argument("--thread-id", type=int, default=None)
    reply_parser.add_argument("--reply-to-message-id", type=int, default=None)
    reply_parser.add_argument("--no-mark", action="store_true")
    reply_parser.add_argument("--cleanup-processing", default=None)
    args = parser.parse_args()

    try:
        if args.command == "getme":
            print(json.dumps(call("getMe"), ensure_ascii=False))
        elif args.command == "webhook-info":
            print(json.dumps(call("getWebhookInfo"), ensure_ascii=False))
        elif args.command == "chat-member":
            print(json.dumps(call("getChatMember", payload={"chat_id": int(args.chat_id), "user_id": int(args.user_id)}), ensure_ascii=False))
        elif args.command == "chat-admins":
            print(json.dumps(call("getChatAdministrators", payload={"chat_id": int(args.chat_id)}), ensure_ascii=False))
        elif args.command == "updates":
            offset = args.offset if args.offset is not None else read_offset()
            timeout = max(0, min(50, args.timeout))
            query = {"timeout": timeout}
            if offset is not None:
                query["offset"] = offset
            print(json.dumps(call("getUpdates", query=query, http_timeout=timeout + 15), ensure_ascii=False))
        elif args.command == "send":
            payload = {"chat_id": int(args.chat_id), "text": checked_text(args.text, args.text_file)}
            if args.thread_id is not None:
                payload["message_thread_id"] = args.thread_id
            if args.reply_to_message_id is not None:
                payload["reply_parameters"] = {"message_id": args.reply_to_message_id}
            print(json.dumps(call("sendMessage", payload=payload), ensure_ascii=False))
        elif args.command == "edit":
            payload = {"chat_id": int(args.chat_id), "message_id": args.message_id,
                       "text": checked_text(args.text, args.text_file)}
            print(json.dumps(call("editMessageText", payload=payload), ensure_ascii=False))
        elif args.command == "typing":
            payload = {"chat_id": int(args.chat_id), "action": "typing"}
            if args.thread_id is not None:
                payload["message_thread_id"] = args.thread_id
            print(json.dumps(call("sendChatAction", payload=payload), ensure_ascii=False))
        elif args.command == "send-photo":
            print(json.dumps(send_upload(int(args.chat_id), "photo", args.photo,
                                         caption=args.caption, thread_id=args.thread_id,
                                         reply_to_message_id=args.reply_to_message_id,
                                         method="sendPhoto"), ensure_ascii=False))
        elif args.command == "send-document":
            print(json.dumps(send_upload(int(args.chat_id), "document", args.document,
                                         caption=args.caption, thread_id=args.thread_id,
                                         reply_to_message_id=args.reply_to_message_id,
                                         method="sendDocument"), ensure_ascii=False))
        elif args.command == "get-file":
            print(json.dumps(call("getFile", payload={"file_id": args.file_id}), ensure_ascii=False))
        elif args.command == "download-file":
            print(json.dumps(download_file(args.file_id, args.out), ensure_ascii=False))
        elif args.command == "get-offset":
            offset = read_offset()
            print(offset if offset is not None else "")
        elif args.command == "set-offset":
            if args.offset < 0:
                raise RuntimeError("offset must be >= 0")
            current = read_offset()
            if current is not None and args.offset < current and not args.force:
                # A stale poll must not rewind the offset and re-deliver
                # already-queued updates.
                print(current)
                return
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=str(STATE_FILE.parent), prefix=".offset-", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(str(args.offset))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, STATE_FILE)
            print(args.offset)
        elif args.command == "sent-check":
            try:
                found = str(args.update_id) in sent_ids()
            except Exception as exc:
                print(f"error: sent-check failed: {exc}", file=sys.stderr)
                raise SystemExit(3)
            raise SystemExit(0 if found else 1)
        elif args.command == "sent-mark":
            mark_sent(args.update_id)
            print(json.dumps({"ok": True, "update_id": str(args.update_id)}))
        elif args.command == "history":
            for turn in read_history(args.chat_id, args.thread_id, args.limit):
                print(json.dumps(turn, ensure_ascii=False))
        elif args.command == "prep":
            prep()
        elif args.command == "reply":
            reply(args)
        elif args.command == "history-append":
            print(json.dumps(append_history(args.chat_id, args.thread_id,
                                            resolve_text(args.user, args.user_file, "user"),
                                            resolve_text(args.assistant, args.assistant_file, "assistant")),
                             ensure_ascii=False))
    except DynamicCredentialError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
