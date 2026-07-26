#!/usr/bin/env python3
"""
m500gui.py — GUI controller for the SteelSeries Apex M500 blue backlight.

Effects, brightness, speed, reactive typing mode, and a LEARN panel that binds
your keyboard's special-key layer: hold your special key + press an arrow, and
the tool captures whatever code that combo actually emits, then triggers on it.
(The special key itself is invisible to Linux — it only changes what the other
keys report — so we bind to the resulting codes rather than the special key.)

Deps: hidapi (pip `hid`) + Tk (`sudo apt install python3-tk`). Rest is stdlib.

Run (needs hidraw + /dev/input access):
    ~/m500venv/bin/python m500gui.py
If you hit permission errors, add yourself to the input group and make sure the
udev rule is active, then re-login (avoids running the GUI as root):
    sudo usermod -aG input $USER
"""

import glob
import json
import math
import os
import queue
import random
import select
import struct
import sys
import threading
import time
import webbrowser

import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext

# Optional system-tray support (pip install pystray pillow). Degrades gracefully.
try:
    import pystray
    from PIL import Image, ImageDraw
    TRAY_OK = True
except Exception:
    TRAY_OK = False

# ---------------------------------------------------------------- HID protocol
VID, PID          = 0x1038, 0x1607
USAGE_PAGE, IFACE = 0xFFC0, 1
PACKET            = 33
CMD_SPEED, CMD_BRIGHT, CMD_SAVE = 0x07, 0x05, 0x09
BRIGHT_MAX        = 100

CYCLE  = ["solid", "breathe", "pulse", "throb", "heartbeat", "blink", "flicker",
          "twinkle", "candle", "strobe", "alarm", "sawtooth", "ramp", "reactive"]
SPEED_MIN, SPEED_MAX = 1, 100
REACT_FPS = 60.0

# HW = firmware holds the state on the keyboard (no per-frame writes); SW = this
# app renders the animation frame-by-frame over USB. Only 'solid' is firmware-held
# now (breathe renders in software so the minimum-brightness floor applies).
HW_EFFECTS = {"solid"}


def effect_kind(effect):
    return "HW" if effect in HW_EFFECTS else "SW"

CONFIG_FILE = os.path.join(os.path.expanduser("~"), ".config", "m500-backlight",
                           "settings.json")


def load_config():
    try:
        with open(CONFIG_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}

try:
    import hid
except ImportError:
    print("error: python 'hid' module not found (pip install hid)", file=sys.stderr)
    sys.exit(1)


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
            raise RuntimeError(f"Apex M500 not found ({VID:#06x}:{PID:#06x}).")
        p = path if isinstance(path, (bytes, bytearray)) else path.encode()
        self.h = hid.Device(path=p) if hasattr(hid, "Device") else self._cython(p)
        self.path = path.decode() if isinstance(path, (bytes, bytearray)) else path
        self._last = None

    def _cython(self, p):
        h = hid.device(); h.open_path(p); return h

    def frame(self, brightness, seven=1):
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
def _clamp_speed(speed):
    return max(SPEED_MIN, min(SPEED_MAX, int(speed)))


def _speed_t(speed):
    """Normalized 0.0 (slowest) .. 1.0 (fastest) across the SPEED_MIN..MAX range,
    so the curves below keep the same endpoints regardless of the slider's steps."""
    s = _clamp_speed(speed)
    return (s - SPEED_MIN) / (SPEED_MAX - SPEED_MIN)


def _mult(speed):
    return 2.5 * (0.134 ** _speed_t(speed))   # slow≈2.5 .. fast≈0.335 (was s1..s10)


def _fade(speed):
    return 3.6 * (0.167 ** _speed_t(speed))   # reactive fade seconds: slow≈3.6 .. fast≈0.60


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
    m = _mult(speed)
    if effect == "pulse":
        steps, period = 48, 2600 * m; fr = period / steps
        while True:
            for i in range(steps):
                yield int(level * (0.5 - 0.5 * math.cos(2 * math.pi * i / steps))), fr
    elif effect == "throb":                      # like pulse but never fully off
        floor = int(level * 0.2)
        steps, period = 48, 2400 * m; fr = period / steps
        while True:
            for i in range(steps):
                yield int(floor + (level - floor) * (0.5 - 0.5 * math.cos(2 * math.pi * i / steps))), fr
    elif effect == "heartbeat":
        while True:
            yield level, 95 * m; yield 0, 90 * m; yield level, 95 * m; yield 0, 520 * m
    elif effect == "blink":                      # slow hard on/off
        while True:
            yield level, 340 * m; yield 0, 340 * m
    elif effect == "flicker":
        while True:
            yield random.randint(int(level * 0.25), level), random.randint(30, 110) * m
    elif effect == "twinkle":                    # gentle random shimmer
        while True:
            yield random.randint(int(level * 0.4), level), random.randint(60, 170) * m
    elif effect == "candle":                     # warm candle-like flutter (stays high)
        while True:
            yield random.randint(int(level * 0.55), level), random.randint(45, 130) * m
    elif effect == "strobe":
        while True:
            yield level, 45 * m; yield 0, 45 * m
    elif effect == "alarm":                      # 3 fast flashes, then a pause
        while True:
            for _ in range(3):
                yield level, 55 * m; yield 0, 55 * m
            yield 0, 450 * m
    elif effect == "sawtooth":                   # fade up, snap to dark
        steps, period = 28, 900 * m; fr = period / steps
        while True:
            for i in range(steps):
                yield int(level * i / (steps - 1)), fr
            yield 0, 40 * m
    elif effect == "ramp":
        steps, period = 32, 1500 * m; fr = period / steps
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
                    yield 0, unit * 7; continue
                code = MORSE.get(ch)
                if not code:
                    continue
                for sym in code:
                    yield level, unit * (3 if sym == "-" else 1)
                    yield 0, unit
                yield 0, unit * 3
            yield 0, unit * 7
    else:  # solid
        while True:
            yield level, 250


