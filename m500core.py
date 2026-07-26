#!/usr/bin/env python3
"""
m500core.py — shared engine for the SteelSeries Apex M500 backlight tools.

Everything that isn't a user interface lives here, so the GUI (m500gui.py) and
the CLI (m500ctl.py) drive the keyboard through exactly the same code: the HID
protocol, the effect waveforms, the animation loop, the evdev key reader and the
desktop-audio capture.

Deps: hidapi (pip `hid`). Everything else is stdlib; `parec` (pulseaudio-utils)
is only needed for the audio modes.
"""

import array
import glob
import json
import math
import os
import random
import select
import struct
import subprocess
import sys
import threading
import time

# ---------------------------------------------------------------- HID protocol
VID, PID          = 0x1038, 0x1607
USAGE_PAGE, IFACE = 0xFFC0, 1
PACKET            = 33
CMD_SPEED, CMD_BRIGHT, CMD_SAVE = 0x07, 0x05, 0x09
BRIGHT_MAX        = 100

CYCLE  = ["solid", "breathe", "pulse", "throb", "heartbeat", "blink", "flicker",
          "twinkle", "candle", "strobe", "alarm", "sawtooth", "ramp", "reactive",
          "audio"]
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

# ---------------------------------------------------------------- presets
# A preset is a named snapshot of the look. These are the fields it captures —
# everything that changes how the light behaves, and nothing about the window,
# the key bindings or the tray.
PRESET_FIELDS = ("effect", "level", "floor", "speed", "react_max", "react_fade",
                 "audio_gain", "audio_smooth", "audio_hp", "audio_lp",
                 "overlay", "morse_text")


def preset_from_state(state, name):
    """Snapshot the live look as a named preset dict."""
    with state.lock:
        p = {"name": name}
        for f in PRESET_FIELDS:
            p[f] = getattr(state, f)
    return p


def apply_preset_to_state(state, preset):
    """Push a preset's fields onto a State (ignores anything unknown/missing)."""
    with state.lock:
        for f in PRESET_FIELDS:
            if f in preset:
                setattr(state, f, preset[f])
        state.bump()


def find_preset(presets, name):
    for p in presets or []:
        if p.get("name") == name:
            return p
    return None


# ---------------------------------------------------------------- media keys
# Actions the special-key layer can fire. Volume goes through pactl (always
# present with PipeWire/PulseAudio); transport goes through playerctl if it's
# installed, otherwise straight to the first MPRIS player on the session bus via
# gdbus — so play/pause works with no extra packages on a normal desktop.
MEDIA_ACTIONS = {
    "media:playpause": "Media: play / pause",
    "media:next":      "Media: next track",
    "media:prev":      "Media: previous track",
    "media:mute":      "Media: mute (toggle)",
    "media:volup":     "Media: volume up",
    "media:voldown":   "Media: volume down",
}
_MPRIS_METHOD = {"media:playpause": "PlayPause", "media:next": "Next",
                 "media:prev": "Previous"}
_VOLUME_ARG = {"media:mute": ("set-sink-mute", "toggle"),
               "media:volup": ("set-sink-volume", "+5%"),
               "media:voldown": ("set-sink-volume", "-5%")}


def _run(cmd, timeout=3):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode == 0, (r.stdout or r.stderr).strip()
    except FileNotFoundError:
        return False, f"{cmd[0]} not found"
    except Exception as e:
        return False, str(e)


def mpris_players():
    """Bus names of MPRIS-capable players currently running."""
    ok, out = _run(["gdbus", "call", "--session", "--dest", "org.freedesktop.DBus",
                    "--object-path", "/org/freedesktop/DBus",
                    "--method", "org.freedesktop.DBus.ListNames"])
    if not ok:
        return []
    return sorted({n.strip().strip("'\",[]() ")
                   for n in out.replace("(", "").replace(")", "").split(",")
                   if "org.mpris.MediaPlayer2." in n})


def media_action(action):
    """Run a media action. Returns (ok, message-for-the-status-bar)."""
    if action in _VOLUME_ARG:
        sub, arg = _VOLUME_ARG[action]
        ok, msg = _run(["pactl", sub, "@DEFAULT_SINK@", arg])
        return ok, (MEDIA_ACTIONS[action] if ok else f"volume failed: {msg}")
    if action in _MPRIS_METHOD:
        if _run(["playerctl", "--version"])[0]:
            verb = {"media:playpause": "play-pause", "media:next": "next",
                    "media:prev": "previous"}[action]
            ok, msg = _run(["playerctl", verb])
            if ok:
                return True, MEDIA_ACTIONS[action]
        players = mpris_players()
        if not players:
            return False, "no media player is running (or install playerctl)"
        ok, msg = _run(["gdbus", "call", "--session", "--dest", players[0],
                        "--object-path", "/org/mpris/MediaPlayer2",
                        "--method", "org.mpris.MediaPlayer2.Player." + _MPRIS_METHOD[action]])
        short = players[0].rsplit(".", 1)[-1]
        return ok, (f"{MEDIA_ACTIONS[action]} → {short}" if ok else f"media failed: {msg}")
    return False, f"unknown media action: {action}"

