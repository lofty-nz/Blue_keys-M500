# Changelog

Newest first. Versions are the `APP_VERSION` in `m500core.py`, shown in Help / About
and by `m500ctl.py --version`.

## 3.0-dev — cross-platform structure, Windows backend (unreleased)

**Everything OS-specific now lives in `m500platform.py`** behind one interface:
settings location, keyboard events, audio capture, media keys and run-at-login.
`m500core` calls that interface and nothing else in the codebase names an OS. The
Linux implementation is the code that has always shipped, moved rather than
rewritten — the full suite still passes.

**A Windows backend** written against the same interface: a `WH_KEYBOARD_LL` hook
for key events (ignoring our own synthesised keys via `LLKHF_INJECTED`, so a bound
media key can't retrigger itself), WASAPI loopback capture via PyAudioWPatch,
`VK_MEDIA_*` synthesis for media actions, `%APPDATA%` for settings, and the HKCU
Run key for autostart. Plus `run-gui.bat`.

**None of the Windows paths have been run on Windows** — see [WINDOWS.md](WINDOWS.md)
for what to test first and the known gaps (key codes don't transfer between OSes;
the CLI's `--watch` still assumes evdev codes).

**Tests:** `tests/test_platform.py` checks both backends expose the same interface,
that the Linux one really captures audio and keys here, and that the Windows one
fails with a message rather than an exception when its APIs are absent — as far as
Linux can verify it. Fixed one real bug it found: the Windows key-source guard only
wrapped the `import`, so touching `ctypes.WinDLL` off-Windows raised instead of
degrading.

## 2.3 — presets and the special-key layer

**Presets.** `+ Add` on the Lighting tab names the current look — effect, brightness,
minimum, speed, reactive peak/fade, audio gain/smoothing/filters, the keystroke overlay
and the Morse text — and Apply/Update/Delete manage it from there. Presets show up in the
tray icon's menu, can be bound to a key, and work from scripts via
`m500ctl --preset NAME` / `--list-presets` (other flags override the preset).

**Special keys.** A Learn row for each of the six media keys (skip back, play/pause, skip
forward, mute, volume up/down). Learn captures the code the key really sends, then a
dropdown decides what it does: nothing, a lighting action, one of your presets, or the
media command itself — volume/mute through `pactl`, transport through `playerctl` if
installed and otherwise straight to the first MPRIS player over `gdbus`, so play/pause
works with no extra packages. Default is `(nothing)`, because a desktop that already
handles the key would otherwise act on it twice. Nothing is ever grabbed — the app only
reads `/dev/input` — and special keys fire on the initial press only, so holding one
doesn't skip ten tracks.

A code drives one thing at a time: learning a code that's bound elsewhere releases the old
binding and shows it as `(unbound)`.

**Fixes found while building this:** the button bar could be squeezed to nothing on a short
window (the notebook was packed before it, so it won the space fight), the window was sized
to whichever tab happened to be showing rather than the largest, and quitting left Tk timers
pending — which logged `invalid command name …poll_auto_music` after the window was gone.

## 2.2 — one engine, tabbed window, working CLI

**Split the engine out.** `m500core.py` now holds the HID protocol, effect waveforms,
animation loop, evdev reader, audio capture and the preview sampler; `m500gui.py` and
`m500ctl.py` are front ends onto it. Before this the CLI carried its own copy of all of
it and had quietly fallen behind — 8 effects instead of 16, a 1–5 speed scale instead of
1–100, no brightness floor, `breathe` still treated as a hardware effect. There is now
one implementation, so that can't happen again.

**The CLI is a real tool again.** Every GUI effect (including `audio` and `reactive`),
the same 1–100 speed, `--floor`, `--fade`, `--gain`, `--keystroke-max`, `--list`,
`--about`, `--version`, and honest behaviour for `--save` (it says so rather than
silently doing nothing when the effect is animated).

**Tabbed window.** Lighting / Sound / Keyboard / Startup & tray over a permanent button
bar and status line, replacing the single scrolling column that had grown taller than the
screen. The window now fits on any display without scrolling, and the startup and tray
options have their explanations next to them instead of only in the manual.

**Tidied the folder.** Removed the frozen v1 copies and the unused local venv (both are
in git history), moved the unrelated `mousewatch.sh` out to `~/bin/`, stopped tracking the
two generated files that contain machine-local paths, and replaced FORK_NOTES with this
changelog. `FILE_MEMO` in the core is the single source for the file list shown in
Help / About, `m500ctl.py --about` and the manual.

**Tests:** added `tests/test_cli.py` (flags, engine parity, fake-device runs, Ctrl-C
restores the light). The engine suites now import `m500core` directly; the GUI suites
still drive the real window.

## 2.1 — auto music mode, waveform previews, tray

- **Auto music mode**: capture runs in the background on every effect, so sound starting
  can switch the light to `audio` and N seconds of quiet switch it back. Detection uses
  the raw, un-gained, un-filtered RMS, so tuning how the light *looks* never moves the
  point at which it *switches*. A manual effect change cancels the pending revert, and
  saved settings keep the user's effect rather than the temporary one.
- **Waveform previews**: each effect row shows brightness over the next 2 s, sampled from
  the real `gen_frames()`, redrawn (debounced) when a shaping slider moves.
- **Tray**: `--tray` / "Start minimized in tray" start hidden; a Minimize to tray button
  hides on demand. The tray code existed before this but had never worked — `pystray` and
  `pillow` were not installed.
- In-app **Help / About** window with version, live paths and the per-file memo.

## 2.0 — desktop audio

- The `audio` effect: brightness follows the default sink's monitor, captured with
  `parec`. Gain, envelope smoothing, high/low-pass filters and an on-screen level meter.
  DSP is stdlib only.
- The engine ran only while the audio effect was selected (2.1 relaxed this for auto
  music mode).

## 1.0 — the original controller

Two-column window, HW/SW tags, minimum-brightness floor, 1–100 speed, chord key-binding
via Learn, keystroke monitor. `breathe` moved from a firmware effect to a software one so
the brightness floor applies to it. The frozen copies live in git history only —
`git show 114ee95:archive/m500gui_v1.py`.

## Testing

```bash
~/m500venv/bin/python tests/test_effects.py      # effect waveforms (headless)
~/m500venv/bin/python tests/test_audio.py        # tone in, captured back, DSP + animator
~/m500venv/bin/python tests/test_app_audio.py    # full GUI end-to-end (needs a display)
~/m500venv/bin/python tests/test_auto_music.py   # auto music mode, previews, tray
~/m500venv/bin/python tests/test_presets.py      # presets + special-key bindings
~/m500venv/bin/python tests/test_cli.py          # m500ctl flags + engine parity
```

The audio suites play a generated tone into an **isolated null sink** and assert on the
exact brightness values a fake HID device records, so the whole path is verified without
anyone watching the keyboard, and without real desktop audio affecting the result. Tests
use a temp settings file and never touch your config. The test files add the project root
to `sys.path` themselves, so no `PYTHONPATH` is needed.