class State:
    def __init__(self):
        self.lock       = threading.Lock()
        self.effect     = "pulse"
        self.speed      = 25
        self.level      = BRIGHT_MAX
        self.floor      = 0            # minimum brightness — light never dips below this
        self.react_max  = BRIGHT_MAX   # ceiling a keystroke pumps reactive/overlay to
        self.react_fade = 25           # decay rate for reactive/overlay (1 slow .. 100 fast)
        self.morse_text = ""
        self.energy     = float(BRIGHT_MAX)
        self.overlay    = False        # keystroke -> max boost on top of the effect
        self.gen        = 0
        self.stop       = False
        self.save_req   = False

    def snapshot(self):
        with self.lock:
            return self.effect, self.speed, self.level, self.morse_text, self.gen

    def bump(self):
        self.gen += 1


def animate(dev, state):
    while not state.stop:
        try:
            _animate_once(dev, state)
        except Exception as e:               # never let the control thread die silently
            print("animator error:", repr(e), file=sys.stderr)
            time.sleep(0.2)


def _animate_once(dev, state):
    while not state.stop:
        if state.save_req:
            with state.lock:
                state.save_req = False
            dev.commit()

        with state.lock:
            effect, speed, level = state.effect, state.speed, state.level
            mtext, overlay, gen = state.morse_text, state.overlay, state.gen
            react_fade, floor = state.react_fade, state.floor

        def changed():
            return state.stop or state.gen != gen or state.save_req

        # Never let the light drop below the user's minimum (floor <= peak).
        def emit(b, seven=1):
            dev.frame(max(floor, int(b)), seven=seven)

        # Standalone reactive: brightness IS the decaying keystroke energy.
        if effect == "reactive":
            decay = BRIGHT_MAX / max(1.0, _fade(react_fade) * REACT_FPS)
            interval = 1.0 / REACT_FPS
            while not changed():
                with state.lock:
                    cur = state.energy
                emit(int(round(cur)), seven=1)
                with state.lock:
                    state.energy = max(0.0, state.energy - decay)
                time.sleep(interval)
            continue

        # Solid: firmware-held static level, zero-write idle (unless overlaying).
        if effect == "solid" and not overlay:
            emit(level, seven=1)
            while not changed():
                time.sleep(0.05)
            continue

        # Software rendering, optionally boosted by decaying keystroke energy.
        # breathe now renders in software (as a pulse) so the minimum floor applies.
        base = "pulse" if effect == "breathe" else effect
        decay = BRIGHT_MAX / max(1.0, _fade(react_fade) * REACT_FPS)
        interval = 1.0 / REACT_FPS
        for b, ms in gen_frames(base, speed, level, mtext):
            if changed():
                break
            elapsed = 0.0
            while elapsed < ms:
                if changed():
                    break
                if overlay:
                    with state.lock:
                        e = state.energy
                        state.energy = max(0.0, state.energy - decay)
                    out = max(int(b), int(round(e)))
                else:
                    out = int(b)
                emit(out, seven=1)
                time.sleep(interval)
                elapsed += interval * 1000.0


# ---------------------------------------------------------------- evdev reader
_EV_FMT, EV_KEY = "llHHi", 0x01
_EV_SIZE = struct.calcsize(_EV_FMT)

# Linux input-event key codes -> friendly names (common subset, for the monitor).
KEY_NAMES = {
    1: "Esc", 2: "1", 3: "2", 4: "3", 5: "4", 6: "5", 7: "6", 8: "7", 9: "8",
    10: "9", 11: "0", 12: "-", 13: "=", 14: "Backspace", 15: "Tab", 16: "Q",
    17: "W", 18: "E", 19: "R", 20: "T", 21: "Y", 22: "U", 23: "I", 24: "O",
    25: "P", 26: "[", 27: "]", 28: "Enter", 29: "L-Ctrl", 30: "A", 31: "S",
    32: "D", 33: "F", 34: "G", 35: "H", 36: "J", 37: "K", 38: "L", 39: ";",
    40: "'", 41: "`", 42: "L-Shift", 43: "\\", 44: "Z", 45: "X", 46: "C",
    47: "V", 48: "B", 49: "N", 50: "M", 51: ",", 52: ".", 53: "/",
    54: "R-Shift", 55: "KP-*", 56: "L-Alt", 57: "Space", 58: "CapsLock",
    59: "F1", 60: "F2", 61: "F3", 62: "F4", 63: "F5", 64: "F6", 65: "F7",
    66: "F8", 67: "F9", 68: "F10", 69: "NumLock", 70: "ScrollLock",
    71: "KP-7", 72: "KP-8", 73: "KP-9", 74: "KP--", 75: "KP-4", 76: "KP-5",
    77: "KP-6", 78: "KP-+", 79: "KP-1", 80: "KP-2", 81: "KP-3", 82: "KP-0",
    83: "KP-.", 87: "F11", 88: "F12", 96: "KP-Enter", 97: "R-Ctrl",
    98: "KP-/", 100: "R-Alt", 102: "Home", 103: "Up", 104: "PageUp",
    105: "Left", 106: "Right", 107: "End", 108: "Down", 109: "PageDown",
    110: "Insert", 111: "Delete", 113: "Mute", 114: "Vol-Down",
    115: "Vol-Up", 116: "Power", 119: "Pause", 125: "L-Meta", 126: "R-Meta",
    127: "Menu", 163: "NextTrack", 164: "Play/Pause", 165: "PrevTrack",
    166: "Stop",
}
_EV_VALUE_NAMES = {0: "up", 1: "down", 2: "repeat"}


