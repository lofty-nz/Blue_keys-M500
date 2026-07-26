#!/usr/bin/env bash
# =============================================================================
#  SteelSeries Apex M500 backlight — startup launcher   (auto-generated)
#
#  WHAT IT DOES
#    Launches the backlight controller GUI using the correct Python venv and the
#    'input' group (needed for keyboard Learn / reactive modes).
#
#  ONE-TIME SETUP  (do these once so it runs without sudo at every boot)
#    1) Device access (udev rule):
#         echo 'KERNEL=="hidraw*", SUBSYSTEM=="hidraw", ATTRS{idVendor}=="1038", ATTRS{idProduct}=="1607", MODE="0660", GROUP="input", TAG+="uaccess"' | sudo tee /etc/udev/rules.d/99-steelseries-m500.rules
#         sudo udevadm control --reload-rules && sudo udevadm trigger --subsystem-match=hidraw
#    2) Keyboard access (input group):
#         sudo usermod -aG input "$USER"
#    3) Reboot once (makes the group permanent everywhere), then replug the keyboard.
#
#  MAKE IT RUN AT STARTUP — pick ONE:
#    A) Mint/Cinnamon GUI:  Menu > Startup Applications > Add > Custom command:
#            bash "/home/andrew/M500 LED CONTROLLER/m500-startup.sh"
#    B) XDG autostart: use the "Install run-at-login" button in the app (it copies
#       m500-backlight.desktop into ~/.config/autostart/), or do it manually:
#            cp "/home/andrew/M500 LED CONTROLLER/m500-backlight.desktop" ~/.config/autostart/
#    C) systemd user service: see the commented unit at the bottom of this file.
#
#  HEADLESS ALTERNATIVE (a fixed effect, no window): replace the launch line below
#  with e.g.:   exec "/home/andrew/m500venv/bin/python" "/home/andrew/M500 LED CONTROLLER/m500ctl.py" --effect pulse
# =============================================================================

VENV_PY="/home/andrew/m500venv/bin/python"
GUI="/home/andrew/M500 LED CONTROLLER/m500gui.py"

# Run with the 'input' group active so /dev/input is readable.
if id -nG | tr ' ' '\n' | grep -qx input; then
    exec "$VENV_PY" "$GUI"
else
    exec sg input -c "'$VENV_PY' '$GUI'"
fi

# --- Optional: systemd user service (startup method C) -----------------------
# Save the block below as ~/.config/systemd/user/m500-backlight.service, then:
#     systemctl --user enable --now m500-backlight.service
# (GUI apps need a graphical session; XDG autostart/Startup Applications is more
#  reliable for the window. Use systemd mainly for the headless effect variant.)
#
#   [Unit]
#   Description=SteelSeries Apex M500 backlight controller
#   After=graphical-session.target
#
#   [Service]
#   ExecStart=/usr/bin/bash "/home/andrew/M500 LED CONTROLLER/m500-startup.sh"
#   Restart=on-failure
#
#   [Install]
#   WantedBy=default.target
