#!/usr/bin/env bash
# mousewatch.sh — detect and auto-release a stuck mouse button on X11.
#
# The bug: a mouse button (usually left) gets latched "down" in the X server
# with no matching release, so the desktop is stuck drawing a selection box and
# you lose control. Unplugging the dongle doesn't help — the down-state lives in
# X, not the mouse. This releases it without a reboot.
#
# Signature we trigger on: button held DOWN while the pointer is NOT MOVING for
# STILL_SECS. A real drag always moves the pointer; a stuck button doesn't.
#
# Subcommands:
#   watch     (default) run forever, auto-release when the button gets stuck
#   unstick   release any stuck buttons right now, then exit  (bind to a hotkey)
#   status    print the current button/movement state once, then exit
#
# No dependencies beyond `xinput` (already installed). If `xdotool` is present
# it's used for a cleaner release; otherwise we disable→enable the device.

set -u
export DISPLAY="${DISPLAY:-:0}"
[ -n "${XAUTHORITY:-}" ] || export XAUTHORITY="$HOME/.Xauthority"

# --- tunables (override via env) ------------------------------------------
STILL_SECS="${STILL_SECS:-8}"     # seconds of held+motionless before we release
INTERVAL="${INTERVAL:-0.4}"       # poll period, seconds
COOLDOWN="${COOLDOWN:-2}"         # pause after a release, seconds
MOUSE_ID="${MOUSE_ID:-}"          # force a device id; default = auto-detect
LOG="${LOG:-$HOME/.local/state/mousewatch.log}"
# --------------------------------------------------------------------------

mkdir -p "$(dirname "$LOG")" 2>/dev/null || true

log() { printf '%s  %s\n' "$(date '+%F %T')" "$*" | tee -a "$LOG" >&2; }

# First slave pointer with "mouse" in its name (excludes keyboards, XTEST,
# consumer-control nodes). Override with MOUSE_ID=<n> if it ever picks wrong.
find_mouse() {
  if [ -n "$MOUSE_ID" ]; then printf '%s' "$MOUSE_ID"; return; fi
  xinput list 2>/dev/null | grep -iP 'mouse\b' | grep -viP 'xtest|keyboard' \
    | grep -oP 'id=\K\d+' | head -1
}

# button[1] state and the two relative-movement counters, in one query.
snapshot() { xinput --query-state "$1" 2>/dev/null; }
btn_of()   { grep -oP 'button\[1\]=\K\w+'          <<<"$1"; }
vx_of()    { grep -oP 'valuator\[0\]=\K-?\d+'      <<<"$1"; }
vy_of()    { grep -oP 'valuator\[1\]=\K-?\d+'      <<<"$1"; }

release_buttons() {
  local id="$1"
  if command -v xdotool >/dev/null 2>&1; then
    xdotool mouseup 1 mouseup 2 mouseup 3 2>/dev/null
    log "released stuck button via xdotool"
  else
    # Disabling the device makes X emit releases for any held buttons;
    # re-enabling brings the mouse right back.
    xinput --disable "$id" 2>/dev/null
    sleep 0.3
    xinput --enable  "$id" 2>/dev/null
    log "released stuck button via xinput disable/enable (id=$id)"
  fi
}

cmd_unstick() {
  local id; id="$(find_mouse)"
  [ -n "$id" ] || { log "unstick: no mouse device found"; exit 1; }
  release_buttons "$id"
}

cmd_status() {
  local id snap; id="$(find_mouse)"
  [ -n "$id" ] || { echo "no mouse device found"; exit 1; }
  snap="$(snapshot "$id")"
  echo "device id : $id"
  echo "button[1] : $(btn_of "$snap")"
  echo "valuators : $(vx_of "$snap"),$(vy_of "$snap")"
}

cmd_watch() {
  local id snap btn vx vy lx ly still_since now held
  id="$(find_mouse)"
  [ -n "$id" ] || { log "watch: no mouse device found; exiting"; exit 1; }
  log "watching mouse id=$id  (release after ${STILL_SECS}s held+still)"
  trap 'log "stopped"; exit 0' INT TERM

  still_since=0; lx=""; ly=""
  while :; do
    snap="$(snapshot "$id")"
    if [ -z "$snap" ]; then
      # device vanished (replug / disable) — re-resolve and carry on
      sleep "$INTERVAL"; id="$(find_mouse)"; [ -n "$id" ] || { sleep 1; continue; }
      still_since=0; lx=""; ly=""; continue
    fi
    btn="$(btn_of "$snap")"; vx="$(vx_of "$snap")"; vy="$(vy_of "$snap")"
    now="$(date +%s)"

    if [ "$btn" = "down" ]; then
      if [ -z "$lx" ] || [ "$vx" != "$lx" ] || [ "$vy" != "$ly" ]; then
        # button just went down, or the pointer moved → not stuck; reset timer
        still_since="$now"; lx="$vx"; ly="$vy"
      fi
      held=$(( now - still_since ))
      if [ "$held" -ge "$STILL_SECS" ]; then
        log "STUCK: button down + no motion for ${held}s → releasing"
        release_buttons "$id"
        sleep "$COOLDOWN"
        still_since=0; lx=""; ly=""
      fi
    else
      still_since=0; lx=""; ly=""
    fi
    sleep "$INTERVAL"
  done
}

case "${1:-watch}" in
  watch)   cmd_watch ;;
  unstick) cmd_unstick ;;
  status)  cmd_status ;;
  *) echo "usage: $0 {watch|unstick|status}" >&2; exit 2 ;;
esac
