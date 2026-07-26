# M500 controller — fork notes

## Folder layout
```
m500gui.py  m500ctl.py  run-gui.sh  help.html      the app, the CLI, the launcher, the manual
m500-startup.sh  m500-backlight.desktop            generated login-startup files
tests/     self-checks (effects, audio, GUI, auto music)
tools/     unrelated helper scripts (mousewatch.sh)
archive/   frozen old versions + an unused local venv — nothing here runs
```
A one-line memo for every file lives in the app under **Help / About**, and in
`help.html` § *Files & About*. Both come from `FILE_MEMO` in `m500gui.py`, so update
that list if you add a file.

## Versions
- **v1 (backup):** `archive/m500gui_v1.py` — the controller as it stood before the audio
  work (two-column layout, HW/SW tags, min-brightness floor, 1–100 speed, chord
  key-binding, keystroke monitor). Frozen fork point; no audio code.
- **v2:** `m500gui.py` — v1 **plus** the desktop-audio effect.
- **v2.1 (current):** adds auto music mode, per-effect waveform previews, a proper tray
  mode (`--tray` / start-minimized) and the in-app Help/About. This is what `run-gui.sh`
  launches.

To run v1 instead (if you ever want to compare/revert):
```
~/m500venv/bin/python "archive/m500gui_v1.py"
```

## New in v2.1
- **Auto music mode** (right column): capture runs in the background on every effect;
  raw loudness ×1000 above *Trigger level* switches to `audio`, and *Switch back after
  quiet* seconds below it restores the previous effect. Detection uses the **un-gained,
  un-filtered** RMS so the look sliders can't move the trigger point. A manual effect
  change (radio or learned chord) cancels the pending revert, and `save_settings()`
  stores the user's effect rather than the temporary one.
- **Waveform previews**: `wave_samples()` walks the real `gen_frames()` for 2 s and the
  strips redraw (debounced 80 ms) whenever a shaping slider moves.
- **Tray**: `--tray` / "Start minimized in tray" start hidden; the *Minimize to tray*
  button hides on demand. Needs `pystray` + `pillow` in the venv.

## New in v2: the `audio` effect
Backlight brightness tracks your **desktop audio** loudness (music/video/games).

- Capture: spawns `parec` on the **default sink's `.monitor`** (PulseAudio/PipeWire).
  No new Python deps — DSP is stdlib. `parec` was already present on this machine.
- Signal path: `parec` → per-~10ms RMS → attack/decay envelope follower → `state.audio_level`
  (0..1) → animator maps it between **Minimum (floor)** and **Brightness (level)**.
- Controls (right column, "Audio" tile):
  - **Gain** (1–40): scales quiet audio up.
  - **Smoothing** (1 snappy … 100 smooth): envelope decay speed.
  - **Live level**: on-screen meter mirroring the keyboard (so you can verify it
    without looking at the keys).
- Engine runs only while the `audio` effect is selected; auto-starts if the app
  launches with `effect=audio` saved. Settings (`audio_gain`, `audio_smooth`) persist.

### If the keyboard stays dark in audio mode
1. Make sure sound is actually playing to the **default** output (system tray picker) —
   that's the sink it listens to.
2. Watch the **Live level** meter: moving = capture works, the light is just following it
   (raise Gain, or Minimum for a base glow).
3. Meter flat = capture problem; the status bar shows `AUDIO ERROR: …` if `parec` failed.

## Tests (run with the venv python; needs the `hid` module the app imports)
```
cd "~/M500 LED CONTROLLER"
~/m500venv/bin/python tests/test_effects.py      # effect waveform generator (headless)
~/m500venv/bin/python tests/test_audio.py        # DSP + engine + animator (headless)
~/m500venv/bin/python tests/test_app_audio.py    # full GUI end-to-end (needs a display)
~/m500venv/bin/python tests/test_auto_music.py   # auto music mode, waveforms, tray options
```
(The test files add the project root to `sys.path` themselves, so no `PYTHONPATH` needed.)
Both play a generated tone through the speakers and capture it back via the monitor, so
they verify the whole path **without anyone watching the keyboard**. A fake HID device
records the exact brightness values the app would send to the M500; tests assert those
values rise/fall with the sound and honour the floor. 26 checks total, all passing.
Tests use a temp settings file, so they never touch your real config.
