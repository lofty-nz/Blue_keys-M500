#!/usr/bin/env python3
"""
m500ctl.py — headless command-line control of the SteelSeries Apex M500 backlight.

Same engine as the GUI (m500core.py), so every effect, the 1–100 speed scale and
the brightness floor behave identically — this is just the no-window way in, for
scripts, login items and terminals.

    m500ctl.py --list                        # effects + what the flags mean
    m500ctl.py --effect pulse                # animate until Ctrl-C
    m500ctl.py --effect ramp --speed 70 --floor 15
    m500ctl.py --brightness 70               # solid at 70, sets and exits
    m500ctl.py --effect audio --gain 12      # backlight follows desktop sound
    m500ctl.py --effect reactive --fade 60   # flares as you type
    m500ctl.py --morse "HELLO WORLD"
    m500ctl.py --watch --mod scrolllock      # live: hold mod + arrows
    m500ctl.py --brightness 100 --save       # persist to the keyboard's NVRAM

Animated effects write frames without committing, so they're volatile and don't
wear the onboard flash; only --save commits (and see the warning it prints).

Needs hidraw access (udev rule) and, for --watch / reactive, /dev/input access:
    sudo usermod -aG input "$USER"      # then re-login
"""

import argparse
import queue
import sys
import threading
import time

import m500core as core
from m500core import (APP_NAME, APP_VERSION, BRIGHT_MAX, CYCLE, FILE_MEMO,
                      SPEED_MAX, SPEED_MIN, effect_kind)

EFFECTS = CYCLE + ["morse"]
STATIC  = {"solid"}                 # set-once, no animation loop needed
MODS    = {"rctrl": 97, "ralt": 100, "scrolllock": 70, "menu": 127, "capslock": 58}
ARROWS  = {"left": 105, "right": 106, "up": 103, "down": 108}
SPEED_STEP, BRIGHT_STEP = 5, 10     # per keypress under --watch (matches the GUI)


def die(msg, code=1):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def describe(state):
    with state.lock:
        bits = [f"effect={state.effect} ({effect_kind(state.effect)})",
                f"brightness={state.level}"]
        if state.floor:
            bits.append(f"min={state.floor}")
        if state.effect not in STATIC:
            bits.append(f"speed={state.speed}")
        if state.effect == "reactive":
            bits.append(f"fade={state.react_fade}")
        if state.effect == "audio":
            bits.append(f"gain={state.audio_gain}")
    return "  ".join(bits)


def open_device():
    try:
        return core.Device()
    except Exception as e:
        die(f"{e}\nPlugged in? udev rule installed and keyboard replugged?")


def key_events(state):
    """Yield (code, value) from every keyboard node; die with a useful message
    if /dev/input isn't readable."""
    q, stop = queue.Queue(), threading.Event()
    files, names, errs = [], {}, []
    for path in core.find_kbd_events():
        try:
            f = open(path, "rb", buffering=0)
            files.append(f)
            names[f] = path
        except OSError as e:
            errs.append(f"{path}: {e}")
    if not files:
        die("could not read any keyboard node: " + ("; ".join(errs) or "none found") +
            "\nAdd yourself to the 'input' group (sudo usermod -aG input $USER), "
            "then re-login.")
    threading.Thread(target=core.kb_reader, args=(files, names, q, stop),
                     daemon=True).start()
    try:
        while not state.stop:
            try:
                item = q.get(timeout=0.2)
            except queue.Empty:
                continue
            yield item[0], item[1]
    finally:
        stop.set()


