#!/usr/bin/env python3
"""Tests for auto music mode, the waveform previews and the tray options.

Two halves:
  * logic — drives the real App with a stubbed capture engine, so we can feed
    exact loudness values and watch the effect switch to 'audio' and back.
  * live  — plays a real tone into an isolated null sink and checks the app
    switches on its own, then reverts after the quiet window.

Needs a DISPLAY (builds the real Tk window, withdrawn) and pactl/paplay.

    ~/m500venv/bin/python tests/test_auto_music.py
"""
import math, os, struct, subprocess, sys, tempfile, time, wave
import tkinter as tk

import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import m500core as C
import m500platform as P
import m500gui as M

# Never touch the user's real settings file.
C.CONFIG_FILE = os.path.join(tempfile.gettempdir(), "m500_test_auto_settings.json")
try:
    os.remove(C.CONFIG_FILE)
except OSError:
    pass

FAILED = []
def check(name, cond, detail=""):
    print(("PASS" if cond else "FAIL"), "-", name, ("" if cond else ":: " + detail))
    if not cond:
        FAILED.append(name)


class RecDev:
    path = "/dev/hidraw-rec"
    def __init__(self): self.frames = []
    def frame(self, b, seven=1): self.frames.append(int(b))
    def commit(self): pass
    def close(self): pass


class StubEngine:
    """Stands in for AudioEngine: no parec, loudness set by the test."""
    def __init__(self, state):
        self.state = state
        self.started = False
    def start(self): self.started = True
    def stop(self): self.started = False
    def running(self): return self.started
    def feed(self, raw):
        with self.state.lock:
            self.state.audio_raw = raw


def pump(root, secs):
    t0 = time.time()
    while time.time() - t0 < secs:
        root.update()
        time.sleep(0.01)


def set_slider(widget, callback, value):
    widget.set(value)
    callback(value)


# ------------------------------------------------------------------ logic tests
def test_logic():
    root = tk.Tk(); root.withdraw()
    app = M.App(root, RecDev())
    stub = StubEngine(app.state)
    app.audio = stub
    pump(root, 0.2)

    app.effect_var.set("pulse"); app.on_effect()
    set_slider(app.auto_thresh, app.on_auto_thresh, 5)
    set_slider(app.auto_quiet, app.on_auto_quiet, 2)
    app.auto_music_var.set(True); app.on_auto_music()
    check("engine runs in the background while auto mode is on", stub.running())

    # Silence: nothing changes.
    stub.feed(0.0005)                       # 0.5 < trigger 5
    pump(root, 0.6)
    check("quiet leaves the effect alone", app.effect_var.get() == "pulse",
          app.effect_var.get())

    # Sound above the trigger: switch to audio.
    stub.feed(0.05)                         # 50 >= trigger 5
    pump(root, 0.6)
    check("sound switches to the audio effect", app.effect_var.get() == "audio",
          app.effect_var.get())
    check("audio effect reached the animator", app.state.effect == "audio")

    # Still playing after longer than the quiet window: must stay on audio.
    t0 = time.time()
    while time.time() - t0 < 2.5:
        stub.feed(0.05)
        root.update(); time.sleep(0.01)
    check("keeps audio while sound continues", app.effect_var.get() == "audio",
          app.effect_var.get())

    # A saved config must not inherit the temporary switch.
    app.save_settings()
    import json
    with open(C.CONFIG_FILE) as f:
        saved = json.load(f)
    check("settings save the user's effect, not the auto one",
          saved.get("effect") == "pulse", str(saved.get("effect")))

    # Quiet: revert only after the full quiet window (2s here).
    stub.feed(0.0)
    pump(root, 1.0)
    check("does not revert before the quiet window", app.effect_var.get() == "audio",
          app.effect_var.get())
    pump(root, 1.8)
    check("reverts to the previous effect after quiet", app.effect_var.get() == "pulse",
          app.effect_var.get())
    check("previous effect reached the animator", app.state.effect == "pulse")

    # Manual override during an auto switch must stick.
    stub.feed(0.05); pump(root, 0.6)
    check("re-triggers on new sound", app.effect_var.get() == "audio", app.effect_var.get())
    app.effect_var.set("candle"); app.on_effect()      # user takes over
    stub.feed(0.0)
    pump(root, 2.8)
    check("manual choice is not undone by the quiet timer",
          app.effect_var.get() == "candle", app.effect_var.get())

    # Turning the mode off stops the background capture (audio effect not selected).
    app.auto_music_var.set(False); app.on_auto_music()
    check("engine stops when auto mode is switched off", not stub.running())

    # Tray options persist.
    if M.TRAY_OK:
        app.start_tray_var.set(True); app.on_start_tray_toggle()
        with open(C.CONFIG_FILE) as f:
            saved = json.load(f)
        check("start-minimized persists", saved.get("start_tray") is True)
        check("start-minimized implies close-to-tray", saved.get("tray") is True)
        app.start_tray_var.set(False); app.on_start_tray_toggle()

    # Waveform strips: one canvas per effect, each drawn with content.
    app.redraw_waves()
    root.update()
    missing = [e for e in M.CYCLE + ["morse"] if e not in app.wave_canvases]
    check("a preview strip exists for every effect", not missing, str(missing))
    empty = [e for e, c in app.wave_canvases.items() if not c.find_all()]
    check("every preview strip is drawn", not empty, str(empty))

    # The strip follows the sliders: brightness 20 must not draw above brightness 100.
    set_slider(app.bright, app.on_bright, 100); app.redraw_waves()
    hi = max(M.wave_samples("pulse", int(app.speed.get()), 100, 0))
    set_slider(app.bright, app.on_bright, 20); app.redraw_waves()
    lo = max(M.wave_samples("pulse", int(app.speed.get()), 20, 0))
    check("preview tracks the brightness slider", lo < hi, f"{lo} !< {hi}")

    app.on_quit()