# ---------------------------------------------------------------- about / files
APP_NAME    = "Apex M500 Backlight Controller"
APP_VERSION = "2.3"
ABOUT_BLURB = (
    "Drives the blue backlight of a SteelSeries Apex M500 over raw HID: effects "
    "rendered in software frame-by-frame with live waveform previews, a brightness "
    "floor, keyboard-reactive modes, a desktop-audio mode that follows what you're "
    "listening to, an auto music mode that switches to it by itself, learnable key "
    "chords, and a system-tray mode.\n"
    "Needs: python 'hid' + Tk; 'pystray'+'pillow' for the tray; 'parec' "
    "(pulseaudio-utils) for the audio modes."
)

# One line per file, shown in Help/About and mirrored in help.html § Files.
# Keep this list in step with the folder — it IS the folder's documentation.
FILE_MEMO = [
    ("m500core.py",
     "THE ENGINE, shared by both programs: HID protocol, the effect waveforms, the "
     "animation loop, the evdev key reader, desktop-audio capture and the preview "
     "sampler. No user interface, so it can be tested headlessly."),
    ("m500gui.py",
     "THE APP — the window only: tabs, sliders, effect list with previews, learn "
     "panel, tray and Help/About. Drives the keyboard through m500core. Launch it "
     "with run-gui.sh."),
    ("m500ctl.py",
     "The same engine without a window: set an effect, brightness, floor or speed "
     "from a terminal or a script, run audio/reactive modes headlessly, or use "
     "--watch for live control. m500ctl.py --list explains the flags."),
    ("run-gui.sh",
     "Launcher. Picks the ~/m500venv python and re-runs under the 'input' group so "
     "/dev/input is readable (Learn + reactive). Pass --tray to start hidden."),
    ("help.html",
     "The full manual — every control, effect, permission fix and troubleshooting "
     "step. Opened by the 'Open full manual' button in Help/About."),
    ("README.md",
     "Repository front page: what the tool is, how to install and run it."),
    ("CHANGELOG.md",
     "What changed in each version, newest first, with the reasoning behind the "
     "bigger changes."),
    ("tests/test_effects.py",
     "Headless checks of the effect waveform generator (shape, timing, bounds). "
     "No keyboard or sound needed."),
    ("tests/test_audio.py",
     "Plays a tone, captures it back through an isolated null sink and asserts the "
     "DSP + engine + animator drive the light correctly, via a fake HID device."),
    ("tests/test_app_audio.py",
     "The same, end-to-end through the real GUI (needs a display). Uses a temp "
     "settings file so your config is never touched."),
    ("tests/test_auto_music.py",
     "Auto music mode (switch, hold, revert, manual override), the waveform "
     "previews and the tray options — logic plus a live-audio pass."),
    ("tests/test_presets.py",
     "Presets (save / apply / update / delete / persist) and the special-key layer: "
     "learning, dispatch to lighting, presets and media, and no autorepeat bursts."),
    ("tests/test_cli.py",
     "m500ctl.py: its flags, its parity with the engine, and that Ctrl-C restores "
     "the light. Runs against a fake device, so no keyboard needed."),
    ("m500-startup.sh  (generated, not in git)",
     "Written by 'Generate startup script': a login launcher whose header documents "
     "the one-time udev + input-group setup. Safe to regenerate any time."),
    ("m500-backlight.desktop  (generated, not in git)",
     "XDG autostart entry written by 'Install run-at-login'; a copy is placed in "
     "~/.config/autostart/ to start the controller when you log in."),
    ("~/.config/m500-backlight/settings.json",
     "Your saved settings (effect, sliders, key bindings, tray and auto-music "
     "options). Delete it to reset the app to defaults."),
]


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
    if effect == "breathe":                      # slow, asymmetric, with holds — calm
        up, dn = 40, 56
        up_fr, dn_fr = 1800 * m / up, 2500 * m / dn
        while True:
            for i in range(up):                  # ease 0 -> level (inhale)
                yield int(level * (0.5 - 0.5 * math.cos(math.pi * i / (up - 1)))), up_fr
            yield level, 380 * m                 # hold at the top
            for i in range(dn):                  # ease level -> 0 (slower exhale)
                yield int(level * (0.5 + 0.5 * math.cos(math.pi * i / (dn - 1)))), dn_fr
            yield 0, 680 * m                     # rest in the dark
    elif effect == "pulse":                      # symmetric sine, fades fully off
        steps, period = 48, 2600 * m; fr = period / steps
        while True:
            for i in range(steps):
                yield int(level * (0.5 - 0.5 * math.cos(2 * math.pi * i / steps))), fr
    elif effect == "throb":                      # fast sine that never fully goes off
        floor = int(level * 0.25)
        steps, period = 40, 1300 * m; fr = period / steps
        while True:
            for i in range(steps):
                yield int(floor + (level - floor) * (0.5 - 0.5 * math.cos(2 * math.pi * i / steps))), fr
    elif effect == "heartbeat":
        while True:
            yield level, 95 * m; yield 0, 90 * m; yield level, 95 * m; yield 0, 520 * m
    elif effect == "blink":                      # slow hard on/off
        while True:
            yield level, 340 * m; yield 0, 340 * m
    elif effect == "flicker":                    # harsh, wide, fast — like a bad tube
        while True:
            yield random.randint(int(level * 0.10), level), random.randint(25, 90) * m
    elif effect == "twinkle":                    # gentle low-mid shimmer w/ soft sparkles
        while True:
            if random.random() < 0.15:
                yield random.randint(int(level * 0.75), level), random.randint(40, 90) * m
            else:
                yield random.randint(int(level * 0.30), int(level * 0.60)), random.randint(120, 240) * m
    elif effect == "candle":                     # warm, stays high, occasional gust dip
        while True:
            if random.random() < 0.12:
                yield random.randint(int(level * 0.40), int(level * 0.70)), random.randint(60, 140) * m
            else:
                yield random.randint(int(level * 0.72), level), random.randint(45, 110) * m
    elif effect == "strobe":
        while True:
            yield level, 45 * m; yield 0, 45 * m
    elif effect == "alarm":                      # 3 fast flashes, then a pause
        while True:
            for _ in range(3):
                yield level, 55 * m; yield 0, 55 * m
            yield 0, 450 * m
    elif effect == "sawtooth":                   # fade up, instant snap to dark
        steps, period = 28, 900 * m; fr = period / steps
        while True:
            for i in range(steps):
                yield int(level * i / (steps - 1)), fr
            yield 0, 40 * m
    elif effect == "ramp":                       # asymmetric linear: slow rise, quick fall
        up, dn = 34, 12
        up_fr, dn_fr = 1600 * m / up, 480 * m / dn
        while True:
            for i in range(up):
                yield int(level * i / (up - 1)), up_fr
            for i in range(dn):
                yield int(level * (1 - i / (dn - 1))), dn_fr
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
        self.audio_level = 0.0         # smoothed desktop-audio loudness, 0..1
        self.audio_gain  = 8           # multiplier applied to captured RMS
        self.audio_smooth = 60         # envelope decay: 1 snappy .. 100 smooth
        self.audio_hp    = 0           # high-pass cutoff Hz (0/<20 = off, cuts bass)
        self.audio_lp    = AUDIO_RATE // 2   # low-pass cutoff Hz (Nyquist = off, cuts treble)
        self.audio_err   = ""          # last audio-capture error (for the UI)
        self.audio_raw   = 0.0         # un-gained smoothed RMS 0..1 — drives auto-switch
        self.auto_music  = False       # auto-switch to 'audio' while sound is playing
        self.auto_thresh = 5           # trigger level, raw RMS x1000 (5 = 0.005)
        self.auto_quiet  = 10          # seconds of quiet before switching back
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

        # Desktop audio: brightness tracks the smoothed loudness between floor
        # and the Level slider (which acts as the peak). AudioEngine fills level.
        # If '+ keystroke → max' is ticked, a keypress also boosts on top (reactive).
        if effect == "audio":
            decay = BRIGHT_MAX / max(1.0, _fade(react_fade) * REACT_FPS)
            interval = 1.0 / REACT_FPS
            while not changed():
                with state.lock:
                    lvl = state.audio_level
                out = floor + lvl * max(0, level - floor)
                if overlay:
                    with state.lock:
                        e = state.energy
                        state.energy = max(0.0, state.energy - decay)
                    out = max(out, e)
                emit(int(round(out)), seven=1)
                time.sleep(interval)
            continue

        # Solid: firmware-held static level, zero-write idle (unless overlaying).
        if effect == "solid" and not overlay:
            emit(level, seven=1)
            while not changed():
                time.sleep(0.05)
            continue

        # Software rendering, optionally boosted by decaying keystroke energy.
        # Every animated effect (incl. breathe) has its own waveform in gen_frames,
        # so the minimum floor applies uniformly via emit().
        decay = BRIGHT_MAX / max(1.0, _fade(react_fade) * REACT_FPS)
        interval = 1.0 / REACT_FPS
        for b, ms in gen_frames(effect, speed, level, mtext):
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

