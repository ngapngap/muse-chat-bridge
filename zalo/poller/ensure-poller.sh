#!/usr/bin/env bash
# Idempotent installer/reviver for the Zalo poller systemd service.
#
# Canonical unit + program live under ~/workspace/zalo-bridge/ (the
# /etc copy is volatile across VM replacement). This script installs
# the unit if missing/changed, enables it, and starts/restarts it when
# it is not active or its heartbeat is stale (>90s). Called by the
# zalo-inbox hook watchdog and the zalo-poller-recovery cron.
#
# Exit 0 only when the service is active AND capture looks alive
# (fresh heartbeat, or just started and heartbeat appeared within the
# grace wait). Exit non-zero with the reason on stdout otherwise.
#
# Note: during cutover / hook fallback another consumer may hold
# poll.lock; the service then restart-loops (exit 75) while THAT
# consumer keeps the heartbeat fresh. Active + fresh heartbeat is
# success in that case too — capture is happening either way.
set -uo pipefail

BRIDGE_DIR="${ZALO_BRIDGE_DIR:-$HOME/workspace/zalo-bridge}"
STATE_DIR="${ZALO_STATE_DIR:-$HOME/workspace/custom-connectors/custom.zalo/state}"
UNIT_SRC="$BRIDGE_DIR/zalo-poller.service"
UNIT_DEST="${ZALO_UNIT_DEST:-/etc/systemd/system/zalo-poller.service}"
SERVICE="zalo-poller.service"
HEARTBEAT="$STATE_DIR/heartbeat.txt"
STALE_S=90
GRACE_S=15

fail() { echo "ensure-poller: FAIL: $*"; exit 1; }

[ -f "$UNIT_SRC" ] || fail "canonical unit missing: $UNIT_SRC"
[ -f "$BRIDGE_DIR/zalo_poller.py" ] || fail "poller program missing: $BRIDGE_DIR/zalo_poller.py"
# Refuse to install a template unit: unfilled YOUR_* placeholders
# would run capture with a fake identity (every DM filtered out) or
# as the wrong user, while looking successfully installed.
if grep -q 'YOUR_' "$UNIT_SRC"; then
  fail "unit still contains YOUR_* placeholders: fill in user, ids and paths in $UNIT_SRC first"
fi
unit_user="$(sed -n 's/^User=//p' "$UNIT_SRC" | head -n 1)"
if [ -z "$unit_user" ] || [ "$unit_user" = "root" ] || [ "$unit_user" = "0" ]; then
  fail "unit must set User= to the non-root bridge owner (got: '${unit_user:-<missing>}')"
fi
command -v systemctl >/dev/null 2>&1 || fail "systemctl not available"

changed=0
if ! cmp -s "$UNIT_SRC" "$UNIT_DEST" 2>/dev/null; then
  cp "$UNIT_SRC" "$UNIT_DEST" || fail "cannot install unit to $UNIT_DEST"
  changed=1
  echo "ensure-poller: unit installed/updated"
fi
if [ "$changed" = "1" ]; then
  systemctl daemon-reload || fail "systemctl daemon-reload failed"
fi
systemctl enable "$SERVICE" >/dev/null 2>&1 || fail "systemctl enable $SERVICE failed"

heartbeat_age() {
  local hb
  hb=$(cat "$HEARTBEAT" 2>/dev/null || echo 0)
  case "$hb" in ''|*[!0-9]*) hb=0;; esac
  echo $(( $(date +%s) - hb ))
}

active_state() { systemctl is-active "$SERVICE" 2>/dev/null || true; }

state="$(active_state)"
age="$(heartbeat_age)"
action="none"
if [ "$changed" = "1" ] && [ "$state" = "active" ]; then
  systemctl restart "$SERVICE" || fail "systemctl restart after unit change failed"
  action="restarted (unit changed)"
elif [ "$state" != "active" ]; then
  systemctl reset-failed "$SERVICE" >/dev/null 2>&1 || true
  systemctl start "$SERVICE" || fail "systemctl start failed (state was: $state)"
  action="started"
elif [ "$age" -gt "$STALE_S" ]; then
  # Active but not capturing: hung poller, or lock held by a dead-end
  # consumer. Restarting the service is safe either way (flock guards
  # the single-consumer rule).
  systemctl restart "$SERVICE" || fail "systemctl restart failed (heartbeat age ${age}s)"
  action="restarted (heartbeat was ${age}s old)"
fi

# Grace wait: a just-started poller writes its heartbeat immediately,
# unless another consumer holds the lock (then that consumer owns the
# heartbeat and it should already be fresh).
deadline=$(( $(date +%s) + GRACE_S ))
while true; do
  state="$(active_state)"
  age="$(heartbeat_age)"
  if [ "$state" = "active" ] && [ "$age" -le "$STALE_S" ]; then
    echo "ensure-poller: ok (action=$action state=$state heartbeat_age=${age}s)"
    exit 0
  fi
  # Restart-looping on lock contention shows as activating/auto-restart;
  # with a fresh heartbeat that still means capture is alive.
  if [ "$age" -le "$STALE_S" ] && [ "$state" = "activating" ]; then
    echo "ensure-poller: ok (action=$action state=$state heartbeat_age=${age}s, lock likely held by other consumer)"
    exit 0
  fi
  if [ "$(date +%s)" -ge "$deadline" ]; then
    fail "service not capturing after ${GRACE_S}s grace (action=$action state=$state heartbeat_age=${age}s)"
  fi
  sleep 1
done
