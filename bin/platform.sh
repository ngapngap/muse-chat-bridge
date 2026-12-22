#!/usr/bin/env bash
# muse-chat-bridge mode selector.
#
#   PLATFORM=telegram|zalo|both ./bin/platform.sh check
#
# Reports and validates only the adapter(s) the mode enables. It never
# starts a bot, registers a hook, or touches the disabled platform:
# installing a mode means installing only that adapter (see README.md).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLATFORM="${PLATFORM:-}"

case "$PLATFORM" in
  telegram) ADAPTERS=(telegram) ;;
  zalo)     ADAPTERS=(zalo) ;;
  both)     ADAPTERS=(telegram zalo) ;;
  *)
    echo "PLATFORM must be one of: telegram, zalo, both (got: '${PLATFORM}')" >&2
    echo "Usage: PLATFORM=telegram|zalo|both $0 check" >&2
    exit 2
    ;;
esac

cmd="${1:-check}"
if [ "$cmd" != "check" ]; then
  echo "Unknown command: $cmd (only 'check' is supported)" >&2
  exit 2
fi

# Files each adapter needs present before it can be installed.
required_files() {
  case "$1" in
    telegram)
      printf '%s\n' \
        telegram/bin/telegram.py \
        telegram/hooks/telegram-inbox.sh \
        telegram/hooks/telegram-inbox-worker.md \
        telegram/connector.yaml
      ;;
    zalo)
      printf '%s\n' \
        zalo/bin/zalo.py \
        zalo/poller/zalo_poller.py \
        zalo/poller/zalo-poller.service \
        zalo/poller/ensure-poller.sh \
        zalo/hooks/zalo-inbox.sh \
        zalo/hooks/zalo-inbox-worker.md \
        zalo/connector.yaml
      ;;
  esac
}

echo "PLATFORM=$PLATFORM"
fail=0
for adapter in "${ADAPTERS[@]}"; do
  echo "enabled: $adapter"
  while IFS= read -r rel; do
    if [ -f "$ROOT/$rel" ]; then
      echo "  ok      $rel"
      # A file that exists but does not parse, or still carries
      # template placeholders, is not installable — say so here
      # instead of letting the first poll fail silently.
      case "$rel" in
        *.py)
          python3 -m py_compile "$ROOT/$rel" 2>/dev/null \
            || { echo "  SYNTAX  $rel does not compile" >&2; fail=1; } ;;
        *.sh)
          bash -n "$ROOT/$rel" 2>/dev/null \
            || { echo "  SYNTAX  $rel does not parse" >&2; fail=1; } ;;
      esac
      if grep -q 'YOUR_' "$ROOT/$rel" 2>/dev/null; then
        echo "  TODO    $rel still contains YOUR_* placeholders (fill in via env/unit/worker prompt before installing)"
      fi
    else
      echo "  MISSING $rel" >&2
      fail=1
    fi
  done < <(required_files "$adapter")
done

# Name the disabled side explicitly so it is clear nothing of it is needed.
for adapter in telegram zalo; do
  case " ${ADAPTERS[*]} " in
    *" $adapter "*) ;;
    *) echo "disabled: $adapter (not installed, no token needed)" ;;
  esac
done

if [ "$fail" -ne 0 ]; then
  echo "check FAILED: missing files for PLATFORM=$PLATFORM" >&2
  exit 1
fi
echo "check OK: PLATFORM=$PLATFORM"
