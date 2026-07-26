#!/usr/bin/env python3
"""
m500platform.py — everything that differs between Linux and Windows.

The rest of the project is portable: the HID protocol (hidapi works on both),
the effect waveforms, the animation loop, the previews, the Tk window and the
tray. Exactly four things are OS-specific, and they all live here:

    settings location   ~/.config/…            vs  %APPDATA%\\…
    keyboard events     /dev/input (evdev)     vs  a WH_KEYBOARD_LL hook
    audio capture       parec on the monitor   vs  WASAPI loopback
    media keys          pactl / playerctl      vs  synthesised VK_MEDIA_* keys
    run at login        XDG autostart entry    vs  the HKCU Run registry key

`current` is the implementation for the machine you're on; m500core exposes
thin wrappers over it, so nothing else in the codebase says "linux" or "win32".

STATUS: the Linux side is what the project has always shipped and is covered by
the test-suite. The Windows side is written but has NOT yet been run against a
real M500 on Windows — see WINDOWS.md.
"""

import os
import subprocess
import sys
import threading
import time

IS_WINDOWS = sys.platform.startswith("win")
IS_LINUX   = sys.platform.startswith("linux")

AUDIO_RATE = 22050            # mono capture rate both backends deliver


def _run(cmd, timeout=3):
    """Run a helper program, returning (ok, output)."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode == 0, (r.stdout or r.stderr).strip()
    except FileNotFoundError:
        return False, f"{cmd[0]} not found"
    except Exception as e:
        return False, str(e)


class KeySource:
    """A running keyboard reader. `ok` says whether we got one; `error` explains
    why not. Events are pushed onto the queue as (code, value, source-label)
    with value 1=press, 0=release, 2=autorepeat — the same shape on both OSes."""

    def __init__(self, ok, error=""):
        self.ok, self.error = ok, error

    def close(self):
        pass


class AudioReader:
    """Blocking reader of little-endian s16 mono PCM at AUDIO_RATE.
    `error` is a user-facing string when capture couldn't start."""

    def __init__(self, error=""):
        self.error = error

    def read(self, nbytes):
        return b""

    def close(self):
        pass


