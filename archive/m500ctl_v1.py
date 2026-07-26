#!/usr/bin/env python3
"""
m500ctl.py — cool backlight effects + live control for the SteelSeries Apex M500.

CONTROL (myryk OpenRGB apexM500 branch) — 33-byte OUTPUT reports to the vendor
interface (iface 1 / usage 0xFFC0 = /dev/hidraw4), report id 0x00 first:
    0x07 <v>   effect/speed   v=1 steady, v=2/3/4 hardware breathe (slow/med/fast)
    0x05 <b>   brightness     b = 0..100
    0x09       commit         applies + PERSISTS to onboard NVRAM

Animated effects send 0x07+0x05 per frame WITHOUT 0x09 -> volatile, no flash
wear (that's how OpenRGB applies a mode). Commit only happens on --save.

LIVE CONTROL: hold Right-Ctrl (the special key is invisible to Linux) + arrows:
    RCtrl + Left / Right  -> previous / next effect
    RCtrl + Up   / Down   -> speed / intensity up / down
Input is read from /dev/input (evdev) — run as root or be in the 'input' group:
    sudo usermod -aG input $USER   # then log out / back in

Only external dep: hidapi (pip `hid`). Everything else is stdlib.

USAGE
    m500ctl.py --list
    m500ctl.py --effect pulse
    m500ctl.py --effect strobe --speed 5
    m500ctl.py --effect breathe --speed 2            # hardware breathe (zero CPU)
    m500ctl.py --brightness 70                        # solid at 70
    m500ctl.py --morse "HELLO WORLD"
    m500ctl.py --watch                                # live RCtrl+arrows control
    m500ctl.py --watch --effect pulse --mod scrolllock
    m500ctl.py --restore                              # steady @ 100
    m500ctl.py --brightness 100 --save               # persist to the board
Ctrl-C always restores steady @ 100 and exits cleanly.
"""

import argparse
import glob
import math
import os
import random
import struct
import sys
import threading
import time

# ---------------------------------------------------------------- HID protocol
VID, PID          = 0x1038, 0x1607
USAGE_PAGE, IFACE = 0xFFC0, 1
PACKET            = 33
CMD_SPEED, CMD_BRIGHT, CMD_SAVE = 0x07, 0x05, 0x09
BRIGHT_MAX        = 100

# Effects you can cycle through live. 'breathe' is hardware; 'reactive' reacts to
# every keystroke; the rest are timed software animations.
CYCLE = ["solid", "breathe", "pulse", "heartbeat", "flicker", "strobe", "ramp", "reactive"]
STATIC = {"solid", "breathe"}          # set-once effects (no animation loop)

# Reactive mode: keystroke -> peak, then fade. Fade time (seconds) by speed.
REACT_FPS  = 60.0
REACT_FADE = {1: 3.0, 2: 2.2, 3: 1.5, 4: 1.0, 5: 0.6}


def die(msg, code=1):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


try:
    import hid
except ImportError:
    die("python 'hid' module not found. Install with: pip install hid "
        "(and the system libhidapi-hidraw0).")


def vendor_path():
    devs = hid.enumerate(VID, PID)
    if not devs:
        return None
    for d in devs:
        if d.get("usage_page") == USAGE_PAGE:
            return d["path"]
    for d in devs:
        if d.get("interface_number") == IFACE:
            return d["path"]
    return devs[0]["path"]


def _pkt(cmd, val=0x00):
    return bytes([0x00, cmd, 0x00, val] + [0x00] * (PACKET - 4))


