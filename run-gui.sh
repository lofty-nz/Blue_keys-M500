#!/usr/bin/env bash
# Launch the M500 GUI with the correct Python (venv) and the 'input' group active.
# Usage:  ./run-gui.sh [--tray]      (--tray starts hidden in the system tray)
set -e

VENV_PY="$HOME/m500venv/bin/python"
GUI="$HOME/M500 LED CONTROLLER/m500gui.py"

if [ ! -x "$VENV_PY" ]; then
    echo "error: venv python not found at $VENV_PY" >&2
    echo "create it with: python3 -m venv ~/m500venv && ~/m500venv/bin/pip install hid" >&2
    exit 1
fi

# Run with the 'input' group so /dev/input is readable (for Learn / reactive).
# 'sg' grants the group for this command only; if you've rebooted since being
# added to the group, it's already active and sg is just a harmless wrapper.
if id -nG | tr ' ' '\n' | grep -qx input; then
    exec "$VENV_PY" "$GUI" "$@"
else
    exec sg input -c "'$VENV_PY' '$GUI' $*"
fi