# ============================================================== Linux
class LinuxPlatform:
    name = "linux"
    audio_help = ("Capture uses 'parec' on the default sink's monitor "
                  "(install pulseaudio-utils if it's missing).")
    input_help = ("Reading keys needs /dev/input access: "
                  "sudo usermod -aG input \"$USER\", then log out and back in.")

    # -- where settings live --
    def config_path(self):
        return os.path.join(os.path.expanduser("~"), ".config", "m500-backlight",
                            "settings.json")

    # -- key names (Linux input-event codes) --
    def key_names(self):
        return _EVDEV_KEY_NAMES

    # -- keyboard --
    def open_keys(self, q, stop_event):
        """Open every keyboard node (the M500 exposes two) and stream events."""
        import glob
        paths = []
        for p in glob.glob("/dev/input/by-id/*-event-kbd"):
            if any(k in p.lower() for k in ("steelseries", "apex", "m500")):
                paths.append(os.path.realpath(p))
        if not paths:                       # fall back to every keyboard node
            paths = [os.path.realpath(p)
                     for p in glob.glob("/dev/input/by-id/*-event-kbd")]
        paths = sorted(set(paths))

        files, names, errs = [], {}, []
        for path in paths:
            try:
                f = open(path, "rb", buffering=0)
                files.append(f)
                names[f] = os.path.basename(path)
            except OSError as e:
                errs.append(f"{os.path.basename(path)}: {e}")
        if not files:
            return KeySource(False, "; ".join(errs) or "no keyboard node found")

        src = KeySource(True)
        src.files = files
        threading.Thread(target=self._read_loop, args=(files, names, q, stop_event),
                         daemon=True).start()
        src.close = lambda: stop_event.set()
        return src

    @staticmethod
    def _read_loop(files, names, q, stop_event):
        import select
        import struct
        fmt, ev_key = "llHHi", 0x01
        size = struct.calcsize(fmt)
        try:
            while not stop_event.is_set():
                r, _, _ = select.select(files, [], [], 0.2)
                for f in r:
                    data = f.read(size)
                    if not data or len(data) < size:
                        continue
                    _s, _us, etype, code, value = struct.unpack(fmt, data)
                    if etype == ev_key:
                        q.put((code, value, names.get(f, "?")))
        finally:
            for f in files:
                try:
                    f.close()
                except Exception:
                    pass

    # -- audio --
    def open_audio(self, rate=AUDIO_RATE):
        return _ParecReader(rate)

    # -- media keys --
    def media(self, action):
        """Volume through pactl; transport through playerctl, else MPRIS/gdbus."""
        vol = {"media:mute": ("set-sink-mute", "toggle"),
               "media:volup": ("set-sink-volume", "+5%"),
               "media:voldown": ("set-sink-volume", "-5%")}
        mpris = {"media:playpause": "PlayPause", "media:next": "Next",
                 "media:prev": "Previous"}
        if action in vol:
            sub, arg = vol[action]
            ok, msg = _run(["pactl", sub, "@DEFAULT_SINK@", arg])
            return ok, ("" if ok else f"volume failed: {msg}")
        if action in mpris:
            if _run(["playerctl", "--version"])[0]:
                verb = {"media:playpause": "play-pause", "media:next": "next",
                        "media:prev": "previous"}[action]
                ok, _msg = _run(["playerctl", verb])
                if ok:
                    return True, ""
            players = self._mpris_players()
            if not players:
                return False, "no media player is running (or install playerctl)"
            ok, msg = _run(["gdbus", "call", "--session", "--dest", players[0],
                            "--object-path", "/org/mpris/MediaPlayer2",
                            "--method",
                            "org.mpris.MediaPlayer2.Player." + mpris[action]])
            return ok, ("→ " + players[0].rsplit(".", 1)[-1] if ok
                        else f"media failed: {msg}")
        return False, f"unknown media action: {action}"

    @staticmethod
    def _mpris_players():
        ok, out = _run(["gdbus", "call", "--session", "--dest", "org.freedesktop.DBus",
                        "--object-path", "/org/freedesktop/DBus",
                        "--method", "org.freedesktop.DBus.ListNames"])
        if not ok:
            return []
        return sorted({n.strip().strip("'\",[]() ")
                       for n in out.replace("(", "").replace(")", "").split(",")
                       if "org.mpris.MediaPlayer2." in n})

    # -- run at login --
    def install_autostart(self, launcher, tray=False):
        """Drop an XDG autostart entry. Returns (path, human description)."""
        arg = " --tray" if tray else ""
        entry = ("[Desktop Entry]\n"
                 "Type=Application\n"
                 "Name=Apex M500 Backlight\n"
                 "Comment=SteelSeries Apex M500 backlight controller\n"
                 f"Exec=bash \"{launcher}\"{arg}\n"
                 "Icon=input-keyboard\n"
                 "Terminal=false\n"
                 "X-GNOME-Autostart-enabled=true\n"
                 "Categories=Utility;\n")
        d = os.path.join(os.path.expanduser("~"), ".config", "autostart")
        os.makedirs(d, exist_ok=True)
        dst = os.path.join(d, "m500-backlight.desktop")
        with open(dst, "w") as f:
            f.write(entry)
        return dst, ("Autostart entry installed. Remove that file, or untick it in "
                     "Startup Applications, to disable it.")


def default_monitor():
    """Linux: the default sink's .monitor source — what 'desktop audio' plays to.
    Module-level so tests can point capture at an isolated null sink."""
    try:
        sink = subprocess.run(["pactl", "get-default-sink"], capture_output=True,
                              text=True, timeout=2).stdout.strip()
        if sink:
            return sink + ".monitor"
    except Exception:
        pass
    return "@DEFAULT_MONITOR@"


class _ParecReader(AudioReader):
    """PulseAudio/PipeWire monitor capture via `parec`."""

    def __init__(self, rate):
        AudioReader.__init__(self)
        self.proc = None
        mon = default_monitor()
        cmd = ["parec", "--format=s16le", "--rate=%d" % rate, "--channels=1",
               "--latency-msec=30", "-d", mon]
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL)
        except FileNotFoundError:
            self.error = "parec not found — install pulseaudio-utils"
        except Exception as e:
            self.error = "audio start failed: %s" % e

    def read(self, nbytes):
        if self.proc is None:
            return b""
        return self.proc.stdout.read(nbytes)

    def close(self):
        if self.proc is not None:
            try:
                self.proc.terminate()
            except Exception:
                pass


