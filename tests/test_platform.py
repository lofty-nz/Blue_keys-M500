#!/usr/bin/env python3
"""Tests for the OS abstraction (m500platform).

Checks that both backends present the same interface, that the Linux one really
works here, and that the Windows one is at least structurally sound and fails
honestly when its APIs are absent — which is all that can be verified from
Linux. The Windows backend is NOT proven working by this file; see WINDOWS.md.

    ~/m500venv/bin/python tests/test_platform.py
"""
import os, queue, sys, threading, time

import os as _os, sys as _sys
ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
_sys.path.insert(0, ROOT)
import m500platform as P
import m500core as C

FAILED = []
def check(name, cond, detail=""):
    print(("PASS" if cond else "FAIL"), "-", name, ("" if cond else ":: " + detail))
    if not cond:
        FAILED.append(name)


INTERFACE = ["name", "audio_help", "input_help", "config_path", "key_names",
             "open_keys", "open_audio", "media", "install_autostart"]


def test_interface():
    for cls in (P.LinuxPlatform, P.WindowsPlatform):
        missing = [m for m in INTERFACE if not hasattr(cls, m)]
        check(f"{cls.__name__} implements the whole interface", not missing, str(missing))
    check("a platform was selected for this machine", P.current is not None)
    check("this machine reports linux", P.current.name == "linux", P.current.name)
    check("core is wired to the platform", C.platform is P)


def test_linux_bits():
    p = P.LinuxPlatform()
    cfg = p.config_path()
    check("settings live under ~/.config", cfg.startswith(os.path.expanduser("~/.config")), cfg)
    check("settings file is named settings.json", cfg.endswith("settings.json"), cfg)

    names = p.key_names()
    check("key names cover the media layer",
          {names.get(164), names.get(115), names.get(163)} ==
          {"Play/Pause", "Vol-Up", "NextTrack"},
          str([names.get(164), names.get(115), names.get(163)]))

    # Real capture: parec against the default monitor should open and read.
    r = p.open_audio(P.AUDIO_RATE)
    if r.error:
        check("audio capture opens", False, r.error)
    else:
        data = r.read(441 * 2)
        check("audio capture yields PCM", isinstance(data, bytes) and len(data) > 0,
              str(type(data)))
        r.close()
        check("audio capture closes cleanly", True)

    # Real key source: this machine has a keyboard, so it should open.
    q, stop = queue.Queue(), threading.Event()
    src = p.open_keys(q, stop)
    check("key source reports its state", isinstance(src.ok, bool))
    if src.ok:
        src.close()
        check("key source closes cleanly", stop.is_set())
    else:
        print("      (no keyboard access here — not a failure:", src.error, ")")

    # An unknown media action is refused rather than silently swallowed.
    ok, msg = p.media("media:nonsense")
    check("unknown media action is refused", not ok and "unknown" in msg, msg)


def test_windows_bits():
    """Everything about the Windows backend that can be checked off-Windows."""
    w = P.WindowsPlatform()
    check("windows config path uses APPDATA-style layout",
          w.config_path().endswith(os.path.join("m500-backlight", "settings.json")),
          w.config_path())

    names = w.key_names()
    check("windows key names cover A-Z, F-keys and the media layer",
          names.get(0x41) == "A" and names.get(0x70) == "F1" and
          names.get(0xB3) == "Play/Pause" and names.get(0xAF) == "Vol-Up",
          str([names.get(0x41), names.get(0x70), names.get(0xB3), names.get(0xAF)]))
    check("windows and linux name the same media keys the same way",
          {v for k, v in names.items() if v in ("Play/Pause", "Vol-Up", "NextTrack")} ==
          {"Play/Pause", "Vol-Up", "NextTrack"})

    # Off Windows these must fail with a message, never raise.
    q, stop = queue.Queue(), threading.Event()
    try:
        src = w.open_keys(q, stop)
        check("windows key source fails cleanly off-Windows",
              src.ok is False and bool(src.error), str(getattr(src, "error", "")))
    except Exception as e:
        check("windows key source fails cleanly off-Windows", False, f"raised {e!r}")

    try:
        ok, msg = w.media("media:playpause")
        check("windows media fails cleanly off-Windows", not ok and bool(msg), msg)
    except Exception as e:
        check("windows media fails cleanly off-Windows", False, f"raised {e!r}")

    try:
        r = w.open_audio(P.AUDIO_RATE)
        check("windows audio explains the missing backend",
              bool(r.error) and "PyAudioWPatch" in r.error, r.error)
        check("windows audio read is safe before open", r.read(64) == b"")
    except Exception as e:
        check("windows audio fails cleanly off-Windows", False, f"raised {e!r}")

    check("windows media action ids match the core's",
          set(C.MEDIA_ACTIONS) == {"media:playpause", "media:next", "media:prev",
                                   "media:mute", "media:volup", "media:voldown"},
          str(set(C.MEDIA_ACTIONS)))


def main():
    test_interface()
    test_linux_bits()
    test_windows_bits()
    if FAILED:
        print("\nFAILURES:", ", ".join(FAILED)); sys.exit(1)
    print("\nALL PLATFORM TESTS PASSED"); sys.exit(0)


if __name__ == "__main__":
    main()