def find_kbd_events():
    """Return ALL SteelSeries keyboard event nodes (M500 exposes two); fall back
    to every keyboard node so we don't miss whichever one carries the keys."""
    ss = []
    for p in glob.glob("/dev/input/by-id/*-event-kbd"):
        if any(k in p.lower() for k in ("steelseries", "apex", "m500")):
            ss.append(os.path.realpath(p))
    if not ss:
        ss = [os.path.realpath(p) for p in glob.glob("/dev/input/by-id/*-event-kbd")]
    return sorted(set(ss))


def kb_reader(files, names, q, stop_event):
    """Background: push (code, value, node) key events from any open file onto q.
    `node` is the short device-node label so the monitor can show which of the
    keyboard's event nodes emitted each key (the M500 exposes two)."""
    try:
        while not stop_event.is_set():
            r, _, _ = select.select(files, [], [], 0.2)
            for f in r:
                data = f.read(_EV_SIZE)
                if not data or len(data) < _EV_SIZE:
                    continue
                _s, _us, etype, code, value = struct.unpack(_EV_FMT, data)
                if etype == EV_KEY:
                    q.put((code, value, names.get(f, "?")))
    finally:
        for f in files:
            try:
                f.close()
            except Exception:
                pass


# ---------------------------------------------------------------- GUI
ACTIONS = [("prev", "◀ Prev effect"), ("next", "Next effect ▶"),
           ("faster", "▲ Faster"), ("slower", "▼ Slower"),
           ("bright_up", "☀ Brightness up"), ("bright_down", "☼ Brightness down")]
BRIGHT_STEP = 10   # global brightness increment per keyboard press
SPEED_STEP  = 5    # speed increment per keyboard faster/slower press (1..100 scale)


def _tray_image():
    """A small keyboard-ish icon for the system tray."""
    img = Image.new("RGB", (64, 64), (18, 18, 28))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([6, 18, 58, 46], radius=6, outline=(80, 150, 255), width=3)
    d.rectangle([14, 26, 50, 32], fill=(80, 150, 255))
    d.rectangle([22, 36, 42, 40], fill=(80, 150, 255))
    return img