# ============================================================== Windows
class WindowsPlatform:
    """Windows backend. Written against the same interface as the Linux one.

    NOT YET VERIFIED ON HARDWARE — no Windows machine with an M500 has run this.
    Each piece notes what it assumes so the first person to test it knows where
    to look."""

    name = "windows"
    audio_help = ("Capture uses WASAPI loopback on the default output device. "
                  "Install the backend with:  pip install PyAudioWPatch")
    input_help = ("Reading keys uses a low-level keyboard hook — no special "
                  "permissions needed, but some antivirus flags global hooks.")

    def config_path(self):
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "m500-backlight", "settings.json")

    def key_names(self):
        return _VK_KEY_NAMES

    # -- keyboard: a WH_KEYBOARD_LL hook on its own thread --
    def open_keys(self, q, stop_event):
        try:
            return self._open_keys(q, stop_event)
        except Exception as e:
            # Covers running this backend anywhere that isn't Windows, as well as
            # a genuine hook failure — either way the app must degrade, not crash.
            return KeySource(False, f"no Windows keyboard hook available: {e}")

    def _open_keys(self, q, stop_event):
        import ctypes
        from ctypes import wintypes

        WH_KEYBOARD_LL = 13
        WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
        WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0104, 0x0105
        LLKHF_INJECTED = 0x10

        class KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                        ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                        ("dwExtraInfo", ctypes.POINTER(wintypes.ULONG))]

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        CMPFUNC = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, wintypes.WPARAM,
                                   ctypes.LPARAM)
        src = KeySource(True)
        held = set()

        def callback(nCode, wParam, lParam):
            if nCode >= 0:
                kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                # Ignore keys WE synthesised for media actions, or a bound media
                # key would trigger itself in a loop.
                if not (kb.flags & LLKHF_INJECTED):
                    vk = int(kb.vkCode)
                    if wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                        value = 2 if vk in held else 1   # already down = autorepeat
                        held.add(vk)
                    elif wParam in (WM_KEYUP, WM_SYSKEYUP):
                        value = 0
                        held.discard(vk)
                    else:
                        value = None
                    if value is not None:
                        q.put((vk, value, "hook"))
            return user32.CallNextHookEx(None, nCode, wParam, lParam)

        pointer = CMPFUNC(callback)

        def pump():
            handle = user32.SetWindowsHookExW(WH_KEYBOARD_LL, pointer,
                                              kernel32.GetModuleHandleW(None), 0)
            if not handle:
                src.ok = False
                src.error = f"SetWindowsHookEx failed ({ctypes.get_last_error()})"
                return
            msg = wintypes.MSG()
            # PeekMessage rather than GetMessage so stop_event is honoured
            # without needing anything to post to this thread.
            while not stop_event.is_set():
                if user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
                else:
                    time.sleep(0.005)
            user32.UnhookWindowsHookEx(handle)

        src._pointer = pointer                # keep the callback alive
        threading.Thread(target=pump, daemon=True).start()
        time.sleep(0.05)                      # let the hook install (or fail)
        src.close = lambda: stop_event.set()
        return src

    def open_audio(self, rate=AUDIO_RATE):
        return _WasapiReader(rate)

    # -- media keys: synthesise the standard media VKs --
    def media(self, action):
        vk = {"media:playpause": 0xB3, "media:next": 0xB0, "media:prev": 0xB1,
              "media:mute": 0xAD, "media:voldown": 0xAE, "media:volup": 0xAF}
        if action not in vk:
            return False, f"unknown media action: {action}"
        try:
            import ctypes
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            KEYEVENTF_KEYUP = 0x0002
            user32.keybd_event(vk[action], 0, 0, 0)
            user32.keybd_event(vk[action], 0, KEYEVENTF_KEYUP, 0)
            return True, ""
        except Exception as e:
            return False, f"media failed: {e}"

    # -- run at login: HKCU Run key --
    def install_autostart(self, launcher, tray=False):
        import winreg
        cmd = f'"{sys.executable}" "{launcher}"' + (" --tray" if tray else "")
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Run", 0,
                             winreg.KEY_SET_VALUE)
        with key:
            winreg.SetValueEx(key, "M500Backlight", 0, winreg.REG_SZ, cmd)
        return (r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run\M500Backlight",
                "Registry run-key installed. Delete that value (or use Task Manager "
                "→ Startup) to disable it.")