def input_loop(state, mod_name, switching):
    """Reactive pumping and (with --watch) live effect/speed/brightness control."""
    mod = MODS[mod_name]
    if switching:
        print(f"live: hold {mod_name.upper()} + arrows — Left/Right effect, "
              f"Up/Down speed, +Shift brightness. Ctrl-C restores and exits.")
    else:
        print("reactive: type anything. Ctrl-C restores and exits.")
    held = False
    for code, value in key_events(state):
        # Any keypress pumps reactive / the keystroke overlay to its peak.
        if value == 1:
            with state.lock:
                if state.effect == "reactive" or state.overlay:
                    state.energy = float(state.react_max)
        if not switching:
            continue
        if code == mod:
            held = value != 0
            continue
        if not held or value not in (1, 2):
            continue
        changed = False
        with state.lock:
            if code == ARROWS["right"] and value == 1:
                state.effect = CYCLE[(CYCLE.index(state.effect) + 1) % len(CYCLE)] \
                    if state.effect in CYCLE else CYCLE[0]
                changed = True
            elif code == ARROWS["left"] and value == 1:
                state.effect = CYCLE[(CYCLE.index(state.effect) - 1) % len(CYCLE)] \
                    if state.effect in CYCLE else CYCLE[0]
                changed = True
            elif code == ARROWS["up"]:
                state.speed = min(SPEED_MAX, state.speed + SPEED_STEP); changed = True
            elif code == ARROWS["down"]:
                state.speed = max(SPEED_MIN, state.speed - SPEED_STEP); changed = True
            if changed:
                state.bump()
        if changed:
            print("  " + describe(state))


def print_list():
    print(f"{APP_NAME} v{APP_VERSION} — effects (HW = held by the keyboard, "
          f"SW = animated by this tool):")
    for eff in EFFECTS:
        print(f"  {eff:<10} {effect_kind(eff)}")
    print(f"\nspeed     {SPEED_MIN} (slow) .. {SPEED_MAX} (fast)")
    print( "brightness/floor  0..100 — the light never dips below --floor")
    print( "reactive  --fade 1 (slow, ~3.6s) .. 100 (fast, ~0.6s)")
    print( "audio     needs 'parec'; --gain scales quiet sound up")
    print( "live      --watch: hold the modifier + Left/Right (effect), Up/Down (speed)")


def print_about():
    print(f"{APP_NAME} v{APP_VERSION}\n")
    for name, what in FILE_MEMO:
        print(f"{name}\n    {what}")