class App:
    def __init__(self, root, dev):
        self.root = root
        self.dev = dev
        self.state = State()
        self.bindings = {}                 # action -> chord (sorted list of keycodes)
        self.learn_action = None           # action currently being learned
        self.learn_chord = set()           # largest simultaneously-held set this window
        self.held = set()                  # keycodes currently pressed (for chord match)
        self.tray = None                   # pystray Icon when minimized to tray

        root.title("Apex M500 — Backlight Controller")
        root.protocol("WM_DELETE_WINDOW", self.on_quit)
        pad = {"padx": 8, "pady": 4}

        # ---- Row 0: Effect list (left)  |  Brightness/Reactive/Speed (right) ----
        # Effect — collapsible list; one row per effect: radio + HW/SW tag + combine.
        ef = ttk.LabelFrame(root, text="Effect")
        ef.grid(row=0, column=0, sticky="nsew", **pad)
        self.effects_collapsed = False
        self.effects_toggle = ttk.Button(ef, style="Toolbutton", command=self.toggle_effects)
        self.effects_toggle.grid(row=0, column=0, sticky="ew", padx=4, pady=2)
        inner = ttk.Frame(ef)
        inner.grid(row=1, column=0, sticky="ew")
        self.effects_inner = inner
        self.effect_var = tk.StringVar(value=self.state.effect)
        self.combine_vars = {}
        options = CYCLE + ["morse"]
        for i, eff in enumerate(options):
            ttk.Radiobutton(inner, text=eff, value=eff, variable=self.effect_var,
                            command=self.on_effect, width=10)\
                .grid(row=i, column=0, sticky="w", padx=6, pady=1)
            ttk.Label(inner, text=effect_kind(eff), width=3,
                      foreground=("#c07000" if effect_kind(eff) == "HW" else "#2a7f2a"))\
                .grid(row=i, column=1, sticky="w", padx=(0, 6), pady=1)
            cv = tk.BooleanVar(value=False)
            self.combine_vars[eff] = cv
            ttk.Checkbutton(inner, text="+ keystroke → max", variable=cv,
                            command=self.on_effect)\
                .grid(row=i, column=2, sticky="w", padx=6, pady=1)
        self.morse_entry = ttk.Entry(inner, width=16)
        self.morse_entry.insert(0, "SUPER COOL")
        self.morse_entry.grid(row=options.index("morse"), column=3, padx=6)
        self._update_effects_toggle()

        # Right column: stack Brightness, Reactive, Speed beside the effect list.
        right = ttk.Frame(root)
        right.grid(row=0, column=1, sticky="nsew")

        bf = ttk.LabelFrame(right, text="Global settings")
        bf.grid(row=0, column=0, sticky="new", **pad)
        ttk.Label(bf, text="Brightness (level)").grid(row=0, column=0, sticky="w", padx=8)
        self.bright = tk.Scale(bf, from_=0, to=100, orient="horizontal", length=240,
                               command=self.on_bright)
        self.bright.set(self.state.level)
        self.bright.grid(row=1, column=0, padx=8, pady=(0, 2))
        # Minimum — the light never dips below this, so effects that dip to dark
        # (pulse, blink, reactive between keystrokes…) keep a floor glow.
        ttk.Label(bf, text="Minimum (floor)").grid(row=2, column=0, sticky="w", padx=8)
        self.floor = tk.Scale(bf, from_=0, to=100, orient="horizontal", length=240,
                              command=self.on_floor)
        self.floor.set(self.state.floor)
        self.floor.grid(row=3, column=0, padx=8, pady=(0, 2))
        # Speed / fade — 1 (slow) .. 100 (fast); higher resolution than before.
        ttk.Label(bf, text="Speed / fade (slow → fast)").grid(row=4, column=0, sticky="w", padx=8)
        self.speed = tk.Scale(bf, from_=SPEED_MIN, to=SPEED_MAX, orient="horizontal",
                              length=240, resolution=1, command=self.on_speed)
        self.speed.set(self.state.speed)
        self.speed.grid(row=5, column=0, padx=8, pady=(0, 6))

        # Reactive — controls for the reactive effect and any effect with
        # '+ keystroke → max' enabled. Peak = ceiling a keystroke pumps to;
        # fade = how fast that peak decays back down.
        rf = ttk.LabelFrame(right, text="Reactive")
        rf.grid(row=1, column=0, sticky="new", **pad)
        ttk.Label(rf, text="Max (keystroke peak)").grid(row=0, column=0, sticky="w", padx=8)
        self.react_max = tk.Scale(rf, from_=0, to=100, orient="horizontal", length=240,
                                  command=self.on_react_max)
        self.react_max.set(self.state.react_max)
        self.react_max.grid(row=1, column=0, padx=8, pady=(0, 2))
        ttk.Label(rf, text="Fade speed (slow → fast)").grid(row=2, column=0, sticky="w", padx=8)
        self.react_fade = tk.Scale(rf, from_=SPEED_MIN, to=SPEED_MAX, orient="horizontal",
                                   length=240, resolution=1, command=self.on_react_fade)
        self.react_fade.set(self.state.react_fade)
        self.react_fade.grid(row=3, column=0, padx=8, pady=(0, 6))

        # ---- Row 1: Keyboard control — learn buttons (left) | monitor (right) ----
        kf = ttk.LabelFrame(root, text="Keyboard control (learn a key or chord, e.g. Ctrl+Up)")
        kf.grid(row=1, column=0, columnspan=2, sticky="ew", **pad)
        self.kb_enabled = tk.BooleanVar(value=False)
        ttk.Checkbutton(kf, text="Enable keyboard control", variable=self.kb_enabled)\
            .grid(row=0, column=0, columnspan=2, sticky="w", **pad)

        # Learn pane (left half of the keyboard frame)
        lf = ttk.Frame(kf)
        lf.grid(row=1, column=0, sticky="nw", padx=4, pady=4)
        self.learn_labels = {}
        self.learn_btns = {}
        self.learn_text = {}
        for i, (act, txt) in enumerate(ACTIONS):
            b = ttk.Button(lf, text="Learn: " + txt, width=20,
                           command=lambda a=act: self.start_learn(a))
            b.grid(row=i, column=0, padx=4, pady=2)
            self.learn_btns[act] = b
            self.learn_text[act] = "Learn: " + txt
            lbl = ttk.Label(lf, text="(unbound)")
            lbl.grid(row=i, column=1, sticky="w", padx=6, pady=2)
            self.learn_labels[act] = lbl
        ttk.Label(lf, text="Click Learn, then hold the whole combo (e.g. Ctrl+Up) for ~1.5s.")\
            .grid(row=len(ACTIONS), column=0, columnspan=2, sticky="w", padx=4, pady=(4, 0))

        # Monitor pane (right half, side by side with the learn pane)
        mf = ttk.LabelFrame(kf, text="Keystroke monitor")
        mf.grid(row=1, column=1, sticky="nsew", padx=4, pady=4)
        self.monitor_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(mf, text="Show keys as I press them",
                        variable=self.monitor_var, command=self.on_monitor_toggle)\
            .grid(row=0, column=0, sticky="w", padx=6, pady=2)
        ttk.Button(mf, text="Clear", command=self.clear_monitor)\
            .grid(row=0, column=1, sticky="e", padx=4, pady=2)
        self.monitor_log = scrolledtext.ScrolledText(mf, height=9, width=38,
                                                      state="disabled", wrap="none")
        self.monitor_log.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=6, pady=(0, 6))

        # ---- Row 2: action buttons (span both columns) ----
        pf = ttk.Frame(root)
        pf.grid(row=2, column=0, columnspan=2, sticky="ew", **pad)
        ttk.Button(pf, text="Restore (steady 100)", command=self.on_restore).grid(row=0, column=0, padx=4)
        ttk.Button(pf, text="Save to keyboard", command=self.on_save).grid(row=0, column=1, padx=4)
        ttk.Button(pf, text="Generate startup script", command=self.on_gen_startup)\
            .grid(row=0, column=2, padx=4)
        ttk.Button(pf, text="Install run-at-login", command=self.on_install_autostart)\
            .grid(row=0, column=3, padx=4)
        ttk.Button(pf, text="Help / About", command=self.on_help).grid(row=0, column=4, padx=4)
        ttk.Button(pf, text="Quit", command=self.on_quit).grid(row=0, column=5, padx=4)
        self.tray_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(pf, text="Minimize to tray (closing hides to tray)",
                        variable=self.tray_var, command=self.on_tray_toggle)\
            .grid(row=1, column=0, columnspan=6, sticky="w", padx=4, pady=(6, 0))

        # ---- Row 3: status ----
        self.status = ttk.Label(root, text="", relief="sunken", anchor="w")
        self.status.grid(row=3, column=0, columnspan=2, sticky="ew", **pad)

        # evdev: open all keyboard nodes up front so permission errors show now.
        self.kb_queue = queue.Queue()
        self.kb_stop = threading.Event()
        self.kb_files = []
        self.kb_names = {}                 # file object -> short node label
        errs = []
        nodes = find_kbd_events()
        for path in nodes:
            try:
                f = open(path, "rb", buffering=0)
                self.kb_files.append(f)
                self.kb_names[f] = os.path.basename(path)
            except OSError as e:
                errs.append(f"{os.path.basename(path)}: {e}")
        self.kb_ok = bool(self.kb_files)
        if self.kb_ok:
            threading.Thread(target=kb_reader,
                             args=(self.kb_files, self.kb_names, self.kb_queue, self.kb_stop),
                             daemon=True).start()
        else:
            print("keyboard input unavailable:", "; ".join(errs) or "no node found",
                  file=sys.stderr)

        # animator thread
        self.anim = threading.Thread(target=animate, args=(self.dev, self.state), daemon=True)
        self.anim.start()

        # restore saved settings from the last session
        self.apply_settings(load_config())

        if not self.kb_ok:
            self.set_status("no keyboard access — Learn/reactive disabled. "
                            "Add user to 'input' group (or newgrp input) & re-launch.")
        else:
            self.refresh_status()
        self.root.after(30, self.poll_keys)

    # -- widget callbacks --
    def on_effect(self, *_):
        eff = self.effect_var.get()
        with self.state.lock:
            self.state.effect = eff
            if eff == "morse":
                self.state.morse_text = self.morse_entry.get()
            self.state.overlay = self.combine_vars[eff].get()
            self.state.bump()
        self._update_effects_toggle()
        self.refresh_status()

    def toggle_effects(self):
        self.effects_collapsed = not self.effects_collapsed
        if self.effects_collapsed:
            self.effects_inner.grid_remove()
        else:
            self.effects_inner.grid()
        self._update_effects_toggle()

    def _update_effects_toggle(self):
        arrow = "▶" if self.effects_collapsed else "▼"
        eff = self.effect_var.get()
        self.effects_toggle.config(
            text=f"{arrow}  Effect: {eff} ({effect_kind(eff)})   "
                 f"(click to {'expand' if self.effects_collapsed else 'collapse'}; "
                 f"✓ = combine w/ keystroke→max)")

    def on_help(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "help.html")
        if not os.path.exists(path):
            messagebox.showinfo("Help", "help.html not found next to the application.")
            return
        webbrowser.open("file://" + path)

    def on_bright(self, val):
        with self.state.lock:
            self.state.level = int(float(val))
            self.state.bump()
        self.refresh_status()

    def on_floor(self, val):
        with self.state.lock:
            self.state.floor = int(float(val))
            self.state.bump()
        self.refresh_status()

    def on_react_max(self, val):
        with self.state.lock:
            self.state.react_max = int(float(val))
        self.refresh_status()

    def on_react_fade(self, val):
        with self.state.lock:
            self.state.react_fade = int(float(val))
            self.state.bump()
        self.refresh_status()

    def on_speed(self, val):
        with self.state.lock:
            self.state.speed = int(float(val))
            self.state.bump()
        self.refresh_status()

    def on_restore(self):
        self.effect_var.set("solid")
        self.bright.set(100)
        with self.state.lock:
            self.state.effect = "solid"; self.state.level = 100; self.state.bump()
        self.refresh_status()

    def on_save(self):
        # CMD_SAVE commits the keyboard's onboard profile. This app only manages
        # lighting, so committing can overwrite onboard key bindings / a special-key
        # layer with blanks. Make the risk explicit before writing NVRAM.
        if not messagebox.askyesno(
                "Save to keyboard — read this first",
                "This writes the current LIGHTING to the keyboard's onboard memory so "
                "it persists without the app.\n\n"
                "WARNING: it commits the keyboard's whole onboard profile. If you rely on "
                "a special-key layer or custom key bindings stored on the keyboard, this "
                "can overwrite them (they are NOT re-applied by this app).\n\n"
                "Continue only if you don't use onboard key remapping.\n\nSave now?",
                default="no", icon="warning"):
            self.set_status("save cancelled")
            return
        with self.state.lock:
            self.state.save_req = True
        self.set_status("saved current lighting to keyboard NVRAM")

    # -- startup / autostart --
    def _paths(self):
        here = os.path.dirname(os.path.abspath(__file__))
        return {
            "dir":    here,
            "py":     sys.executable,                       # the venv python we run under
            "gui":    os.path.abspath(__file__),
            "script": os.path.join(here, "m500-startup.sh"),
            "desktop": os.path.join(here, "m500-backlight.desktop"),
        }

    def _write_startup_script(self):
        p = self._paths()
        content = f'''#!/usr/bin/env bash
# =============================================================================
#  SteelSeries Apex M500 backlight — startup launcher   (auto-generated)
#
#  WHAT IT DOES
#    Launches the backlight controller GUI using the correct Python venv and the
#    'input' group (needed for keyboard Learn / reactive modes).
#
#  ONE-TIME SETUP  (do these once so it runs without sudo at every boot)
#    1) Device access (udev rule):
#         echo 'KERNEL=="hidraw*", SUBSYSTEM=="hidraw", ATTRS{{idVendor}}=="1038", ATTRS{{idProduct}}=="1607", MODE="0660", GROUP="input", TAG+="uaccess"' | sudo tee /etc/udev/rules.d/99-steelseries-m500.rules
#         sudo udevadm control --reload-rules && sudo udevadm trigger --subsystem-match=hidraw
#    2) Keyboard access (input group):
#         sudo usermod -aG input "$USER"
#    3) Reboot once (makes the group permanent everywhere), then replug the keyboard.
#
#  MAKE IT RUN AT STARTUP — pick ONE:
#    A) Mint/Cinnamon GUI:  Menu > Startup Applications > Add > Custom command:
#            bash "{p['script']}"
#    B) XDG autostart: use the "Install run-at-login" button in the app (it copies
#       {os.path.basename(p['desktop'])} into ~/.config/autostart/), or do it manually:
#            cp "{p['desktop']}" ~/.config/autostart/
#    C) systemd user service: see the commented unit at the bottom of this file.
#
#  HEADLESS ALTERNATIVE (a fixed effect, no window): replace the launch line below
#  with e.g.:   exec "{p['py']}" "{p['dir']}/m500ctl.py" --effect pulse
# =============================================================================

VENV_PY="{p['py']}"
GUI="{p['gui']}"

# Run with the 'input' group active so /dev/input is readable.
if id -nG | tr ' ' '\\n' | grep -qx input; then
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
#   ExecStart=/usr/bin/bash "{p['script']}"
#   Restart=on-failure
#
#   [Install]
#   WantedBy=default.target
'''
        with open(p["script"], "w") as f:
            f.write(content)
        os.chmod(p["script"], 0o755)
        return p

    def on_gen_startup(self):
        try:
            p = self._write_startup_script()
        except OSError as e:
            messagebox.showerror("Could not write script", str(e))
            return
        messagebox.showinfo(
            "Startup script generated",
            f"Wrote:\n{p['script']}\n\n"
            f"Open it — the header explains the one-time setup and three ways to run\n"
            f"it at login. Quickest: click 'Install run-at-login', or add this in\n"
            f"Startup Applications as a custom command:\n\n    bash \"{p['script']}\"")
        self.set_status(f"generated {os.path.basename(p['script'])}")

    def on_install_autostart(self):
        try:
            p = self._write_startup_script()
            desktop = (
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=Apex M500 Backlight\n"
                "Comment=SteelSeries Apex M500 backlight controller\n"
                f"Exec=bash \"{p['script']}\"\n"
                "Icon=input-keyboard\n"
                "Terminal=false\n"
                "X-GNOME-Autostart-enabled=true\n"
                "Categories=Utility;\n"
            )
            with open(p["desktop"], "w") as f:
                f.write(desktop)
            autostart_dir = os.path.join(os.path.expanduser("~"), ".config", "autostart")
            os.makedirs(autostart_dir, exist_ok=True)
            dst = os.path.join(autostart_dir, "m500-backlight.desktop")
            with open(dst, "w") as f:
                f.write(desktop)
        except OSError as e:
            messagebox.showerror("Could not install autostart", str(e))
            return
        messagebox.showinfo(
            "Run-at-login installed",
            f"Installed autostart entry:\n{dst}\n\n"
            f"It will launch this controller when you log in.\n"
            f"To disable: delete that file, or untick it in Startup Applications.\n\n"
            f"(Finish the one-time udev + input-group setup first — see the header of\n"
            f"{p['script']} — or it won't have device/keyboard access at boot.)")
        self.set_status(f"installed autostart -> {dst}")

    # -- persistence --
    def save_settings(self):
        s = {
            "effect": self.effect_var.get(),
            "level": int(self.bright.get()),
            "floor": int(self.floor.get()),
            "react_max": int(self.react_max.get()),
            "react_fade": int(self.react_fade.get()),
            "speed": int(self.speed.get()),
            "combine": {e: bool(v.get()) for e, v in self.combine_vars.items()},
            "bindings": {a: [int(x) for x in c] for a, c in self.bindings.items()},
            "kb_enabled": bool(self.kb_enabled.get()),
            "tray": bool(self.tray_var.get()),
            "morse": self.morse_entry.get(),
            "effects_collapsed": bool(self.effects_collapsed),
        }
        try:
            os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
            with open(CONFIG_FILE, "w") as f:
                json.dump(s, f, indent=2)
        except OSError as e:
            print("settings save error:", e, file=sys.stderr)

    def apply_settings(self, s):
        if not s:
            return
        try:
            if "level" in s:
                self.bright.set(int(s["level"]))
            if "floor" in s:
                self.floor.set(int(s["floor"]))
            if "react_max" in s:
                self.react_max.set(int(s["react_max"]))
            if "react_fade" in s:
                self.react_fade.set(int(s["react_fade"]))
            if "speed" in s:
                self.speed.set(int(s["speed"]))
            if "morse" in s:
                self.morse_entry.delete(0, "end"); self.morse_entry.insert(0, s["morse"])
            for eff, val in (s.get("combine") or {}).items():
                if eff in self.combine_vars:
                    self.combine_vars[eff].set(bool(val))
            if s.get("effect") in (CYCLE + ["morse"]):
                self.effect_var.set(s["effect"])
            # bindings: new format is a chord (list of codes); tolerate the old
            # single-int format from earlier versions.
            self.bindings = {}
            for a, c in (s.get("bindings") or {}).items():
                chord = [int(x) for x in c] if isinstance(c, (list, tuple)) else [int(c)]
                self.bindings[a] = sorted(chord)
            for a, c in self.bindings.items():
                if a in self.learn_labels:
                    self.learn_labels[a].config(text=self._chord_label(c))
            if "kb_enabled" in s:
                self.kb_enabled.set(bool(s["kb_enabled"]))
            if s.get("tray") and TRAY_OK:
                self.tray_var.set(True)
                self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
            if s.get("effects_collapsed"):
                self.toggle_effects()             # start collapsed
        except Exception as e:
            print("settings load error:", e, file=sys.stderr)
        # push restored values into the engine
        with self.state.lock:
            self.state.effect = self.effect_var.get()
            self.state.level = int(self.bright.get())
            self.state.floor = int(self.floor.get())
            self.state.react_max = int(self.react_max.get())
            self.state.react_fade = int(self.react_fade.get())
            self.state.speed = int(self.speed.get())
            self.state.morse_text = self.morse_entry.get()
            self.state.overlay = self.combine_vars[self.state.effect].get()
            self.state.bump()
        self._update_effects_toggle()
        self.refresh_status()

    def on_quit(self):
        self.save_settings()
        self.state.stop = True
        self.kb_stop.set()
        self._stop_tray()
        try:
            self.anim.join(timeout=1.0)
            self.dev.frame(BRIGHT_MAX, seven=1)   # leave it on a sane default
        finally:
            self.dev.close()
        self.root.destroy()

    # -- system tray --
    def on_tray_toggle(self):
        if self.tray_var.get():
            if not TRAY_OK:
                messagebox.showinfo(
                    "Tray needs a package",
                    "System-tray support needs pystray + pillow.\nInstall into the venv:\n\n"
                    "    ~/m500venv/bin/pip install pystray pillow\n\nthen restart the app.")
                self.tray_var.set(False)
                return
            self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
            self.set_status("minimize-to-tray ON: closing the window hides it to the tray")
        else:
            self.root.protocol("WM_DELETE_WINDOW", self.on_quit)
            self._stop_tray()
            self.set_status("minimize-to-tray OFF")

    def hide_to_tray(self):
        self.root.withdraw()
        self._start_tray()

    def _start_tray(self):
        if self.tray is not None:
            return
        menu = pystray.Menu(
            pystray.MenuItem("Show", lambda *_: self.root.after(0, self._show_from_tray),
                             default=True),
            pystray.MenuItem("Quit", lambda *_: self.root.after(0, self.on_quit)),
        )
        self.tray = pystray.Icon("m500", _tray_image(), "Apex M500 backlight", menu)
        threading.Thread(target=self.tray.run, daemon=True).start()

    def _show_from_tray(self):
        self._stop_tray()
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _stop_tray(self):
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                pass
            self.tray = None

    # -- keyboard learn / control --
    def start_learn(self, action):
        if not self.kb_ok:
            messagebox.showwarning("No keyboard access",
                                   "Can't read /dev/input.\nAdd yourself to the 'input' "
                                   "group (sudo usermod -aG input $USER) and re-login.")
            return
        if self.learn_action is not None:
            return                          # already learning
        self.learn_action = action
        self.learn_chord = set()
        self.learn_btns[action].config(text="push & hold 1.5s…")
        self.set_status(f"LEARNING '{action}': push & HOLD the whole combo (e.g. Ctrl+Up) "
                        f"for 1.5 seconds…")
        self.root.after(1500, self.finish_learn)

    def _chord_label(self, codes):
        return " + ".join(KEY_NAMES.get(c, f"code {c}") for c in codes) or "(unbound)"

    def finish_learn(self):
        act = self.learn_action
        if act is None:
            return
        self.learn_action = None
        self.learn_btns[act].config(text=self.learn_text[act])
        chord = sorted(self.learn_chord)
        if not chord:
            self.set_status(f"'{act}': no keys detected — hold the combo during the window, "
                            f"or check keyboard permissions.")
            return
        for a, c in list(self.bindings.items()):    # keep each chord mapped to one action
            if set(c) == set(chord) and a != act:
                del self.bindings[a]
                self.learn_labels[a].config(text="(unbound)")
        self.bindings[act] = chord
        self.learn_labels[act].config(text=self._chord_label(chord))
        self.set_status(f"bound '{act}' -> {self._chord_label(chord)}")

    def do_action(self, action):
        with self.state.lock:
            if action in ("prev", "next"):
                i = CYCLE.index(self.state.effect) if self.state.effect in CYCLE else 0
                i = (i + (1 if action == "next" else -1)) % len(CYCLE)
                self.state.effect = CYCLE[i]
            elif action == "faster":
                self.state.speed = min(SPEED_MAX, self.state.speed + SPEED_STEP)
            elif action == "slower":
                self.state.speed = max(SPEED_MIN, self.state.speed - SPEED_STEP)
            elif action == "bright_up":
                self.state.level = min(BRIGHT_MAX, self.state.level + BRIGHT_STEP)
            elif action == "bright_down":
                self.state.level = max(0, self.state.level - BRIGHT_STEP)
            self.state.overlay = self.combine_vars[self.state.effect].get()
            self.state.bump()
        # reflect in widgets
        self.effect_var.set(self.state.effect)
        self.speed.set(self.state.speed)
        self.bright.set(self.state.level)
        self.refresh_status()

    def poll_keys(self):
        try:
            while True:
                item = self.kb_queue.get_nowait()
                code, value = item[0], item[1]
                src = item[2] if len(item) > 2 else ""
                if code == "__error__":
                    self.kb_ok = False
                    self.set_status(f"keyboard read error: {value}")
                    continue
                # Track which keys are physically held, so we can match chords
                # (e.g. Ctrl+Up = two codes down at once). Modifiers don't autorepeat,
                # so a held set is the reliable way to see the whole combo.
                if value == 1:
                    self.held.add(code)
                elif value == 0:
                    self.held.discard(code)
                # Keystroke monitor: show press/release (skip autorepeat noise).
                if self.monitor_var.get() and value in (0, 1):
                    self.log_key(code, value, src)
                # While learning: remember the largest simultaneously-held set; don't act.
                if self.learn_action is not None:
                    if value in (1, 2) and len(self.held) > len(self.learn_chord):
                        self.learn_chord = set(self.held)
                    continue
                # reactive mode OR overlay: any key press pumps the light to MAX (100)
                if value == 1 and (self.state.effect == "reactive" or self.state.overlay):
                    with self.state.lock:
                        self.state.energy = float(self.state.react_max)
                # live control: fire a binding when its full chord is held. On ties,
                # the most specific (largest) chord wins so Ctrl+Up beats a bare Up.
                if self.kb_enabled.get() and value in (1, 2):
                    best = None
                    for act, chord in self.bindings.items():
                        cs = set(chord)
                        if code in cs and cs <= self.held:
                            if best is None or len(chord) > len(self.bindings[best]):
                                best = act
                    if best is not None:
                        self.do_action(best)
        except queue.Empty:
            pass
        self.root.after(30, self.poll_keys)

    # -- status --
    def refresh_status(self):
        with self.state.lock:
            e, s, lv, ov = self.state.effect, self.state.speed, self.state.level, self.state.overlay
            fl = self.state.floor
        combo = "  +keystroke→max" if ov else ""
        self.set_status(f"effect={e} ({effect_kind(e)})  brightness={lv}  min={fl}  "
                        f"speed={s}{combo}  [{self.dev.path}]")

    def set_status(self, msg):
        self.status.config(text=msg)

    # -- keystroke monitor --
    def on_monitor_toggle(self):
        if self.monitor_var.get():
            if not self.kb_ok:
                self.monitor_var.set(False)
                messagebox.showwarning("No keyboard access",
                                       "Can't read /dev/input.\nAdd yourself to the 'input' "
                                       "group (sudo usermod -aG input $USER) and re-login.")
                return
            self._monitor_write("--- monitor on ---\n")
        else:
            self._monitor_write("--- monitor off ---\n")

    def clear_monitor(self):
        self.monitor_log.config(state="normal")
        self.monitor_log.delete("1.0", "end")
        self.monitor_log.config(state="disabled")

    def log_key(self, code, value, src=""):
        name = KEY_NAMES.get(code, f"code {code}")
        action = _EV_VALUE_NAMES.get(value, str(value))
        node = f"  [{src}]" if src else ""
        self._monitor_write(f"{name:<12} {action:<7} (code {code}){node}\n")

    def _monitor_write(self, line):
        self.monitor_log.config(state="normal")
        self.monitor_log.insert("end", line)
        # keep the log bounded so it can't grow without limit
        if int(self.monitor_log.index("end-1c").split(".")[0]) > 500:
            self.monitor_log.delete("1.0", "100.0")
        self.monitor_log.see("end")
        self.monitor_log.config(state="disabled")


def main():
    try:
        dev = Device()
    except Exception as e:
        r = tk.Tk(); r.withdraw()
        messagebox.showerror("Device error",
                             f"Could not open the keyboard:\n{e}\n\n"
                             f"If this is 'Permission denied' on /dev/hidraw4, fix the "
                             f"hidraw udev rule + replug the keyboard (see terminal).")
        return
    root = tk.Tk()
    App(root, dev)
    root.mainloop()


if __name__ == "__main__":
    main()