class _WasapiReader(AudioReader):
    """WASAPI loopback capture.

    Prefers PyAudioWPatch (a PyAudio fork with loopback support). The device
    decides the rate and channel count, so whatever it gives us is downmixed to
    mono and decimated to `rate` here — good enough for a loudness envelope,
    which is all the effect needs."""

    def __init__(self, rate):
        AudioReader.__init__(self)
        self.want_rate = rate
        self.stream = self.pa = None
        self.src_rate, self.channels = rate, 1
        self._buf = b""
        try:
            import pyaudiowpatch as pyaudio
        except ImportError:
            self.error = ("WASAPI capture needs PyAudioWPatch — install it with: "
                          "pip install PyAudioWPatch")
            return
        try:
            self.pa = pyaudio.PyAudio()
            wasapi = self.pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            out = self.pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
            loop = out
            if not out.get("isLoopbackDevice"):
                for cand in self.pa.get_loopback_device_info_generator():
                    if out["name"] in cand["name"]:
                        loop = cand
                        break
            self.src_rate = int(loop["defaultSampleRate"])
            self.channels = int(loop["maxInputChannels"]) or 2
            self.stream = self.pa.open(format=pyaudio.paInt16,
                                       channels=self.channels,
                                       rate=self.src_rate,
                                       input=True,
                                       frames_per_buffer=1024,
                                       input_device_index=loop["index"])
        except Exception as e:
            self.error = f"WASAPI loopback failed: {e}"

    def read(self, nbytes):
        """Return ~nbytes of s16 mono at the requested rate."""
        if self.stream is None:
            return b""
        import array
        want_frames = max(1, nbytes // 2)
        step = max(1, int(round(self.src_rate / float(self.want_rate))))
        try:
            raw = self.stream.read(want_frames * step, exception_on_overflow=False)
        except Exception as e:
            self.error = f"WASAPI read failed: {e}"
            return b""
        a = array.array("h")
        a.frombytes(raw[:len(raw) // 2 * 2])
        ch = self.channels
        out = array.array("h")
        # downmix to mono, then take every `step`-th frame (crude but cheap, and
        # loudness doesn't care about the aliasing this introduces)
        for i in range(0, max(0, len(a) - ch + 1), ch * step):
            out.append(sum(a[i:i + ch]) // ch)
        return out.tobytes()

    def close(self):
        try:
            if self.stream is not None:
                self.stream.stop_stream(); self.stream.close()
            if self.pa is not None:
                self.pa.terminate()
        except Exception:
            pass


# ============================================================== key-name tables
# Linux input-event codes -> friendly names (common subset, for the monitor).
_EVDEV_KEY_NAMES = {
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

# Windows virtual-key codes -> the same friendly names, so learned bindings read
# the same in the UI whichever OS captured them.
_VK_KEY_NAMES = {
    0x08: "Backspace", 0x09: "Tab", 0x0D: "Enter", 0x13: "Pause",
    0x14: "CapsLock", 0x1B: "Esc", 0x20: "Space", 0x21: "PageUp",
    0x22: "PageDown", 0x23: "End", 0x24: "Home", 0x25: "Left", 0x26: "Up",
    0x27: "Right", 0x28: "Down", 0x2D: "Insert", 0x2E: "Delete",
    0x5B: "L-Meta", 0x5C: "R-Meta", 0x5D: "Menu",
    0x90: "NumLock", 0x91: "ScrollLock",
    0xA0: "L-Shift", 0xA1: "R-Shift", 0xA2: "L-Ctrl", 0xA3: "R-Ctrl",
    0xA4: "L-Alt", 0xA5: "R-Alt",
    0xAD: "Mute", 0xAE: "Vol-Down", 0xAF: "Vol-Up",
    0xB0: "NextTrack", 0xB1: "PrevTrack", 0xB2: "Stop", 0xB3: "Play/Pause",
    0xBA: ";", 0xBB: "=", 0xBC: ",", 0xBD: "-", 0xBE: ".", 0xBF: "/",
    0xC0: "`", 0xDB: "[", 0xDC: "\\", 0xDD: "]", 0xDE: "'",
}
_VK_KEY_NAMES.update({0x30 + i: str(i) for i in range(10)})          # 0-9
_VK_KEY_NAMES.update({0x41 + i: chr(ord("A") + i) for i in range(26)})  # A-Z
_VK_KEY_NAMES.update({0x60 + i: f"KP-{i}" for i in range(10)})       # numpad
_VK_KEY_NAMES.update({0x70 + i: f"F{i + 1}" for i in range(12)})     # F1-F12


def _pick():
    if IS_WINDOWS:
        return WindowsPlatform()
    return LinuxPlatform()


current = _pick()