# ---------------------------------------------------------------- desktop audio
AUDIO_RATE = 22050                        # mono capture rate (plenty for loudness)
AUTO_DETECT_SMOOTH = 70                   # envelope smoothing used for music detection


def default_monitor():
    """Name of the default sink's .monitor source (what 'desktop audio' plays to).
    Falls back to PulseAudio's @DEFAULT_MONITOR@ token if we can't resolve it."""
    try:
        sink = subprocess.run(["pactl", "get-default-sink"],
                              capture_output=True, text=True, timeout=2).stdout.strip()
        if sink:
            return sink + ".monitor"
    except Exception:
        pass
    return "@DEFAULT_MONITOR@"


def pcm_to_samples(pcm_bytes):
    """Little-endian s16 mono bytes -> array of ints (host order)."""
    n = len(pcm_bytes) // 2
    a = array.array("h")
    a.frombytes(pcm_bytes[:n * 2])
    if sys.byteorder == "big":
        a.byteswap()
    return a


def rms_seq(vals):
    """RMS (0.0..1.0) of a sequence of s16-scale numeric samples."""
    n = len(vals)
    if n == 0:
        return 0.0
    s = 0.0
    for v in vals:
        s += v * v
    return math.sqrt(s / n) / 32768.0


def rms_level(pcm_bytes):
    """RMS (0.0..1.0) of a little-endian s16 mono buffer. Stdlib only."""
    return rms_seq(pcm_to_samples(pcm_bytes))


