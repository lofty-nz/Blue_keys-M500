# Blue_keys — Apex M500 MX Blue Keyboard Backlight Controller

**Your keyboard, glowing to the beat.**

[![Blue Keys brochure](docs/brochure-hero.jpg)](docs/Blue-Keys-M500-brochure.pdf)

📄 **Brochure:** [PDF (5 pages)](docs/Blue-Keys-M500-brochure.pdf) · [one long image](docs/brochure.jpg) · [HTML source](docs/brochure.html)

A native Linux controller for the **SteelSeries Apex M500**'s single-zone blue backlight.
SteelSeries' own software is Windows-only; this talks to the keyboard directly over USB HID —
no daemon, no root once set up.

![Lighting tab: the effect list with a waveform preview per effect, and presets](docs/screenshot.png)

## What it does

- **16 effects** — solid, breathe, pulse, throb, heartbeat, blink, flicker, twinkle, candle,
  strobe, alarm, sawtooth, ramp, reactive, audio, morse. `solid` is held by the keyboard's
  firmware; the rest render in software at 60 FPS (volatile, so they don't wear the onboard flash).
- **Waveform previews** — every effect row shows its brightness over the next 2 seconds, sampled
  from the same generator that drives the LED, redrawn live as you move the sliders.
- **Desktop audio mode** — brightness tracks whatever you're listening to, captured from the
  default sink's monitor via `parec`. Gain, envelope smoothing and high/low-pass filters
  (so you can ride the bass or the treble), plus an on-screen level meter.
- **Auto music mode** — switch to the audio effect on its own when sound starts, and back to your
  previous pattern once it's been quiet for N seconds (default 10). Detection uses raw loudness,
  so tuning how the light *looks* never changes when it *switches*.
- **Reactive typing** — keypresses pump the light to a peak that fades back; either as its own
  effect or layered on top of any other one.
- **Learn your special-key layer** — the M500's special key is invisible to Linux (it only changes
  what the *other* keys report), so the app learns the resulting chord and binds effect/speed/
  brightness control to it.
- **Brightness floor** — a minimum the light never dips below, so effects that fade to dark keep
  a base glow.
- **Presets** — save the whole look (effect + every slider) under a name, recall it from the
  list, the tray menu, a key, or `m500ctl --preset`.
- **Special-key layer** — learn each of the six media keys (skip back, play/pause, skip fwd,
  mute, vol up/down) and point it at a lighting action, a preset, or the media command itself
  (volume via `pactl`, transport via `playerctl`/MPRIS). Nothing is grabbed, so your desktop's
  own handling still works.
- **System tray** — minimize to tray, start minimized, run at login.
- **Help / About in-app** — version, live paths, and a one-line memo for every file in the project.

Both programs are thin front ends over one engine (`m500core.py`), so the CLI has exactly the
effects, speed scale and brightness floor the GUI does — they can't drift apart.

## Requirements

- Linux with `hidraw` (tested on Linux Mint / Cinnamon)
- Python 3 + Tk — `sudo apt install python3-tk`
- `hid` (hidapi) — the only required Python dep; it needs the system library: `sudo apt install libhidapi-hidraw0`
- Optional: `pystray` + `pillow` for the tray, `pulseaudio-utils` (`parec`) for audio modes

## Install

```bash
sudo apt install python3-tk libhidapi-hidraw0   # Tk window + the library 'hid' loads
python3 -m venv ~/m500venv
~/m500venv/bin/pip install hid
~/m500venv/bin/pip install pystray pillow      # optional: system tray

# device access (once), then replug the keyboard
echo 'KERNEL=="hidraw*", SUBSYSTEM=="hidraw", ATTRS{idVendor}=="1038", ATTRS{idProduct}=="1607", MODE="0660", GROUP="input", TAG+="uaccess"' \
  | sudo tee /etc/udev/rules.d/99-steelseries-m500.rules
sudo udevadm control --reload-rules && sudo udevadm trigger --subsystem-match=hidraw

# keyboard access for Learn / reactive (once), then reboot
sudo usermod -aG input "$USER"
```

## Run

```bash
./run-gui.sh            # GUI (picks the venv python and the 'input' group)
./run-gui.sh --tray     # start hidden in the system tray
```

The window is four tabs — **Lighting** (effects + waveform previews + sliders), **Sound**
(audio effect + auto music mode), **Keyboard** (learn chords + keystroke monitor) and
**Startup & tray** — over a button bar and a status line.

Headless, same engine:

```bash
m500ctl.py --list                      # effects, flags, what each one means
m500ctl.py --effect pulse              # animate until Ctrl-C
m500ctl.py --effect ramp --speed 70 --floor 15
m500ctl.py --effect audio --gain 12    # backlight follows desktop sound
m500ctl.py --brightness 70             # solid at 70, sets and exits
m500ctl.py --watch --mod scrolllock    # live control from the keyboard
m500ctl.py --list-presets              # presets saved in the GUI
m500ctl.py --preset "Chill evening"    # apply one (other flags override it)
```

![Keyboard tab: lighting shortcuts and the special-key layer](docs/screenshot-keys.png)

![Sound tab: audio effect settings and auto music mode](docs/screenshot-sound.png)

Open **Help / About** in the app, or `help.html`, for the full manual.

## Layout

| Path | What it is |
|------|------------|
| `m500core.py` | The engine: HID protocol, effect waveforms, animation loop, evdev reader, audio capture. No UI, so it tests headlessly. |
| `m500gui.py` | The window only — tabs, sliders, previews, tray, Help/About |
| `m500ctl.py` | The same engine from a terminal or a script |
| `run-gui.sh` | Launcher — venv python + `input` group, passes `--tray` through |
| `help.html` | Full manual (opened by the app's Help / About) |
| `docs/` | Screenshots and the brochure (`brochure.html` → `render_brochure.py` → JPGs + PDF) |
| `tests/` | Self-checks: effects, audio DSP, GUI end-to-end, auto music mode, CLI |

`m500ctl.py --about` (and the app's **Help / About**) prints a one-line memo for every file.

```bash
~/m500venv/bin/python tests/test_effects.py      # effect waveforms (headless)
~/m500venv/bin/python tests/test_audio.py        # plays a tone, captures it back
~/m500venv/bin/python tests/test_app_audio.py    # full GUI (needs a display)
~/m500venv/bin/python tests/test_auto_music.py   # auto music mode, previews, tray
~/m500venv/bin/python tests/test_presets.py      # presets + special-key bindings
~/m500venv/bin/python tests/test_cli.py          # m500ctl flags + engine parity
```

The audio tests play a generated tone into an isolated null sink and record the exact brightness
values the app would send to the keyboard, so the whole path is verified without anyone watching
the keys. Tests use a temp settings file and never touch your config.

## Notes

Protocol is based on the myryk OpenRGB `apexM500` branch: device `1038:1607`, vendor interface
(usage page `0xFFC0`), 33-byte output reports — `0x07` speed, `0x05` brightness, `0x09` commit.
Only the **Save to keyboard** button commits to NVRAM, and it warns first: committing writes the
board's whole onboard profile, which can overwrite custom key bindings stored on the keyboard.

## License

MIT — see [LICENSE](LICENSE).