class Device:
    def __init__(self):
        path = vendor_path()
        if path is None:
            die(f"SteelSeries Apex M500 not found ({VID:#06x}:{PID:#06x}). "
                f"Plugged in? udev rule installed?")
        p = path if isinstance(path, (bytes, bytearray)) else path.encode()
        try:
            self.h = hid.Device(path=p) if hasattr(hid, "Device") else self._cython(p)
        except (OSError, IOError) as e:
            die(f"could not open device: {e}. "
                f"Fix hidraw permissions (udev rule + replug) or run with sudo.")
        self.path = path.decode() if isinstance(path, (bytes, bytearray)) else path
        self._last = None

    def _cython(self, p):
        h = hid.device(); h.open_path(p); return h

    def frame(self, brightness, seven=1):
        """Volatile apply: set effect/speed byte + brightness. No commit."""
        b = max(0, min(BRIGHT_MAX, int(brightness)))
        if (seven, b) == self._last:
            return
        self._last = (seven, b)
        self.h.write(_pkt(CMD_SPEED, seven))
        self.h.write(_pkt(CMD_BRIGHT, b))

    def commit(self):
        self.h.write(_pkt(CMD_SAVE))

    def close(self):
        try:
            self.h.close()
        except Exception:
            pass


# ---------------------------------------------------------------- effects

def _mult(speed):
    return {1: 2.0, 2: 1.4, 3: 1.0, 4: 0.7, 5: 0.45}.get(int(speed), 1.0)


def _hw_speed(speed):
    return {1: 2, 2: 2, 3: 3, 4: 4, 5: 4}.get(int(speed), 3)   # 0x07 value for breathe


MORSE = {
    "A": ".-", "B": "-...", "C": "-.-.", "D": "-..", "E": ".", "F": "..-.",
    "G": "--.", "H": "....", "I": "..", "J": ".---", "K": "-.-", "L": ".-..",
    "M": "--", "N": "-.", "O": "---", "P": ".--.", "Q": "--.-", "R": ".-.",
    "S": "...", "T": "-", "U": "..-", "V": "...-", "W": ".--", "X": "-..-",
    "Y": "-.--", "Z": "--..", "0": "-----", "1": ".----", "2": "..---",
    "3": "...--", "4": "....-", "5": ".....", "6": "-....", "7": "--...",
    "8": "---..", "9": "----.",
}


def gen_frames(effect, speed, level, morse_text=""):
    """Yield (brightness, duration_ms) forever for the given effect."""
    m = _mult(speed)
    if effect == "pulse":
        steps, period = 48, 2600 * m
        fr = period / steps
        while True:
            for i in range(steps):
                yield int(level * (0.5 - 0.5 * math.cos(2 * math.pi * i / steps))), fr
    elif effect == "heartbeat":
        while True:
            yield level, 95 * m
            yield 0, 90 * m
            yield level, 95 * m
            yield 0, 520 * m
    elif effect == "flicker":
        while True:
            yield random.randint(int(level * 0.25), level), random.randint(30, 110) * m
    elif effect == "strobe":
        while True:
            yield level, 45 * m
            yield 0, 45 * m
    elif effect == "ramp":
        steps, period = 32, 1500 * m
        fr = period / steps
        while True:
            for i in range(steps):
                yield int(level * i / (steps - 1)), fr
            for i in range(steps):
                yield int(level * (1 - i / (steps - 1))), fr
    elif effect == "morse":
        unit = 130 * m
        while True:
            for ch in morse_text.upper():
                if ch == " ":
                    yield 0, unit * 7
                    continue
                code = MORSE.get(ch)
                if not code:
                    continue
                for sym in code:
                    yield level, unit * (3 if sym == "-" else 1)
                    yield 0, unit                       # gap between symbols
                yield 0, unit * 3                        # gap between letters
            yield 0, unit * 7                            # loop gap
    else:  # solid
        while True:
            yield level, 250


# ---------------------------------------------------------------- state + animator

class State:
    def __init__(self, effect, speed, level, morse_text=""):
        self.lock       = threading.Lock()
        self.effect     = effect
        self.speed      = speed
        self.level      = level
        self.morse_text = morse_text
        self.energy     = float(level)  # reactive mode current brightness
        self.gen        = 0          # bump to force the animator to rebuild
        self.stop       = False

    def snapshot(self):
        with self.lock:
            return self.effect, self.speed, self.level, self.morse_text, self.gen

    def bump(self):
        self.gen += 1

    def describe(self):
        with self.lock:
            extra = f" speed={self.speed}" if self.effect not in ("solid",) else ""
            return f"effect={self.effect} level={self.level}{extra}"