# One-pole IIR filters. HP passes highs (cuts rumble/bass); LP passes lows (cuts
# treble). `st` is a mutable dict carrying filter memory across chunks so the
# response is continuous. HP off when hp_fc<20; LP off near/above Nyquist.
def one_pole(samples, hp_fc, lp_fc, rate, st):
    dt = 1.0 / rate
    out = list(samples)
    if hp_fc and hp_fc >= 20:
        rc = 1.0 / (2 * math.pi * hp_fc)
        a = rc / (rc + dt)
        px, py = st.get("hpx", 0.0), st.get("hpy", 0.0)
        for i, x in enumerate(out):
            y = a * (py + x - px)
            px = x; py = y; out[i] = y
        st["hpx"], st["hpy"] = px, py
    if lp_fc and lp_fc < rate / 2 - 100:
        rc = 1.0 / (2 * math.pi * lp_fc)
        a = dt / (rc + dt)
        py = st.get("lpy", 0.0)
        for i, x in enumerate(out):
            py = py + a * (x - py)
            out[i] = py
        st["lpy"] = py
    return out


def filters_active(hp_fc, lp_fc, rate=AUDIO_RATE):
    return (hp_fc and hp_fc >= 20) or (lp_fc and lp_fc < rate / 2 - 100)


def envelope_step(level, inst, smooth, attack=0.6):
    """One step of an attack/decay envelope follower.
    Fast attack when the signal rises; decay speed set by `smooth` (1 snappy .. 100 smooth)."""
    if inst > level:
        return level + (inst - level) * attack
    smooth = max(1, min(100, smooth))
    decay = 0.6 * (0.05 ** ((smooth - 1) / 99.0))     # snappy≈0.6 .. smooth≈0.03
    return level + (inst - level) * decay


