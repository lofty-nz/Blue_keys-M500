#!/usr/bin/env python3
"""Tests for presets and the special-key (media layer) bindings.

Drives the real App with a fake HID device and a temp settings file, and feeds
synthetic key events through the same queue the evdev reader uses — so binding,
matching and dispatch are exercised exactly as they run for real. Media commands
are stubbed, so nothing touches your volume or your music.

Needs a DISPLAY (the window is built, withdrawn).

    ~/m500venv/bin/python tests/test_presets.py
"""
import json, os, subprocess, sys, tempfile, time
import tkinter as tk

import os as _os, sys as _sys
ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
_sys.path.insert(0, ROOT)
import m500core as C
import m500gui as M

C.CONFIG_FILE = os.path.join(tempfile.gettempdir(), "m500_test_preset_settings.json")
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


def pump(root, secs=0.15):
    t0 = time.time()
    while time.time() - t0 < secs:
        root.update()
        time.sleep(0.01)


def press(app, root, *codes):
    """Simulate holding `codes` together, then releasing them."""
    for c in codes:
        app.kb_queue.put((c, 1, "test"))
    pump(root, 0.12)
    for c in codes:
        app.kb_queue.put((c, 0, "test"))
    pump(root, 0.12)


def learn(app, root, target, *codes):
    """Run the real learn flow: click Learn, hold the key, wait for the window."""
    app.start_learn(target)
    for c in codes:
        app.kb_queue.put((c, 1, "test"))
    pump(root, 1.8)                       # learn window is 1.5s
    for c in codes:
        app.kb_queue.put((c, 0, "test"))
    pump(root, 0.1)