def main():
    ap = argparse.ArgumentParser(
        description=f"{APP_NAME} v{APP_VERSION} — headless backlight control",
        epilog="Run m500ctl.py --list for the effect table, or use the GUI "
               "(run-gui.sh) for sliders and live previews.")
    ap.add_argument("--effect", choices=EFFECTS, help="effect to run")
    ap.add_argument("--brightness", type=int, metavar="0-100",
                    help="peak brightness (default 100)")
    ap.add_argument("--floor", type=int, default=0, metavar="0-100",
                    help="minimum brightness the light never dips below")
    ap.add_argument("--speed", type=int, default=25, metavar="1-100",
                    help="animation speed, 1 slow .. 100 fast (default 25)")
    ap.add_argument("--fade", type=int, default=25, metavar="1-100",
                    help="reactive/overlay fade-out speed (default 25)")
    ap.add_argument("--gain", type=int, default=8, metavar="1-40",
                    help="audio mode: gain applied to captured loudness (default 8)")
    ap.add_argument("--keystroke-max", action="store_true",
                    help="overlay: every keypress also flares the effect to max")
    ap.add_argument("--morse", metavar="TEXT", help="blink TEXT in Morse, looping")
    ap.add_argument("--watch", action="store_true",
                    help="live control: hold the modifier + arrows")
    ap.add_argument("--mod", choices=sorted(MODS), default="rctrl",
                    help="modifier key for --watch (default rctrl)")
    ap.add_argument("--restore", action="store_true", help="steady @ 100 and exit")
    ap.add_argument("--save", action="store_true",
                    help="commit the current look to the keyboard's NVRAM")
    ap.add_argument("--preset", metavar="NAME",
                    help="start from a preset saved in the GUI (other flags override it)")
    ap.add_argument("--list", action="store_true", help="list effects and exit")
    ap.add_argument("--list-presets", action="store_true",
                    help="list the presets saved in the GUI and exit")
    ap.add_argument("--about", action="store_true",
                    help="version and what every file in this folder does")
    ap.add_argument("--version", action="version",
                    version=f"{APP_NAME} v{APP_VERSION}")
    args = ap.parse_args()

    if args.list:
        print_list(); return
    if args.about:
        print_about(); return

    presets = core.load_config().get("presets") or []
    if args.list_presets:
        if not presets:
            print("no presets saved yet — add one with '+ Add' on the GUI's Lighting tab.")
        for p in presets:
            print(f"{p['name']:<20} effect={p.get('effect')} brightness={p.get('level')} "
                  f"min={p.get('floor')} speed={p.get('speed')}")
        return

    preset = None
    if args.preset:
        preset = core.find_preset(presets, args.preset)
        if preset is None:
            die(f"no preset named {args.preset!r}. Saved: "
                + (", ".join(p["name"] for p in presets) or "(none)"))
    # A preset supplies the base; anything you also typed on the command line wins.
    given = {a.split("=", 1)[0].lstrip("-").replace("-", "_") for a in sys.argv[1:]
             if a.startswith("--")}
    def pick(flag, value, key=None):
        key = key or flag
        if preset and flag not in given and key in preset:
            return preset[key]
        return value

    clamp = lambda v, lo, hi: max(lo, min(hi, v))
    speed = clamp(int(pick("speed", args.speed)), SPEED_MIN, SPEED_MAX)
    fade  = clamp(int(pick("fade", args.fade, "react_fade")), SPEED_MIN, SPEED_MAX)
    level = clamp(int(pick("brightness",
                           BRIGHT_MAX if args.brightness is None else args.brightness,
                           "level")), 0, BRIGHT_MAX)
    floor = clamp(int(pick("floor", args.floor)), 0, level)

    if preset and "effect" not in given and not args.morse and not args.effect:
        args.effect = preset.get("effect")
        if args.effect == "morse" and preset.get("morse_text"):
            args.morse = preset["morse_text"]

    if args.morse:
        effect = "morse"
    elif args.effect:
        effect = args.effect
    elif args.watch:
        effect = "pulse"
    elif args.brightness is not None or args.restore:
        effect = "solid"
    else:
        ap.print_usage()
        die("nothing to do — try --effect pulse, --brightness 70, --watch or --list.")

    dev = open_device()

    def restore(msg="restored: steady @ 100"):
        try:
            dev.frame(BRIGHT_MAX, seven=1)
        finally:
            dev.close()
        print(msg)

    if args.restore:
        if args.save:
            dev.frame(BRIGHT_MAX, seven=1)
            dev.commit()
            print("saved to NVRAM (see the warning in --list)")
        restore()
        return

    state = core.State()
    state.effect, state.speed, state.level = effect, speed, level
    state.floor, state.react_fade = floor, fade
    state.morse_text = args.morse or ""
    state.overlay = bool(args.keystroke_max) or bool(preset and preset.get("overlay")
                                                     and "keystroke_max" not in given)
    state.audio_gain = clamp(int(pick("gain", args.gain, "audio_gain")), 1, 40)
    if preset:
        for f in ("react_max", "audio_smooth", "audio_hp", "audio_lp"):
            if f in preset:
                setattr(state, f, preset[f])

    audio = None
    if effect == "audio":
        audio = core.AudioEngine(state)
        audio.start()
        time.sleep(0.3)                        # let capture come up before reporting
        with state.lock:
            err = state.audio_err
        if err:
            dev.close()
            die(err)

    needs_keys = args.watch or effect == "reactive" or state.overlay

    # Static one-shot: set it, optionally persist it, and get out of the way.
    if effect in STATIC and not needs_keys:
        dev.frame(max(floor, level), seven=1)
        print("set: " + describe(state))
        if args.save:
            dev.commit()
            print("saved to NVRAM — note this commits the keyboard's whole onboard "
                  "profile, which can overwrite custom key bindings stored on it.")
        dev.close()
        return

    if args.save:
        # The board can only persist a static look, so committing mid-animation
        # would store whatever frame happened to be live. Say so rather than lie.
        print("note: --save only applies to a static look (--brightness / --restore); "
              "ignoring it for an animated effect.")
    print(("start: " if needs_keys else "running: ") + describe(state) +
          "   (Ctrl-C to stop)")
    anim = threading.Thread(target=core.animate, args=(dev, state), daemon=True)
    anim.start()
    try:
        if needs_keys:
            input_loop(state, args.mod, switching=args.watch)
        else:
            while anim.is_alive():
                anim.join(timeout=0.3)
    except KeyboardInterrupt:
        print()
    finally:
        state.stop = True
        if audio is not None:
            audio.stop()
        anim.join(timeout=1.0)
        restore()


if __name__ == "__main__":
    main()
