#!/usr/bin/env python3
"""End-to-end GUI integration test for the audio effect.

Builds the real App with a fake keyboard device that RECORDS the brightness
values the app would send to the M500, drives it through the actual UI path
(select 'audio' effect), plays a tone, and asserts the recorded brightness
tracks the sound and the on-screen level meter moves. Needs a DISPLAY.

    ~/m500venv/bin/python test_app_audio.py
"""
import math, os, struct, subprocess, sys, tempfile, time, wave
import tkinter as tk
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import m500core as C
import m500platform as P
import m500gui as M

# Isolate tests from the user's real settings file: never read or clobber it.
C.CONFIG_FILE = os.path.join(tempfile.gettempdir(), "m500_test_settings.json")
try:
    os.remove(C.CONFIG_FILE)
except OSError:
    pass

FAILED = []
def check(name, cond, detail=""):
    print(("PASS" if cond else "FAIL"), "-", name, ("" if cond else ":: " + detail))
    if not cond: FAILED.append(name)


class RecDev:
    path = "/dev/hidraw-rec"
    def __init__(self): self.frames = []
    def frame(self, b, seven=1): self.frames.append(int(b))
    def commit(self): pass
    def close(self): pass


def gen_tone_wav(path, secs=3.0, freq=440.0, amp=0.6):
    rate = 44100
    w = wave.open(path, "w"); w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
    fr = bytearray()
    for n in range(int(rate*secs)):
        fr += struct.pack("<h", int(amp*32767*math.sin(2*math.pi*freq*n/rate)))
    w.writeframes(bytes(fr)); w.close()


# Isolated null sink so the GUI test is immune to real desktop audio.
NULL_SINK = "m500test_gui"

def make_null_sink():
    r = subprocess.run(["pactl", "load-module", "module-null-sink",
                        f"sink_name={NULL_SINK}",
                        f"sink_properties=device.description={NULL_SINK}"],
                       capture_output=True, text=True)
    return r.stdout.strip()

def remove_null_sink(mod):
    if mod:
        subprocess.run(["pactl", "unload-module", mod], capture_output=True)


def pump(root, secs):
    """Spin the Tk event loop for `secs` (so poll_keys / meter updates run)."""
    t0 = time.time()
    while time.time() - t0 < secs:
        root.update()
        time.sleep(0.01)


def set_slider(widget, callback, value):
    """Simulate a user moving a slider: update the widget AND invoke its command
    (tk.Scale.set() alone does not fire the command in an unmapped window)."""
    widget.set(value)
    callback(value)


def test_autostart_from_config():
    """A saved config with effect=audio must auto-start the engine on launch."""
    import json
    with open(C.CONFIG_FILE, "w") as f:
        json.dump({"effect": "audio", "level": 100, "floor": 0}, f)
    root = tk.Tk(); root.withdraw()
    app = M.App(root, RecDev())
    pump(root, 0.4)
    check("engine auto-starts when config effect=audio", app.audio.running())
    app.on_quit()
    try:
        os.remove(C.CONFIG_FILE)
    except OSError:
        pass


def main():
    test_autostart_from_config()

    # Route the app's capture to an isolated null sink (immune to real audio).
    mod = make_null_sink()
    P.default_monitor = lambda: NULL_SINK + ".monitor"

    root = tk.Tk(); root.withdraw()
    dev = RecDev()
    app = M.App(root, dev)
    pump(root, 0.2)

    # Select the audio effect through the real UI callback.
    app.effect_var.set("audio")
    app.on_effect()
    check("engine starts when audio selected", app.audio.running())
    pump(root, 0.4)

    with app.state.lock:
        err = app.state.audio_err
    if err:
        check("parec available for GUI test", False, err)
        app.on_quit(); print("\nFAILURES"); sys.exit(1)

    # Baseline (silence): brightness should sit near the floor (0 by default).
    set_slider(app.floor, app.on_floor, 0)
    set_slider(app.bright, app.on_bright, 100)
    pump(root, 0.4)
    dev.frames.clear()
    pump(root, 0.3)
    base = max(dev.frames) if dev.frames else 0
    check("quiet -> near-dark frames", base <= 8, f"max_quiet={base}")

    # Play a 3s tone into the isolated sink; brightness must climb, meter must move.
    wav = os.path.join(tempfile.gettempdir(), "m500_app_tone.wav")
    gen_tone_wav(wav, secs=3.0)
    play = subprocess.Popen(["paplay", "--device=" + NULL_SINK, wav])
    peak_bright, peak_meter = 0, 0.0
    t0 = time.time()
    while time.time() - t0 < 2.5 and play.poll() is None:
        root.update()
        if dev.frames:
            peak_bright = max(peak_bright, max(dev.frames[-30:]))
        peak_meter = max(peak_meter, float(app.audio_meter["value"]))
        time.sleep(0.01)
    check("keyboard brightness tracks audio (peak>60)", peak_bright > 60, f"peak={peak_bright}")
    check("on-screen meter moves with audio (>40)", peak_meter > 40, f"meter={peak_meter:.0f}")
    play.wait()

    # Floor is honoured live: raise floor, let audio decay, quiet frames sit at floor.
    set_slider(app.floor, app.on_floor, 30)
    pump(root, 1.6)                        # let audio decay AND floor take effect
    dev.frames.clear(); pump(root, 0.3)
    lo = min(dev.frames) if dev.frames else 0
    check("floor honoured during audio (>=29)", lo >= 29, f"min={lo}")

    # Switching away stops the engine (allow the capture thread a moment to exit).
    app.effect_var.set("solid"); app.on_effect()
    pump(root, 0.4)
    check("engine stops when leaving audio", not app.audio.running())

    app.on_quit()
    remove_null_sink(mod)
    if FAILED:
        print("\nFAILURES:", ", ".join(FAILED)); sys.exit(1)
    print("\nALL GUI AUDIO TESTS PASSED"); sys.exit(0)


if __name__ == "__main__":
    main()