def main():
    # Don't open the real keyboard: this test feeds its own events, and a real
    # reader would mix whatever is being typed on the machine into the chords.
    # The App calls core.open_key_source by attribute, so patching it here is
    # enough (unlike a name m500gui imported directly).
    C.open_key_source = lambda q, stop: C.platform.KeySource(False, "stubbed for test")

    root = tk.Tk(); root.withdraw()
    app = M.App(root, RecDev())
    app.kb_ok = True                      # allow Learn without real /dev/input
    app.kb_enabled.set(True)
    pump(root, 0.2)

    # ---------------------------------------------------------------- presets
    app.effect_var.set("candle"); app.on_effect()
    app.bright.set(80); app.on_bright(80)
    app.floor.set(12); app.on_floor(12)
    M.simpledialog.askstring = lambda *a, **k: "Chill"      # stub the name prompt
    app.on_preset_add()
    check("+ Add saves a preset", [p["name"] for p in app.presets] == ["Chill"],
          str(app.presets))
    saved = app.presets[0]
    check("preset captures the whole look",
          saved["effect"] == "candle" and saved["level"] == 80 and saved["floor"] == 12,
          str(saved))
    check("preset appears in the list widget",
          app.preset_list.get(0, "end") == ("Chill",), str(app.preset_list.get(0, "end")))

    # A second preset, then apply the first back over it.
    app.effect_var.set("strobe"); app.on_effect()
    app.bright.set(100); app.on_bright(100)
    M.simpledialog.askstring = lambda *a, **k: "Party"
    app.on_preset_add()
    check("two presets saved", len(app.presets) == 2, str(len(app.presets)))

    app.on_preset_apply("Chill")
    pump(root)
    check("applying a preset restores the effect", app.effect_var.get() == "candle",
          app.effect_var.get())
    check("applying a preset restores the sliders",
          int(app.bright.get()) == 80 and int(app.floor.get()) == 12,
          f"{app.bright.get()}/{app.floor.get()}")
    check("applying a preset reaches the animator", app.state.effect == "candle",
          app.state.effect)

    # Update rewrites the preset from the live look.
    app.bright.set(45); app.on_bright(45)
    app.preset_list.selection_clear(0, "end"); app.preset_list.selection_set(0)
    app.on_preset_update()
    check("Update rewrites the preset", C.find_preset(app.presets, "Chill")["level"] == 45,
          str(C.find_preset(app.presets, "Chill")))

    # ------------------------------------------------------- special-key layer
    PLAY, VOLUP, NEXTTRK = 164, 115, 163
    learn(app, root, "sp:play_pause", PLAY)
    check("special key learns its code", app.special["play_pause"]["chord"] == [PLAY],
          str(app.special["play_pause"]))
    check("learned key is labelled by name",
          "Play/Pause" in app.special_labels["play_pause"].cget("text"),
          app.special_labels["play_pause"].cget("text"))

    # Point it at a preset through the dropdown, exactly as the UI does.
    app.special_action_vars["play_pause"].set(M.PRESET_PREFIX + "Party")
    app.on_special_action("play_pause")
    check("dropdown assignment is stored",
          app.special["play_pause"]["action"] == "preset:Party",
          str(app.special["play_pause"]))

    app.on_preset_apply("Chill"); pump(root)
    press(app, root, PLAY)
    check("pressing the special key applies its preset",
          app.effect_var.get() == "strobe", app.effect_var.get())

    # A media action runs the media command (stubbed — no volume is harmed).
    calls = []
    C.media_action = lambda a: (calls.append(a), (True, "stub " + a))[1]
    learn(app, root, "sp:vol_up", VOLUP)
    app.special_action_vars["vol_up"].set(C.MEDIA_ACTIONS["media:volup"])
    app.on_special_action("vol_up")
    press(app, root, VOLUP)
    check("media action fires the media command", calls == ["media:volup"], str(calls))

    # A key with no action assigned must do nothing at all.
    learn(app, root, "sp:skip_fwd", NEXTTRK)
    before = app.effect_var.get()
    calls.clear()
    press(app, root, NEXTTRK)
    check("unassigned special key does nothing",
          app.effect_var.get() == before and not calls, f"{app.effect_var.get()} {calls}")

    # Media keys must not autorepeat into a burst.
    calls.clear()
    app.kb_queue.put((VOLUP, 1, "test"))
    for _ in range(5):
        app.kb_queue.put((VOLUP, 2, "test"))     # autorepeat
    pump(root, 0.2)
    app.kb_queue.put((VOLUP, 0, "test")); pump(root)
    check("autorepeat doesn't repeat the media action", calls == ["media:volup"], str(calls))

    # One chord drives one thing: re-learning it elsewhere releases the old owner.
    learn(app, root, "sp:mute", VOLUP)
    check("re-learning a code frees the previous binding",
          app.special["vol_up"]["chord"] == [] and app.special["mute"]["chord"] == [VOLUP],
          f"{app.special['vol_up']} {app.special['mute']}")

    # Deleting a preset unhooks any key pointing at it.
    app.preset_list.selection_clear(0, "end")
    names = list(app.preset_list.get(0, "end"))
    app.preset_list.selection_set(names.index("Party"))
    M.messagebox.askyesno = lambda *a, **k: True
    app.on_preset_delete()
    check("deleting a preset drops it", C.find_preset(app.presets, "Party") is None)
    check("a key bound to it falls back to nothing",
          app.special["play_pause"]["action"] == "", str(app.special["play_pause"]))

    # ------------------------------------------------------------ persistence
    app.save_settings()
    with open(C.CONFIG_FILE) as f:
        s = json.load(f)
    check("presets persist", [p["name"] for p in s.get("presets", [])] == ["Chill"],
          str(s.get("presets")))
    check("special keys persist", s["special"]["mute"]["chord"] == [VOLUP],
          str(s.get("special")))
    app.on_quit()

    # Reload into a fresh App: everything must come back.
    root2 = tk.Tk(); root2.withdraw()
    app2 = M.App(root2, RecDev())
    app2.kb_ok = True
    pump(root2, 0.2)
    check("presets reload", [p["name"] for p in app2.presets] == ["Chill"],
          str(app2.presets))
    check("special-key chords reload", app2.special["mute"]["chord"] == [VOLUP],
          str(app2.special["mute"]))
    check("dropdowns list the reloaded presets",
          M.PRESET_PREFIX + "Chill" in app2.special_boxes["mute"]["values"],
          str(app2.special_boxes["mute"]["values"]))
    app2.on_quit()

    # ------------------------------------------------------------------- CLI
    r = subprocess.run([sys.executable, os.path.join(ROOT, "m500ctl.py"), "--list-presets"],
                       capture_output=True, text=True, env={**os.environ},
                       timeout=20)
    # The CLI reads the real config path, so just check it doesn't fall over.
    check("m500ctl --list-presets runs", r.returncode == 0, r.stdout + r.stderr)

    try:
        os.remove(C.CONFIG_FILE)
    except OSError:
        pass
    if FAILED:
        print("\nFAILURES:", ", ".join(FAILED)); sys.exit(1)
    print("\nALL PRESET / SPECIAL-KEY TESTS PASSED"); sys.exit(0)


if __name__ == "__main__":
    main()