class AudioEngine:
    """Captures desktop audio via `parec` and maintains a smoothed 0..1 loudness
    level on the shared State. Start/stop is idempotent; failures degrade to
    level 0 and an error string the UI can surface."""

    def __init__(self, state):
        self.state = state
        self.proc = None
        self.thread = None
        self.stop_flag = threading.Event()

    def start(self):
        # Already capturing healthily? Nothing to do.
        if self.thread is not None and self.thread.is_alive() and not self.stop_flag.is_set():
            return
        # A previous capture may still be shutting down (stop_flag set); let it
        # finish before starting a fresh one, so a quick stop→start can't strand us.
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=1.0)
        self.stop_flag.clear()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_flag.set()
        p = self.proc
        if p is not None:
            try:
                p.terminate()
            except Exception:
                pass
        with self.state.lock:
            self.state.audio_level = 0.0
            self.state.audio_raw = 0.0

    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def _run(self):
        mon = default_monitor()
        cmd = ["parec", "--format=s16le", "--rate=%d" % AUDIO_RATE,
               "--channels=1", "--latency-msec=30", "-d", mon]
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL)
        except FileNotFoundError:
            with self.state.lock:
                self.state.audio_err = "parec not found — install pulseaudio-utils"
            return
        except Exception as e:
            with self.state.lock:
                self.state.audio_err = "audio start failed: %s" % e
            return
        with self.state.lock:
            self.state.audio_err = ""
        chunk = max(2, (AUDIO_RATE // 100)) * 2    # ~10ms of s16 mono, in bytes
        level = 0.0
        raw = 0.0                                  # un-gained, un-filtered envelope
        fst = {}                                   # IIR filter memory across chunks
        try:
            while not self.stop_flag.is_set():
                data = self.proc.stdout.read(chunk)
                if not data or len(data) < 2:
                    break
                with self.state.lock:
                    gain, smooth = self.state.audio_gain, self.state.audio_smooth
                    hp, lp = self.state.audio_hp, self.state.audio_lp
                samples = pcm_to_samples(data)
                # Raw loudness (before gain/filters) is what the auto-switch watches,
                # so moving the Gain slider can't change when music is "detected".
                raw = envelope_step(raw, rms_seq(samples), AUTO_DETECT_SMOOTH)
                if filters_active(hp, lp):
                    samples = one_pole(samples, hp, lp, AUDIO_RATE, fst)
                inst = rms_seq(samples)
                level = envelope_step(level, min(1.0, inst * gain), smooth)
                with self.state.lock:
                    self.state.audio_level = level
                    self.state.audio_raw = raw
        finally:
            try:
                self.proc.terminate()
            except Exception:
                pass
            with self.state.lock:
                self.state.audio_level = 0.0
                self.state.audio_raw = 0.0

# ---------------------------------------------------------------- waveform preview
WAVE_W, WAVE_H = 132, 24     # pixel size of the per-effect preview strip
WAVE_SECS      = 2.0         # seconds of pattern shown across the strip
WAVE_BEAT_HZ   = 2.0         # beat rate of the illustrative 'audio' trace


WAVE_HIT_HZ    = 1.5         # simulated keystroke rate in the 'reactive' preview


def wave_samples(effect, speed, level, floor, react_fade=25, morse_text="",
                 react_max=None, n=WAVE_W, secs=WAVE_SECS):
    """Brightness (0..100) over `secs` seconds of the effect, as `n` samples.

    Walks the same gen_frames() the animator uses, so the strip is the real
    waveform rather than a drawing of it. 'reactive' shows one keystroke decaying
    at the current fade rate; 'audio' shows an illustrative WAVE_BEAT_HZ beat
    (there is no fixed waveform — it follows whatever is playing)."""
    step = secs / max(1, n)
    lo, hi = float(min(floor, level)), float(level)

    if effect == "reactive":
        # Simulated keystrokes at WAVE_HIT_HZ, each decaying at the Fade rate — so a
        # fast fade reads as spikes and a slow one as a sustained glow.
        peak = float(level if react_max is None else react_max)
        decay = BRIGHT_MAX / max(1.0, _fade(react_fade) * REACT_FPS)   # per 1/60 s
        per_sample = decay * REACT_FPS * step
        hit_every = max(1, int(round((1.0 / WAVE_HIT_HZ) / step)))
        out, e = [], peak
        for i in range(n):
            if i and i % hit_every == 0:
                e = peak
            out.append(max(lo, e))
            e = max(0.0, e - per_sample)
        return out

    if effect == "audio":
        out = []
        for i in range(n):
            phase = (i * step * WAVE_BEAT_HZ) % 1.0
            env = math.exp(-3.0 * phase) * (0.75 + 0.25 * math.sin(i * step * 11.0))
            out.append(lo + max(0.0, min(1.0, env)) * (hi - lo))
        return out

    out, t_next, elapsed = [], 0.0, 0.0
    gen = gen_frames(effect, speed, level, morse_text)
    guard = 0
    for b, ms in gen:
        guard += 1
        if guard > 20000:                       # never spin on a degenerate generator
            break
        elapsed += max(0.001, ms / 1000.0)
        while t_next < elapsed and len(out) < n:
            out.append(max(lo, float(b)))
            t_next += step
        if len(out) >= n:
            break
    while len(out) < n:                          # generator ran dry -> hold last value
        out.append(out[-1] if out else lo)
    return out