def animate(dev, state):
    while not state.stop:
        effect, speed, level, mtext, gen = state.snapshot()

        if effect == "breathe":                          # hardware effect, zero writes
            dev.frame(level, seven=_hw_speed(speed))
            while not state.stop and state.gen == gen:
                time.sleep(0.05)
            continue

        if effect == "solid":                            # static, one write
            dev.frame(level, seven=1)
            while not state.stop and state.gen == gen:
                time.sleep(0.05)
            continue

        if effect == "reactive":                         # keystroke -> peak, fade out
            decay = level / max(1.0, REACT_FADE.get(speed, 1.5) * REACT_FPS)
            interval = 1.0 / REACT_FPS
            while not state.stop and state.gen == gen:
                with state.lock:
                    cur = state.energy
                dev.frame(int(round(cur)), seven=1)
                with state.lock:
                    state.energy = max(0.0, state.energy - decay)
                time.sleep(interval)
            continue

        for b, ms in gen_frames(effect, speed, level, mtext):
            if state.stop or state.gen != gen:
                break
            dev.frame(b, seven=1)
            slept = 0.0
            while slept < ms:
                if state.stop or state.gen != gen:
                    break
                dt = min(20.0, ms - slept)
                time.sleep(dt / 1000.0)
                slept += dt


# ---------------------------------------------------------------- input (evdev)
_EV_FMT, EV_KEY = "llHHi", 0x01
_EV_SIZE = struct.calcsize(_EV_FMT)
KEY = {"left": 105, "right": 106, "up": 103, "down": 108,
       "rctrl": 97, "ralt": 100, "scrolllock": 70, "menu": 127, "capslock": 58}


def find_kbd_event():
    for p in glob.glob("/dev/input/by-id/*-event-kbd"):
        low = p.lower()
        if any(k in low for k in ("steelseries", "apex", "m500")):
            return os.path.realpath(p)
    try:
        with open("/proc/bus/input/devices") as f:
            name, handlers = "", []
            for line in f:
                line = line.rstrip("\n")
                if line.startswith("N: Name="):
                    name = line.split("=", 1)[1].strip('"').lower()
                elif line.startswith("H: Handlers="):
                    handlers = line.split("=", 1)[1].split()
                elif line == "":
                    if "apex m500" in name or ("steelseries" in name and "m500" in name):
                        for h in handlers:
                            if h.startswith("event"):
                                return "/dev/input/" + h
                    name, handlers = "", []
    except OSError:
        pass
    kbds = glob.glob("/dev/input/by-id/*-event-kbd")
    return os.path.realpath(kbds[0]) if kbds else None


def input_loop(state, mod_name, switching=True):
    mod = KEY[mod_name]
    path = find_kbd_event()
    if path is None:
        die("could not find the keyboard's /dev/input event node.")
    try:
        f = open(path, "rb", buffering=0)
    except PermissionError:
        die(f"permission denied reading {path}. Run with sudo, or: "
            f"sudo usermod -aG input $USER  (then re-login).")
    except OSError as e:
        die(f"could not open {path}: {e}")

    if switching:
        print(f"live: hold {mod_name.upper()} + arrows.  Left/Right=effect  Up/Down=speed. "
              f"Ctrl-C to restore & exit.")
    else:
        print("reactive: type anything — every keystroke flashes the backlight. "
              "Ctrl-C to restore & exit.")
    held = False
    try:
        while not state.stop:
            data = f.read(_EV_SIZE)
            if not data or len(data) < _EV_SIZE:
                continue
            _s, _us, etype, code, value = struct.unpack(_EV_FMT, data)
            if etype != EV_KEY:
                continue

            # Reactive mode: ANY key press pumps the backlight to peak.
            if value == 1:
                with state.lock:
                    if state.effect == "reactive":
                        state.energy = float(state.level)

            if not switching:
                continue
            if code == mod:
                held = value != 0
                continue
            if not held:
                continue

            changed = False
            with state.lock:
                if code == KEY["right"] and value == 1:
                    state.effect = CYCLE[(CYCLE.index(state.effect) + 1) % len(CYCLE)]
                    changed = True
                elif code == KEY["left"] and value == 1:
                    state.effect = CYCLE[(CYCLE.index(state.effect) - 1) % len(CYCLE)]
                    changed = True
                elif code == KEY["up"] and value in (1, 2):
                    state.speed = min(5, state.speed + 1); changed = True
                elif code == KEY["down"] and value in (1, 2):
                    state.speed = max(1, state.speed - 1); changed = True
                if changed:
                    state.bump()
            if changed:
                print("  " + state.describe())
    finally:
        f.close()


