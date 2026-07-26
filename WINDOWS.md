# Windows port — status and how to finish it

**Where it stands: the code is written, the structure is proven, and none of the
Windows-specific paths have been run on Windows.** No Windows machine with an
Apex M500 has touched this branch. Treat every ✱ below as "should work, unverified".

The Linux build is unaffected — the full test-suite still passes on Linux, and
that's what `main` ships.

## How the port is arranged

Everything OS-specific lives in one file, [m500platform.py](m500platform.py), behind
one interface. `m500core` calls that interface; the GUI and CLI never mention an OS.

| Concern | Linux (shipping) | Windows (✱ untested) |
|---|---|---|
| Settings file | `~/.config/m500-backlight/settings.json` | `%APPDATA%\m500-backlight\settings.json` |
| Keyboard events | `/dev/input/*-event-kbd` (evdev) | `SetWindowsHookExW(WH_KEYBOARD_LL)` on its own thread |
| Key codes/names | evdev codes | virtual-key codes, mapped to the same friendly names |
| Audio capture | `parec` on the default sink's monitor | WASAPI loopback via PyAudioWPatch |
| Media keys | `pactl` + `playerctl`/MPRIS | synthesised `VK_MEDIA_*` with `keybd_event` |
| Run at login | XDG `.desktop` in `~/.config/autostart` | `HKCU\…\CurrentVersion\Run` |
| Launcher | `run-gui.sh` | `run-gui.bat` |

Everything else — the HID protocol, all 16 effect waveforms, the animation loop,
the brightness floor, waveform previews, presets, the tray, the whole Tk window —
is already cross-platform and needs no work.

## Setting it up on Windows

```bat
python -m venv %USERPROFILE%\m500venv
%USERPROFILE%\m500venv\Scripts\pip install hid pystray pillow PyAudioWPatch
run-gui.bat
```

The `hid` package needs **hidapi.dll** beside it or on `PATH` — download the
official hidapi release and drop `hidapi.dll` into `%USERPROFILE%\m500venv\Scripts\`.
No driver install, no admin rights: Windows hands HID devices to normal users, and
a low-level keyboard hook needs no privileges either.

## What to check first, in order

1. **Device opens.** `python -c "import hid; print(hid.enumerate(0x1038, 0x1607))"`.
   The vendor interface is picked by usage page `0xFFC0`; Windows exposes each usage
   page as its own path, so the existing filter in `Device.__init__` should land on
   the right one — but this is the single most likely thing to need a tweak.
2. **Lighting.** Run the CLI first, it's the smallest surface:
   `m500ctl.py --brightness 50`, then `--effect pulse`. If brightness moves, the
   protocol layer is fine and everything visual follows.
3. **Keyboard hook.** Open the GUI's Keyboard tab, tick *Show keys as I press them*.
   Codes should stream in with sensible names. Watch for: autorepeat arriving as
   value 2 (we infer it from an already-held key), and that our own synthesised
   media keys are ignored — they carry `LLKHF_INJECTED`, which the callback filters
   so a bound media key can't retrigger itself.
4. **Audio.** Select the `audio` effect and play something. The likely failure is
   device/format selection in `_WasapiReader`: it opens the default output's
   loopback at the device's own rate and channel count, then downmixes to mono and
   decimates to 22 050 Hz by taking every *n*-th frame. Crude, but loudness is all
   the effect needs. If the meter is flat, print the chosen device info first.
5. **Media keys.** Bind one on the Keyboard tab, set it to a `Media:` action.
   `keybd_event` is deprecated in favour of `SendInput` — if it misbehaves, that's
   the swap to make.
6. **Autostart.** The registry Run value points at `pythonw.exe` + `m500gui.py`;
   check quoting survives a path with spaces (this project's folder has one).

## Known gaps

- **Key bindings don't transfer between OSes.** evdev codes and VK codes are
  different number spaces, so a `settings.json` learned on Linux has meaningless
  bindings on Windows. Re-learn them there. (Presets *do* transfer — they contain
  no key codes.)
- **`--watch` in the CLI** still uses hard-coded evdev codes for its modifier and
  arrows, so it's Linux-only for now. The GUI's Learn flow has no such problem
  because it binds whatever codes actually arrive.
- **Antivirus.** A global keyboard hook is exactly the shape of a keylogger. Expect
  heuristic warnings, especially if the app is ever shipped as a frozen binary.
- **Competition.** On Windows this competes with SteelSeries' own free software,
  which also does key remapping. The Linux value proposition — being the only
  option — doesn't exist here.

## Running the tests

The suite runs on Linux and covers the Linux backend plus everything portable.
`tests/test_platform.py` additionally checks that the Windows backend implements
the same interface, names keys consistently, and fails with a message rather than
an exception when its APIs are missing — which is as far as Linux can verify it.

On Windows, `tests/test_effects.py`, `tests/test_platform.py` and the parts of
`tests/test_presets.py` that feed synthetic events should pass as-is. The audio
suites need rewriting: they build an isolated PulseAudio null sink, which has no
WASAPI equivalent.