# ------------------------------------------------------------------- live test
NULL_SINK = "m500test_auto"

def gen_tone_wav(path, secs=3.0, freq=440.0, amp=0.6):
    rate = 44100
    w = wave.open(path, "w"); w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
    fr = bytearray()
    for n in range(int(rate * secs)):
        fr += struct.pack("<h", int(amp * 32767 * math.sin(2 * math.pi * freq * n / rate)))
    w.writeframes(bytes(fr)); w.close()


def test_live():
    mod = subprocess.run(["pactl", "load-module", "module-null-sink",
                          f"sink_name={NULL_SINK}",
                          f"sink_properties=device.description={NULL_SINK}"],
                         capture_output=True, text=True).stdout.strip()
    P.default_monitor = lambda: NULL_SINK + ".monitor"
    root = tk.Tk(); root.withdraw()
    app = M.App(root, RecDev())
    pump(root, 0.2)
    app.effect_var.set("breathe"); app.on_effect()
    set_slider(app.auto_thresh, app.on_auto_thresh, 5)
    set_slider(app.auto_quiet, app.on_auto_quiet, 2)
    app.auto_music_var.set(True); app.on_auto_music()
    pump(root, 0.6)

    with app.state.lock:
        err = app.state.audio_err
    if err:
        check("parec available for live auto test", False, err)
    else:
        check("stays put while the sink is silent", app.effect_var.get() == "breathe",
              app.effect_var.get())
        wav = os.path.join(tempfile.gettempdir(), "m500_auto_tone.wav")
        gen_tone_wav(wav, secs=3.0)
        play = subprocess.Popen(["paplay", "--device=" + NULL_SINK, wav])
        switched = False
        t0 = time.time()
        while time.time() - t0 < 3.0 and play.poll() is None:
            root.update(); time.sleep(0.01)
            if app.effect_var.get() == "audio":
                switched = True
        check("real audio triggers the switch", switched, app.effect_var.get())
        play.wait()
        pump(root, 3.2)                     # 2s quiet window + margin
        check("reverts after the sound stops", app.effect_var.get() == "breathe",
              app.effect_var.get())

    app.on_quit()
    if mod:
        subprocess.run(["pactl", "unload-module", mod], capture_output=True)


def main():
    test_logic()
    print("=== live capture ===")
    test_live()
    try:
        os.remove(C.CONFIG_FILE)
    except OSError:
        pass
    if FAILED:
        print("\nFAILURES:", ", ".join(FAILED)); sys.exit(1)
    print("\nALL AUTO-MUSIC TESTS PASSED"); sys.exit(0)


if __name__ == "__main__":
    main()