# ---------------------------------------------------------------- CLI

def main():
    ap = argparse.ArgumentParser(description="SteelSeries Apex M500 backlight effects")
    ap.add_argument("--effect", choices=CYCLE)
    ap.add_argument("--brightness", type=int, metavar="0-100")
    ap.add_argument("--speed", type=int, default=3, metavar="1-5")
    ap.add_argument("--morse", metavar="TEXT")
    ap.add_argument("--watch", action="store_true", help="live control (hold mod + arrows)")
    ap.add_argument("--mod", choices=["rctrl", "ralt", "scrolllock", "menu", "capslock"],
                    default="rctrl", help="modifier key for --watch (default rctrl)")
    ap.add_argument("--restore", action="store_true", help="steady @ 100")
    ap.add_argument("--save", action="store_true", help="persist current setting to NVRAM")
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()

    if args.list:
        print("effects:", ", ".join(CYCLE), "+ morse")
        print("  reactive = every keystroke flashes to max, then fades slowly")
        print("speed: 1 (slow) .. 5 (fast)   (reactive: fade time)")
        print("live:  hold RCtrl + Left/Right = effect, Up/Down = speed")
        return

    speed = max(1, min(5, args.speed))
    level = BRIGHT_MAX if args.brightness is None else max(0, min(BRIGHT_MAX, args.brightness))

    dev = Device()

    def restore():
        dev.frame(BRIGHT_MAX, seven=1)
        dev.close()

    try:
        if args.restore:
            dev.frame(BRIGHT_MAX, seven=1)
            print("restored: steady @ 100")
            if args.save:
                dev.commit(); print("saved to NVRAM")
            dev.close()
            return

        # Decide the starting effect.
        if args.morse:
            effect = "morse"
        elif args.effect:
            effect = args.effect
        elif args.watch:
            effect = "pulse"
        elif args.brightness is not None:
            effect = "solid"
        else:
            print("nothing to do. Try --effect pulse, --watch, --brightness N, or --list.")
            dev.close()
            return

        state = State(effect, speed, level, morse_text=args.morse or "")

        # Static one-shot (no watch, no animation): set and exit.
        if effect in STATIC and not args.watch:
            seven = _hw_speed(speed) if effect == "breathe" else 1
            dev.frame(level, seven=seven)
            print(f"set: {state.describe()}")
            if args.save:
                dev.commit(); print("saved to NVRAM")
            dev.close()
            return

        # Anything needing live key input: --watch (mode switching) or reactive mode.
        if args.watch or effect == "reactive":
            print(f"start: {state.describe()}")
            t = threading.Thread(target=animate, args=(dev, state), daemon=True)
            t.start()
            try:
                input_loop(state, args.mod, switching=args.watch)
            except KeyboardInterrupt:
                pass
            state.stop = True
            t.join(timeout=1.0)
            restore()
            print("\nrestored: steady @ 100")
            return

        # Foreground animated effect (no watch): animate in main thread.
        print(f"running: {state.describe()}   (Ctrl-C to stop)")
        try:
            animate(dev, state)
        except KeyboardInterrupt:
            state.stop = True
            restore()
            print("\nrestored: steady @ 100")
    except KeyboardInterrupt:
        try:
            restore()
        finally:
            print("\nrestored: steady @ 100")


if __name__ == "__main__":
    main()
