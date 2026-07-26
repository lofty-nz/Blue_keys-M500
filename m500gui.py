#!/usr/bin/env python3
"""
m500gui.py — GUI controller for the SteelSeries Apex M500 blue backlight.

The window: effect list with live waveform previews, brightness/floor/speed,
reactive typing, desktop-audio and auto music modes, a LEARN panel that binds
your keyboard's special-key layer, and a system-tray mode.

(The special key itself is invisible to Linux — it only changes what the other
keys report — so Learn binds the resulting codes rather than the special key.)

The engine behind all of it lives in m500core.py, shared with m500ctl.py.

Deps: hidapi (pip `hid`) + Tk (`sudo apt install python3-tk`); pystray + pillow
for the tray; `parec` (pulseaudio-utils) for the audio modes.

Run (needs hidraw + /dev/input access):
    ~/m500venv/bin/python m500gui.py [--tray]
If you hit permission errors, add yourself to the input group and make sure the
udev rule is active, then re-login (avoids running the GUI as root):
    sudo usermod -aG input $USER
"""

import json
import os
import queue
import subprocess
import sys
import threading
import time
import webbrowser

import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext, simpledialog

import m500core as core
from m500core import (
    APP_NAME, APP_VERSION, ABOUT_BLURB, FILE_MEMO,
    AUDIO_RATE, BRIGHT_MAX, CYCLE, KEY_NAMES, SPEED_MIN, SPEED_MAX,
    WAVE_H, WAVE_SECS, WAVE_W,
    AudioEngine, Device, State,
    animate, effect_kind, find_kbd_events, kb_reader, load_config, wave_samples,
)

# Optional system-tray support (pip install pystray pillow). Degrades gracefully.
try:
    import pystray
    from PIL import Image, ImageDraw
    TRAY_OK = True
except Exception:
    TRAY_OK = False


# ---------------------------------------------------------------- GUI
ACTIONS = [("prev", "◀ Prev effect"), ("next", "Next effect ▶"),
           ("faster", "▲ Faster"), ("slower", "▼ Slower"),
           ("bright_up", "☀ Brightness up"), ("bright_down", "☼ Brightness down")]
AUTO_POLL_MS = 250 # how often auto music mode checks the captured loudness
BRIGHT_STEP = 10   # global brightness increment per keyboard press
SPEED_STEP  = 5    # speed increment per keyboard faster/slower press (1..100 scale)

# The M500's special-key (media) layer. Each slot is learned like any other
# chord, then pointed at whatever you want it to do.
SPECIAL_KEYS = [("skip_back",  "⏮ Skip back"),
                ("play_pause", "⏯ Play / pause"),
                ("skip_fwd",   "⏭ Skip forward"),
                ("mute",       "🔇 Mute"),
                ("vol_up",     "🔊 Volume up"),
                ("vol_down",   "🔉 Volume down")]
# What a learned key can be pointed at: nothing, a lighting action, a preset
# (added at runtime) or a media command.
ACTION_NONE  = "(nothing)"
LIGHT_ACTIONS = [("act:" + a, "Lighting: " + t.strip()) for a, t in ACTIONS]
PRESET_PREFIX = "Preset: "


def _tray_image():
    """A small keyboard-ish icon for the system tray."""
    img = Image.new("RGB", (64, 64), (18, 18, 28))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([6, 18, 58, 46], radius=6, outline=(80, 150, 255), width=3)
    d.rectangle([14, 26, 50, 32], fill=(80, 150, 255))
    d.rectangle([22, 36, 42, 40], fill=(80, 150, 255))
    return img

class App:
    def __init__(self, root, dev, start_hidden=False):
        self.root = root
        self.dev = dev
        self.state = State()
        self.bindings = {}                 # action -> chord (sorted list of keycodes)
        self.learn_action = None           # action currently being learned
        self.learn_chord = set()           # largest simultaneously-held set this window
        self.held = set()                  # keycodes currently pressed (for chord match)
        self.tray = None                   # pystray Icon when minimized to tray
        self.audio = AudioEngine(self.state)   # desktop-audio capture engine
        self.presets = []                  # [{name, effect, level, …}] saved looks
        # slot -> {"chord": [codes], "action": id}; the media/special-key layer
        self.special = {slot: {"chord": [], "action": ""} for slot, _ in SPECIAL_KEYS}
        # Auto music mode bookkeeping
        self._auto_engaged = False         # True while *we* forced the audio effect
        self._auto_prev = None             # effect to restore once it goes quiet
        self._auto_applying = False        # guard: our own switch isn't a user choice
        self._quiet_since = None           # monotonic time the sound dropped away

        root.title(f"{APP_NAME} — v{APP_VERSION}")
        root.protocol("WM_DELETE_WINDOW", self.on_quit)
        self._wave_job = None                  # pending preview redraw (debounce)
        self.effect_var = tk.StringVar(value=self.state.effect)
        self.combine_vars = {}                 # effect -> '+ keystroke → max' var
        self.wave_canvases = {}                # effect -> preview strip
        self._build_ui()

        # evdev: open all keyboard nodes up front so permission errors show now.
        self.kb_queue = queue.Queue()
        self.kb_stop = threading.Event()
        self.kb_files = []
        self.kb_names = {}                 # file object -> short node label
        errs = []
        nodes = find_kbd_events()
        for path in nodes:
            try:
                f = open(path, "rb", buffering=0)
                self.kb_files.append(f)
                self.kb_names[f] = os.path.basename(path)
            except OSError as e:
                errs.append(f"{os.path.basename(path)}: {e}")
        self.kb_ok = bool(self.kb_files)
        if self.kb_ok:
            threading.Thread(target=kb_reader,
                             args=(self.kb_files, self.kb_names, self.kb_queue, self.kb_stop),
                             daemon=True).start()
        else:
            print("keyboard input unavailable:", "; ".join(errs) or "no node found",
                  file=sys.stderr)

        # animator thread
        self.anim = threading.Thread(target=animate, args=(self.dev, self.state), daemon=True)
        self.anim.start()

        # restore saved settings from the last session
        self.apply_settings(load_config())

        if not self.kb_ok:
            self.set_status("no keyboard access — Learn/reactive disabled. "
                            "Add user to 'input' group (or newgrp input) & re-launch.")
        else:
            self.refresh_status()
        self._poll_job = self.root.after(30, self.poll_keys)
        self._auto_job = self.root.after(AUTO_POLL_MS, self.poll_auto_music)
        self.root.after(0, self._fit_window)
        self.schedule_waves()

        # Start hidden when asked for on the command line (--tray) or in settings.
        if start_hidden or (self.start_tray_var.get() and TRAY_OK):
            self.root.after(250, self.hide_to_tray)

    # ---------------------------------------------------------------- layout
    # The window is a notebook (Lighting / Sound / Keyboard / Startup & tray)
    # over a button bar and the status line, so every panel fits on screen
    # instead of one tall column you have to scroll.
    def _build_ui(self):
        # Pack the status line and buttons FIRST: with pack(), whatever is packed
        # earlier keeps its space when the window is short, and those two must
        # never be the things that get squeezed.
        self.status = ttk.Label(self.root, text="", relief="sunken", anchor="w")
        self.status.pack(side="bottom", fill="x")
        self._build_buttonbar(self.root).pack(side="bottom", fill="x", padx=6, pady=4)
        outer = ttk.Frame(self.root)
        outer.pack(side="top", fill="both", expand=True)

        nb = ttk.Notebook(outer)
        nb.pack(fill="both", expand=True, padx=6, pady=(6, 0))
        self.nb = nb
        nb.add(self._tab_lighting(nb), text="  Lighting  ")
        nb.add(self._tab_sound(nb), text="  Sound  ")
        nb.add(self._tab_keyboard(nb), text="  Keyboard  ")
        nb.add(self._tab_startup(nb), text="  Startup & tray  ")

    def _slider(self, parent, row, label, frm, to, cmd, value, res=1, width=240):
        """Label + horizontal scale on consecutive grid rows. Returns the scale."""
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=8)
        s = tk.Scale(parent, from_=frm, to=to, orient="horizontal", length=width,
                     resolution=res, command=cmd)
        s.set(value)
        s.grid(row=row + 1, column=0, padx=8, pady=(0, 2))
        return s

    def _tab_lighting(self, parent):
        """Effect list with live waveform previews, plus the shaping sliders."""
        tab = ttk.Frame(parent)
        pad = {"padx": 8, "pady": 4}

        ef = ttk.LabelFrame(tab, text="Effect")
        ef.grid(row=0, column=0, sticky="nw", **pad)
        self.effects_collapsed = False
        self.effects_toggle = ttk.Button(ef, style="Toolbutton", command=self.toggle_effects)
        self.effects_toggle.grid(row=0, column=0, sticky="ew", padx=4, pady=2)
        inner = ttk.Frame(ef)
        inner.grid(row=1, column=0, sticky="ew")
        self.effects_inner = inner

        options = CYCLE + ["morse"]
        for i, eff in enumerate(options):
            ttk.Radiobutton(inner, text=eff, value=eff, variable=self.effect_var,
                            command=self.on_effect, width=10)\
                .grid(row=i, column=0, sticky="w", padx=6, pady=1)
            ttk.Label(inner, text=effect_kind(eff), width=3,
                      foreground=("#c07000" if effect_kind(eff) == "HW" else "#2a7f2a"))\
                .grid(row=i, column=1, sticky="w", padx=(0, 6), pady=1)
            # Preview strip: brightness (y) over WAVE_SECS seconds (x), redrawn
            # whenever a slider that shapes the waveform moves.
            wc = tk.Canvas(inner, width=WAVE_W, height=WAVE_H, highlightthickness=1,
                           highlightbackground="#3a3a4a", background="#12121c")
            wc.grid(row=i, column=2, sticky="w", padx=(0, 8), pady=1)
            self.wave_canvases[eff] = wc
            cv = tk.BooleanVar(value=False)
            self.combine_vars[eff] = cv
            ttk.Checkbutton(inner, text="+ keystroke → max", variable=cv,
                            command=self.on_effect)\
                .grid(row=i, column=3, sticky="w", padx=6, pady=1)
        self.morse_entry = ttk.Entry(inner, width=16)
        self.morse_entry.insert(0, "SUPER COOL")
        self.morse_entry.grid(row=options.index("morse"), column=4, padx=6)
        self.morse_entry.bind("<KeyRelease>", lambda _e: self.schedule_waves())
        ttk.Label(inner, text=f"strips show brightness over {WAVE_SECS:.0f}s "
                              f"at the current Speed / Brightness / Minimum")\
            .grid(row=len(options), column=0, columnspan=5, sticky="w", padx=6, pady=(2, 4))
        self._update_effects_toggle()

        right = ttk.Frame(tab)
        right.grid(row=0, column=1, sticky="nw")

        bf = ttk.LabelFrame(right, text="Global settings")
        bf.grid(row=0, column=0, sticky="new", **pad)
        self.bright = self._slider(bf, 0, "Brightness (level)", 0, 100,
                                   self.on_bright, self.state.level)
        # Minimum — the light never dips below this, so effects that dip to dark
        # (pulse, blink, reactive between keystrokes…) keep a floor glow.
        self.floor = self._slider(bf, 2, "Minimum (floor)", 0, 100,
                                  self.on_floor, self.state.floor)
        self.speed = self._slider(bf, 4, "Speed / fade (slow → fast)",
                                  SPEED_MIN, SPEED_MAX, self.on_speed, self.state.speed)

        # Reactive — for the reactive effect and any effect with '+ keystroke →
        # max' ticked. Max = the peak a keystroke pumps to; Fade = how fast it decays.
        rf = ttk.LabelFrame(right, text="Reactive (typing)")
        rf.grid(row=1, column=0, sticky="new", **pad)
        self.react_max = self._slider(rf, 0, "Max (keystroke peak)", 0, 100,
                                      self.on_react_max, self.state.react_max)
        self.react_fade = self._slider(rf, 2, "Fade speed (slow → fast)",
                                       SPEED_MIN, SPEED_MAX, self.on_react_fade,
                                       self.state.react_fade)
        ttk.Label(rf, text="Select 'reactive', or tick '+ keystroke → max'\n"
                           "beside any effect to layer it on top.",
                  justify="left").grid(row=4, column=0, sticky="w", padx=8, pady=(2, 4))

        # Presets — a named snapshot of the whole look, recallable from here, a
        # learned key or the tray menu.
        pf = ttk.LabelFrame(right, text="Presets")
        pf.grid(row=2, column=0, sticky="new", **pad)
        self.preset_list = tk.Listbox(pf, height=5, width=30, exportselection=False)
        self.preset_list.grid(row=0, column=0, columnspan=4, sticky="ew", padx=8, pady=(6, 4))
        self.preset_list.bind("<Double-Button-1>", lambda _e: self.on_preset_apply())
        ttk.Button(pf, text="+ Add", width=7, command=self.on_preset_add)\
            .grid(row=1, column=0, padx=(8, 2), pady=(0, 6))
        ttk.Button(pf, text="Apply", width=7, command=self.on_preset_apply)\
            .grid(row=1, column=1, padx=2, pady=(0, 6))
        ttk.Button(pf, text="Update", width=7, command=self.on_preset_update)\
            .grid(row=1, column=2, padx=2, pady=(0, 6))
        ttk.Button(pf, text="Delete", width=7, command=self.on_preset_delete)\
            .grid(row=1, column=3, padx=(2, 8), pady=(0, 6))
        ttk.Label(pf, justify="left", text=(
            "+ Add saves the current look; double-click to apply.\n"
            "Presets can be bound to a special key (Keyboard tab)."))\
            .grid(row=2, column=0, columnspan=4, sticky="w", padx=8, pady=(0, 6))
        return tab

    def _tab_sound(self, parent):
        """Desktop-audio effect settings and the auto music switch."""
        tab = ttk.Frame(parent)
        pad = {"padx": 8, "pady": 4}

        af = ttk.LabelFrame(tab, text="Audio effect (desktop sound → light)")
        af.grid(row=0, column=0, sticky="nw", **pad)
        self.audio_gain = self._slider(af, 0, "Gain (quiet sound → brighter)", 1, 40,
                                       self.on_audio_gain, self.state.audio_gain)
        self.audio_smooth = self._slider(af, 2, "Smoothing (snappy → smooth)", 1, 100,
                                         self.on_audio_smooth, self.state.audio_smooth)
        # High-pass: raise to ignore bass/rumble (0 = off). Low-pass: lower to
        # respond only to bass (max = off). Together they make a band-pass.
        self.audio_hp = self._slider(af, 4, "High-pass (Hz, 0 = off — cuts bass)",
                                     0, 4000, self.on_audio_hp, self.state.audio_hp, res=10)
        self.audio_lp = self._slider(af, 6, "Low-pass (Hz, max = off — cuts treble)",
                                     200, AUDIO_RATE // 2, self.on_audio_lp,
                                     self.state.audio_lp, res=50)
        ttk.Label(af, text="Live level").grid(row=8, column=0, sticky="w", padx=8)
        self.audio_meter = ttk.Progressbar(af, orient="horizontal", length=240,
                                           mode="determinate", maximum=100)
        self.audio_meter.grid(row=9, column=0, padx=8, pady=(0, 6), sticky="w")

        # Auto-switch: while enabled the capture engine runs in the background even
        # on other effects, so sound starting can flip us to 'audio' and silence can
        # flip us back to whatever was selected before.
        gf = ttk.LabelFrame(tab, text="Auto music mode")
        gf.grid(row=0, column=1, sticky="nw", **pad)
        self.auto_music_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(gf, text="Switch to audio when sound plays",
                        variable=self.auto_music_var, command=self.on_auto_music)\
            .grid(row=0, column=0, sticky="w", padx=8, pady=(4, 2))
        self.auto_thresh = self._slider(gf, 1, "Trigger level (raw loudness ×1000)",
                                        1, 100, self.on_auto_thresh, self.state.auto_thresh)
        self.auto_quiet = self._slider(gf, 3, "Switch back after quiet (seconds)",
                                       2, 60, self.on_auto_quiet, self.state.auto_quiet)
        self.auto_lbl = ttk.Label(gf, text="off")
        self.auto_lbl.grid(row=5, column=0, sticky="w", padx=8, pady=(2, 2))
        ttk.Label(gf, justify="left", text=(
            "Play the quietest thing you want to trigger on\n"
            "and set the level just under what's shown above.\n\n"
            "The trigger reads raw loudness, so Gain and the\n"
            "filters change how it looks, never when it switches.\n\n"
            "Choosing an effect yourself cancels the pending\n"
            "switch back."))\
            .grid(row=6, column=0, sticky="w", padx=8, pady=(0, 6))

        ttk.Label(tab, justify="left", text=(
            "Capture comes from the DEFAULT output's monitor via 'parec' — if the meter "
            "stays flat, check the sound is playing to the output you have selected."))\
            .grid(row=1, column=0, columnspan=2, sticky="w", padx=12, pady=(0, 6))
        return tab

    def _tab_keyboard(self, parent):
        """Learn key chords, and watch what the keyboard actually reports."""
        tab = ttk.Frame(parent)
        kf = ttk.LabelFrame(tab, text="Keyboard control (learn a key or chord, e.g. Ctrl+Up)")
        kf.grid(row=0, column=0, sticky="nsew", padx=8, pady=6)
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(0, weight=1)
        self.kb_enabled = tk.BooleanVar(value=False)
        ttk.Checkbutton(kf, text="Enable keyboard control", variable=self.kb_enabled)\
            .grid(row=0, column=0, columnspan=2, sticky="w", padx=8, pady=4)

        lf = ttk.LabelFrame(kf, text="Lighting shortcuts")
        lf.grid(row=1, column=0, sticky="nw", padx=4, pady=4)
        self.learn_labels, self.learn_btns, self.learn_text = {}, {}, {}
        for i, (act, txt) in enumerate(ACTIONS):
            b = ttk.Button(lf, text="Learn: " + txt, width=23,
                           command=lambda a=act: self.start_learn(a))
            b.grid(row=i, column=0, padx=4, pady=2)
            self.learn_btns[act] = b
            self.learn_text[act] = "Learn: " + txt
            lbl = ttk.Label(lf, text="(unbound)")
            lbl.grid(row=i, column=1, sticky="w", padx=6, pady=2)
            self.learn_labels[act] = lbl
        ttk.Label(lf, justify="left", text=(
            "Click Learn, then hold the whole combo (e.g. Ctrl+Up) for ~1.5s.\n"
            "The M500's special key sends nothing itself — it changes what the\n"
            "other keys report — so Learn binds the codes that actually arrive."))\
            .grid(row=len(ACTIONS), column=0, columnspan=2, sticky="w", padx=4, pady=(6, 4))

        # Special keys: learn the media layer, then choose what each one does —
        # a lighting action, one of your presets, or the media command itself.
        sf = ttk.LabelFrame(kf, text="Special keys (media layer)")
        sf.grid(row=2, column=0, sticky="nw", padx=4, pady=(0, 4))
        self.special_btns, self.special_labels, self.special_action_vars = {}, {}, {}
        self.special_boxes, self.special_text = {}, {}
        for i, (slot, txt) in enumerate(SPECIAL_KEYS):
            b = ttk.Button(sf, text="Learn: " + txt, width=23,
                           command=lambda s=slot: self.start_learn("sp:" + s))
            b.grid(row=i, column=0, padx=4, pady=2)
            self.special_btns[slot] = b
            self.special_text[slot] = "Learn: " + txt
            lbl = ttk.Label(sf, text="(unbound)", width=14)
            lbl.grid(row=i, column=1, sticky="w", padx=6, pady=2)
            self.special_labels[slot] = lbl
            var = tk.StringVar(value=ACTION_NONE)
            box = ttk.Combobox(sf, textvariable=var, width=24, state="readonly")
            box.grid(row=i, column=2, sticky="w", padx=6, pady=2)
            box.bind("<<ComboboxSelected>>", lambda _e, s=slot: self.on_special_action(s))
            self.special_action_vars[slot] = var
            self.special_boxes[slot] = box
        ttk.Label(sf, justify="left", text=(
            "Learn the key, then pick what it does. Leave an action on "
            f"'{ACTION_NONE}'\nif your desktop already handles that key — otherwise it "
            "fires twice."))\
            .grid(row=len(SPECIAL_KEYS), column=0, columnspan=3, sticky="w",
                  padx=4, pady=(6, 4))
        self.refresh_action_choices()

        mf = ttk.LabelFrame(kf, text="Keystroke monitor")
        mf.grid(row=1, column=1, rowspan=2, sticky="nsew", padx=4, pady=4)
        kf.columnconfigure(1, weight=1)
        kf.rowconfigure(2, weight=1)
        self.monitor_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(mf, text="Show keys as I press them",
                        variable=self.monitor_var, command=self.on_monitor_toggle)\
            .grid(row=0, column=0, sticky="w", padx=6, pady=2)
        ttk.Button(mf, text="Clear", command=self.clear_monitor)\
            .grid(row=0, column=1, sticky="e", padx=4, pady=2)
        self.monitor_log = scrolledtext.ScrolledText(mf, height=11, width=40,
                                                     state="disabled", wrap="none")
        self.monitor_log.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=6, pady=(0, 6))
        mf.columnconfigure(0, weight=1)
        mf.rowconfigure(1, weight=1)
        return tab

    def _tab_startup(self, parent):
        """Run-at-login and system-tray options, with the explanation next to them."""
        tab = ttk.Frame(parent)
        pad = {"padx": 8, "pady": 4}

        sf = ttk.LabelFrame(tab, text="Run at login")
        sf.grid(row=0, column=0, sticky="nw", **pad)
        ttk.Button(sf, text="Install run-at-login", command=self.on_install_autostart)\
            .grid(row=0, column=0, sticky="w", padx=8, pady=(6, 2))
        ttk.Label(sf, justify="left", text=(
            "One click: drops a .desktop entry in ~/.config/autostart/ so the\n"
            "controller starts with your session (with --tray if you've ticked\n"
            "'Start minimized in tray'). Delete that file to undo."))\
            .grid(row=1, column=0, sticky="w", padx=8, pady=(0, 8))
        ttk.Button(sf, text="Generate startup script", command=self.on_gen_startup)\
            .grid(row=2, column=0, sticky="w", padx=8, pady=(2, 2))
        ttk.Label(sf, justify="left", text=(
            "Writes m500-startup.sh next to the app: a documented launcher whose\n"
            "header covers the one-time udev + input-group setup and three ways\n"
            "to start it automatically."))\
            .grid(row=3, column=0, sticky="w", padx=8, pady=(0, 8))

        tf = ttk.LabelFrame(tab, text="System tray")
        tf.grid(row=0, column=1, sticky="nw", **pad)
        self.tray_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(tf, text="Minimize to tray (closing the window hides it)",
                        variable=self.tray_var, command=self.on_tray_toggle)\
            .grid(row=0, column=0, sticky="w", padx=8, pady=(6, 2))
        self.start_tray_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(tf, text="Start minimized in tray",
                        variable=self.start_tray_var, command=self.on_start_tray_toggle)\
            .grid(row=1, column=0, sticky="w", padx=8, pady=2)
        ttk.Label(tf, justify="left", text=(
            "Effects, auto music mode and key bindings keep running while the\n"
            "window is hidden. The tray icon's menu has Show and Quit.\n\n"
            "Needs pystray + pillow in the venv:\n"
            "    ~/m500venv/bin/pip install pystray pillow"))\
            .grid(row=2, column=0, sticky="w", padx=8, pady=(4, 8))
        if not TRAY_OK:
            ttk.Label(tf, foreground="#b04000",
                      text="Not installed right now — the tray options are unavailable.")\
                .grid(row=3, column=0, sticky="w", padx=8, pady=(0, 8))
        return tab

    def _build_buttonbar(self, parent):
        bar = ttk.Frame(parent)
        ttk.Button(bar, text="Restore (steady 100)", command=self.on_restore)\
            .pack(side="left", padx=3)
        ttk.Button(bar, text="Save to keyboard", command=self.on_save)\
            .pack(side="left", padx=3)
        ttk.Button(bar, text="Help / About", command=self.on_help)\
            .pack(side="left", padx=3)
        ttk.Button(bar, text="Quit", command=self.on_quit).pack(side="right", padx=3)
        ttk.Button(bar, text="Minimize to tray", command=self.on_minimize_tray)\
            .pack(side="right", padx=3)
        return bar

    def _fit_window(self):
        """Size the window to the LARGEST tab, capped to the screen.

        Sizing to whichever tab happens to be showing leaves the others clipped
        (and squeezes the button bar), so measure them all once at startup."""
        w = h = 0
        current = self.nb.select()
        for tab in self.nb.tabs():
            self.nb.select(tab)
            self.root.update_idletasks()
            w = max(w, self.root.winfo_reqwidth())
            h = max(h, self.root.winfo_reqheight())
        self.nb.select(current)
        self.root.update_idletasks()
        w = min(w + 4, self.root.winfo_screenwidth() - 80)
        h = min(h + 4, self.root.winfo_screenheight() - 120)
        self.root.geometry(f"{w}x{h}")
        self.root.minsize(w, h)

    # -- widget callbacks --
    def on_effect(self, *_):
        # A choice made by hand cancels an auto-switch: we won't undo the user.
        if not self._auto_applying:
            self._cancel_auto()
        eff = self.effect_var.get()
        with self.state.lock:
            self.state.effect = eff
            if eff == "morse":
                self.state.morse_text = self.morse_entry.get()
            self.state.overlay = self.combine_vars[eff].get()
            self.state.bump()
        self._sync_audio_engine()
        self._update_effects_toggle()
        self.schedule_waves()
        self.refresh_status()

    def _sync_audio_engine(self):
        """Capture while the audio effect is active — or all the time when auto
        music mode is on, since that's what watches for sound starting."""
        if self.effect_var.get() == "audio" or self.auto_music_var.get():
            self.audio.start()
        else:
            self.audio.stop()

    # -- auto music mode --
    def on_auto_music(self):
        on = bool(self.auto_music_var.get())
        with self.state.lock:
            self.state.auto_music = on
        if not on:
            self._cancel_auto()
            self.auto_lbl.config(text="off")
        self._sync_audio_engine()
        self.set_status("auto music mode " + ("ON — listening for desktop sound"
                                              if on else "OFF"))

    def on_auto_thresh(self, val):
        with self.state.lock:
            self.state.auto_thresh = int(float(val))

    def on_auto_quiet(self, val):
        with self.state.lock:
            self.state.auto_quiet = int(float(val))

    def _cancel_auto(self):
        """Forget any pending revert (user took over, or the mode was switched off)."""
        self._auto_engaged = False
        self._auto_prev = None
        self._quiet_since = None

    def _auto_set_effect(self, eff):
        """Change the effect the way the radio buttons would, but flagged as ours
        so on_effect doesn't treat it as the user taking manual control."""
        self._auto_applying = True
        try:
            self.effect_var.set(eff)
            self.on_effect()
        finally:
            self._auto_applying = False

    def poll_auto_music(self):
        """Every AUTO_POLL_MS: sound above the trigger level switches us to the
        audio effect; `quiet` seconds below it switches back to what was selected."""
        try:
            if self.auto_music_var.get():
                with self.state.lock:
                    raw, thresh = self.state.audio_raw, self.state.auto_thresh
                    quiet = self.state.auto_quiet
                lvl = raw * 1000.0
                playing = lvl >= thresh
                now = time.monotonic()
                if playing:
                    self._quiet_since = None
                    if not self._auto_engaged and self.effect_var.get() != "audio":
                        self._auto_prev = self.effect_var.get()
                        self._auto_engaged = True
                        self._auto_set_effect("audio")
                        self.set_status("auto music mode: sound detected → audio "
                                        f"(will return to '{self._auto_prev}' after "
                                        f"{quiet}s quiet)")
                elif self._auto_engaged:
                    if self._quiet_since is None:
                        self._quiet_since = now
                    elif now - self._quiet_since >= quiet:
                        prev = self._auto_prev or "pulse"
                        self._cancel_auto()
                        self._auto_set_effect(prev)
                        self.set_status(f"auto music mode: quiet for {quiet}s → back "
                                        f"to '{prev}'")
                # Live readout so the trigger level can be tuned by eye.
                if self._auto_engaged and self._quiet_since is not None:
                    left = max(0.0, quiet - (now - self._quiet_since))
                    tail = f"quiet — back to '{self._auto_prev}' in {left:0.0f}s"
                elif playing:
                    tail = "playing"
                else:
                    tail = "quiet"
                self.auto_lbl.config(text=f"level {lvl:5.1f} / trigger {thresh}  —  {tail}")
        except Exception as e:                    # a poll must never kill the loop
            print("auto music error:", repr(e), file=sys.stderr)
        self._auto_job = self.root.after(AUTO_POLL_MS, self.poll_auto_music)

    # -- waveform previews --
    def schedule_waves(self, *_):
        """Debounce redraws so dragging a slider doesn't repaint 16 strips per pixel."""
        if self._wave_job is not None:
            try:
                self.root.after_cancel(self._wave_job)
            except Exception:
                pass
        self._wave_job = self.root.after(80, self.redraw_waves)

    def redraw_waves(self):
        self._wave_job = None
        try:
            speed, level = int(self.speed.get()), int(self.bright.get())
            floor, fade = int(self.floor.get()), int(self.react_fade.get())
            rmax = int(self.react_max.get())
            morse = self.morse_entry.get()
        except Exception:
            return
        sel = self.effect_var.get()
        for eff, c in self.wave_canvases.items():
            try:
                vals = wave_samples(eff, speed, level, floor, fade, morse, rmax)
            except Exception:
                continue
            c.delete("all")
            active = (eff == sel)
            line, fill = ("#78b4ff", "#1d3357") if active else ("#4a6ea0", "#181828")
            pts = []
            for x, v in enumerate(vals):
                y = (WAVE_H - 2) - (max(0.0, min(100.0, v)) / 100.0) * (WAVE_H - 4)
                pts.append((x, y))
            poly = [0, WAVE_H]
            for x, y in pts:
                poly += [x, y]
            poly += [WAVE_W, WAVE_H]
            c.create_polygon(*poly, fill=fill, outline="")
            flat = []
            for x, y in pts:
                flat += [x, y]
            c.create_line(*flat, fill=line, width=1)
            if floor > 0:                     # dashed line marking the minimum floor
                fy = (WAVE_H - 2) - (floor / 100.0) * (WAVE_H - 4)
                c.create_line(0, fy, WAVE_W, fy, fill="#6a5a2a", dash=(2, 3))

    def on_audio_gain(self, val):
        with self.state.lock:
            self.state.audio_gain = int(float(val))

    def on_audio_smooth(self, val):
        with self.state.lock:
            self.state.audio_smooth = int(float(val))

    def on_audio_hp(self, val):
        with self.state.lock:
            self.state.audio_hp = int(float(val))

    def on_audio_lp(self, val):
        with self.state.lock:
            self.state.audio_lp = int(float(val))

    def toggle_effects(self):
        self.effects_collapsed = not self.effects_collapsed
        if self.effects_collapsed:
            self.effects_inner.grid_remove()
        else:
            self.effects_inner.grid()
        self._update_effects_toggle()

    def _update_effects_toggle(self):
        arrow = "▶" if self.effects_collapsed else "▼"
        eff = self.effect_var.get()
        self.effects_toggle.config(
            text=f"{arrow}  Effect: {eff} ({effect_kind(eff)})   "
                 f"(click to {'expand' if self.effects_collapsed else 'collapse'}; "
                 f"✓ = combine w/ keystroke→max)")

    def on_help(self):
        """Help / About: an in-app About window (version, deps, what every file in
        the folder does) with a button through to the full HTML manual."""
        here = os.path.dirname(os.path.abspath(__file__))
        win = tk.Toplevel(self.root)
        win.title("Help / About — Apex M500 Backlight Controller")
        win.transient(self.root)

        head = ttk.Frame(win)
        head.pack(fill="x", padx=10, pady=(10, 4))
        ttk.Label(head, text=f"{APP_NAME}  v{APP_VERSION}",
                  font=("TkDefaultFont", 11, "bold")).pack(anchor="w")
        ttk.Label(head, text=ABOUT_BLURB, justify="left", wraplength=620)\
            .pack(anchor="w", pady=(2, 0))

        ttk.Label(win, text="What every file in this folder does",
                  font=("TkDefaultFont", 10, "bold"))\
            .pack(anchor="w", padx=10, pady=(8, 2))
        txt = scrolledtext.ScrolledText(win, width=86, height=20, wrap="word")
        txt.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        lines = []
        for name, what in FILE_MEMO:
            mark = "" if os.path.exists(os.path.join(here, name)) else "   (missing)"
            lines.append(f"{name}{mark}\n    {what}\n")
        txt.insert("1.0", "\n".join(lines))
        txt.insert("end", "\nRuntime\n"
                          f"    python   : {sys.executable}\n"
                          f"    folder   : {here}\n"
                          f"    settings : {core.CONFIG_FILE}\n"
                          f"    device   : {self.dev.path}\n"
                          f"    tray     : {'available' if TRAY_OK else 'not installed (pystray + pillow)'}\n")
        txt.config(state="disabled")

        btns = ttk.Frame(win)
        btns.pack(fill="x", padx=10, pady=(0, 10))
        ttk.Button(btns, text="Open full manual (help.html)",
                   command=lambda: self._open_manual(here)).pack(side="left")
        ttk.Button(btns, text="Open folder",
                   command=lambda: subprocess.Popen(["xdg-open", here])).pack(side="left", padx=6)
        ttk.Button(btns, text="Close", command=win.destroy).pack(side="right")

    def _open_manual(self, here):
        path = os.path.join(here, "help.html")
        if not os.path.exists(path):
            messagebox.showinfo("Help", "help.html not found next to the application.")
            return
        webbrowser.open("file://" + path)

    def on_bright(self, val):
        with self.state.lock:
            self.state.level = int(float(val))
            self.state.bump()
        self.schedule_waves()
        self.refresh_status()

    def on_floor(self, val):
        with self.state.lock:
            self.state.floor = int(float(val))
            self.state.bump()
        self.schedule_waves()
        self.refresh_status()

    def on_react_max(self, val):
        with self.state.lock:
            self.state.react_max = int(float(val))
        self.schedule_waves()
        self.refresh_status()

    def on_react_fade(self, val):
        with self.state.lock:
            self.state.react_fade = int(float(val))
            self.state.bump()
        self.schedule_waves()
        self.refresh_status()

    def on_speed(self, val):
        with self.state.lock:
            self.state.speed = int(float(val))
            self.state.bump()
        self.schedule_waves()
        self.refresh_status()

    def on_restore(self):
        self._cancel_auto()
        self.effect_var.set("solid")
        self.bright.set(100)
        with self.state.lock:
            self.state.effect = "solid"; self.state.level = 100; self.state.bump()
        self._sync_audio_engine()
        self._update_effects_toggle()
        self.refresh_status()

    def on_save(self):
        # CMD_SAVE commits the keyboard's onboard profile. This app only manages
        # lighting, so committing can overwrite onboard key bindings / a special-key
        # layer with blanks. Make the risk explicit before writing NVRAM.
        if not messagebox.askyesno(
                "Save to keyboard — read this first",
                "This writes the current LIGHTING to the keyboard's onboard memory so "
                "it persists without the app.\n\n"
                "WARNING: it commits the keyboard's whole onboard profile. If you rely on "
                "a special-key layer or custom key bindings stored on the keyboard, this "
                "can overwrite them (they are NOT re-applied by this app).\n\n"
                "Continue only if you don't use onboard key remapping.\n\nSave now?",
                default="no", icon="warning"):
            self.set_status("save cancelled")
            return
        with self.state.lock:
            self.state.save_req = True
        self.set_status("saved current lighting to keyboard NVRAM")

    # -- startup / autostart --
    def _paths(self):
        here = os.path.dirname(os.path.abspath(__file__))
        return {
            "dir":    here,
            "py":     sys.executable,                       # the venv python we run under
            "gui":    os.path.abspath(__file__),
            "script": os.path.join(here, "m500-startup.sh"),
            "desktop": os.path.join(here, "m500-backlight.desktop"),
        }

    def _write_startup_script(self):
        p = self._paths()
        content = f'''#!/usr/bin/env bash
# =============================================================================
#  SteelSeries Apex M500 backlight — startup launcher   (auto-generated)
#
#  WHAT IT DOES
#    Launches the backlight controller GUI using the correct Python venv and the
#    'input' group (needed for keyboard Learn / reactive modes).
#
#  ONE-TIME SETUP  (do these once so it runs without sudo at every boot)
#    1) Device access (udev rule):
#         echo 'KERNEL=="hidraw*", SUBSYSTEM=="hidraw", ATTRS{{idVendor}}=="1038", ATTRS{{idProduct}}=="1607", MODE="0660", GROUP="input", TAG+="uaccess"' | sudo tee /etc/udev/rules.d/99-steelseries-m500.rules
#         sudo udevadm control --reload-rules && sudo udevadm trigger --subsystem-match=hidraw
#    2) Keyboard access (input group):
#         sudo usermod -aG input "$USER"
#    3) Reboot once (makes the group permanent everywhere), then replug the keyboard.
#
#  MAKE IT RUN AT STARTUP — pick ONE:
#    A) Mint/Cinnamon GUI:  Menu > Startup Applications > Add > Custom command:
#            bash "{p['script']}"
#    B) XDG autostart: use the "Install run-at-login" button in the app (it copies
#       {os.path.basename(p['desktop'])} into ~/.config/autostart/), or do it manually:
#            cp "{p['desktop']}" ~/.config/autostart/
#    C) systemd user service: see the commented unit at the bottom of this file.
#
#  HEADLESS ALTERNATIVE (a fixed effect, no window): replace the launch line below
#  with e.g.:   exec "{p['py']}" "{p['dir']}/m500ctl.py" --effect pulse
# =============================================================================

VENV_PY="{p['py']}"
GUI="{p['gui']}"

# Run with the 'input' group active so /dev/input is readable.
# Pass --tray (or tick "Start minimized in tray" in the app) to start hidden.
if id -nG | tr ' ' '\\n' | grep -qx input; then
    exec "$VENV_PY" "$GUI" "$@"
else
    exec sg input -c "'$VENV_PY' '$GUI' $*"
fi

# --- Optional: systemd user service (startup method C) -----------------------
# Save the block below as ~/.config/systemd/user/m500-backlight.service, then:
#     systemctl --user enable --now m500-backlight.service
# (GUI apps need a graphical session; XDG autostart/Startup Applications is more
#  reliable for the window. Use systemd mainly for the headless effect variant.)
#
#   [Unit]
#   Description=SteelSeries Apex M500 backlight controller
#   After=graphical-session.target
#
#   [Service]
#   ExecStart=/usr/bin/bash "{p['script']}"
#   Restart=on-failure
#
#   [Install]
#   WantedBy=default.target
'''
        with open(p["script"], "w") as f:
            f.write(content)
        os.chmod(p["script"], 0o755)
        return p

    def on_gen_startup(self):
        try:
            p = self._write_startup_script()
        except OSError as e:
            messagebox.showerror("Could not write script", str(e))
            return
        messagebox.showinfo(
            "Startup script generated",
            f"Wrote:\n{p['script']}\n\n"
            f"Open it — the header explains the one-time setup and three ways to run\n"
            f"it at login. Quickest: click 'Install run-at-login', or add this in\n"
            f"Startup Applications as a custom command:\n\n    bash \"{p['script']}\"")
        self.set_status(f"generated {os.path.basename(p['script'])}")

    def on_install_autostart(self):
        try:
            p = self._write_startup_script()
            # Honour "Start minimized in tray" at login too, not just on manual runs.
            tray_arg = " --tray" if self.start_tray_var.get() else ""
            desktop = (
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=Apex M500 Backlight\n"
                "Comment=SteelSeries Apex M500 backlight controller\n"
                f"Exec=bash \"{p['script']}\"{tray_arg}\n"
                "Icon=input-keyboard\n"
                "Terminal=false\n"
                "X-GNOME-Autostart-enabled=true\n"
                "Categories=Utility;\n"
            )
            with open(p["desktop"], "w") as f:
                f.write(desktop)
            autostart_dir = os.path.join(os.path.expanduser("~"), ".config", "autostart")
            os.makedirs(autostart_dir, exist_ok=True)
            dst = os.path.join(autostart_dir, "m500-backlight.desktop")
            with open(dst, "w") as f:
                f.write(desktop)
        except OSError as e:
            messagebox.showerror("Could not install autostart", str(e))
            return
        messagebox.showinfo(
            "Run-at-login installed",
            f"Installed autostart entry:\n{dst}\n\n"
            f"It will launch this controller when you log in.\n"
            f"To disable: delete that file, or untick it in Startup Applications.\n\n"
            f"(Finish the one-time udev + input-group setup first — see the header of\n"
            f"{p['script']} — or it won't have device/keyboard access at boot.)")
        self.set_status(f"installed autostart -> {dst}")

    # -- persistence --
    def save_settings(self):
        s = {
            # If auto music mode currently holds us on 'audio', remember what the
            # user actually chose so a restart doesn't inherit the temporary switch.
            "effect": self._auto_prev if self._auto_engaged else self.effect_var.get(),
            "level": int(self.bright.get()),
            "floor": int(self.floor.get()),
            "react_max": int(self.react_max.get()),
            "react_fade": int(self.react_fade.get()),
            "speed": int(self.speed.get()),
            "audio_gain": int(self.audio_gain.get()),
            "audio_smooth": int(self.audio_smooth.get()),
            "audio_hp": int(self.audio_hp.get()),
            "audio_lp": int(self.audio_lp.get()),
            "combine": {e: bool(v.get()) for e, v in self.combine_vars.items()},
            "bindings": {a: [int(x) for x in c] for a, c in self.bindings.items()},
            "presets": self.presets,
            "special": {slot: {"chord": [int(x) for x in b["chord"]],
                               "action": b["action"]}
                        for slot, b in self.special.items()},
            "kb_enabled": bool(self.kb_enabled.get()),
            "tray": bool(self.tray_var.get()),
            "start_tray": bool(self.start_tray_var.get()),
            "auto_music": bool(self.auto_music_var.get()),
            "auto_thresh": int(self.auto_thresh.get()),
            "auto_quiet": int(self.auto_quiet.get()),
            "morse": self.morse_entry.get(),
            "effects_collapsed": bool(self.effects_collapsed),
        }
        try:
            os.makedirs(os.path.dirname(core.CONFIG_FILE), exist_ok=True)
            with open(core.CONFIG_FILE, "w") as f:
                json.dump(s, f, indent=2)
        except OSError as e:
            print("settings save error:", e, file=sys.stderr)

    def apply_settings(self, s):
        if not s:
            return
        try:
            if "level" in s:
                self.bright.set(int(s["level"]))
            if "floor" in s:
                self.floor.set(int(s["floor"]))
            if "react_max" in s:
                self.react_max.set(int(s["react_max"]))
            if "react_fade" in s:
                self.react_fade.set(int(s["react_fade"]))
            if "speed" in s:
                self.speed.set(int(s["speed"]))
            if "audio_gain" in s:
                self.audio_gain.set(int(s["audio_gain"]))
            if "audio_smooth" in s:
                self.audio_smooth.set(int(s["audio_smooth"]))
            if "audio_hp" in s:
                self.audio_hp.set(int(s["audio_hp"]))
            if "audio_lp" in s:
                self.audio_lp.set(int(s["audio_lp"]))
            if "auto_thresh" in s:
                self.auto_thresh.set(int(s["auto_thresh"]))
            if "auto_quiet" in s:
                self.auto_quiet.set(int(s["auto_quiet"]))
            if "auto_music" in s:
                self.auto_music_var.set(bool(s["auto_music"]))
            if "morse" in s:
                self.morse_entry.delete(0, "end"); self.morse_entry.insert(0, s["morse"])
            for eff, val in (s.get("combine") or {}).items():
                if eff in self.combine_vars:
                    self.combine_vars[eff].set(bool(val))
            if s.get("effect") in (CYCLE + ["morse"]):
                self.effect_var.set(s["effect"])
            # bindings: new format is a chord (list of codes); tolerate the old
            # single-int format from earlier versions.
            self.bindings = {}
            for a, c in (s.get("bindings") or {}).items():
                chord = [int(x) for x in c] if isinstance(c, (list, tuple)) else [int(c)]
                self.bindings[a] = sorted(chord)
            for a, c in self.bindings.items():
                if a in self.learn_labels:
                    self.learn_labels[a].config(text=self._chord_label(c))
            # saved looks + the special-key layer
            self.presets = [p for p in (s.get("presets") or []) if p.get("name")]
            for slot, b in (s.get("special") or {}).items():
                if slot in self.special:
                    chord = b.get("chord") or []
                    self.special[slot] = {"chord": sorted(int(x) for x in chord),
                                          "action": b.get("action") or ""}
            self.refresh_presets()
            self.sync_special_widgets()
            if "kb_enabled" in s:
                self.kb_enabled.set(bool(s["kb_enabled"]))
            if s.get("tray") and TRAY_OK:
                self.tray_var.set(True)
                self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
            if s.get("start_tray") and TRAY_OK:
                self.start_tray_var.set(True)
            if s.get("effects_collapsed"):
                self.toggle_effects()             # start collapsed
        except Exception as e:
            print("settings load error:", e, file=sys.stderr)
        # push restored values into the engine
        with self.state.lock:
            self.state.effect = self.effect_var.get()
            self.state.level = int(self.bright.get())
            self.state.floor = int(self.floor.get())
            self.state.react_max = int(self.react_max.get())
            self.state.react_fade = int(self.react_fade.get())
            self.state.speed = int(self.speed.get())
            self.state.morse_text = self.morse_entry.get()
            self.state.overlay = self.combine_vars[self.state.effect].get()
            self.state.audio_gain = int(self.audio_gain.get())
            self.state.audio_smooth = int(self.audio_smooth.get())
            self.state.audio_hp = int(self.audio_hp.get())
            self.state.audio_lp = int(self.audio_lp.get())
            self.state.auto_music = bool(self.auto_music_var.get())
            self.state.auto_thresh = int(self.auto_thresh.get())
            self.state.auto_quiet = int(self.auto_quiet.get())
            self.state.bump()
        self._sync_audio_engine()
        self._update_effects_toggle()
        self.schedule_waves()
        self.refresh_status()

    def on_quit(self):
        self.save_settings()
        # Stop the repeating timers before the window goes away, so Tk doesn't
        # fire a callback into a destroyed interpreter.
        for job in (getattr(self, "_poll_job", None), getattr(self, "_auto_job", None),
                    getattr(self, "_wave_job", None)):
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
        self._poll_job = self._auto_job = self._wave_job = None
        self.state.stop = True
        self.kb_stop.set()
        self.audio.stop()
        self._stop_tray()
        try:
            self.anim.join(timeout=1.0)
            self.dev.frame(BRIGHT_MAX, seven=1)   # leave it on a sane default
        finally:
            self.dev.close()
        self.root.destroy()

    # -- system tray --
    def _tray_missing(self):
        messagebox.showinfo(
            "Tray needs a package",
            "System-tray support needs pystray + pillow.\nInstall into the venv:\n\n"
            "    ~/m500venv/bin/pip install pystray pillow\n\nthen restart the app.")

    def on_minimize_tray(self):
        """Hide the window to the tray right now (the button, not the X)."""
        if not TRAY_OK:
            self._tray_missing()
            return
        self.save_settings()
        self.hide_to_tray()

    def on_start_tray_toggle(self):
        if self.start_tray_var.get():
            if not TRAY_OK:
                self._tray_missing()
                self.start_tray_var.set(False)
                return
            # Starting hidden only makes sense with a tray icon to get back from.
            if not self.tray_var.get():
                self.tray_var.set(True)
                self.on_tray_toggle()
            self.set_status("will start minimized in the tray next launch")
        else:
            self.set_status("will start with the window shown next launch")
        self.save_settings()

    def on_tray_toggle(self):
        if self.tray_var.get():
            if not TRAY_OK:
                self._tray_missing()
                self.tray_var.set(False)
                return
            self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
            self.set_status("minimize-to-tray ON: closing the window hides it to the tray")
        else:
            self.root.protocol("WM_DELETE_WINDOW", self.on_quit)
            self._stop_tray()
            self.start_tray_var.set(False)      # nothing to un-hide from
            self.set_status("minimize-to-tray OFF")

    def hide_to_tray(self):
        self.root.withdraw()
        self._start_tray()

    def _start_tray(self):
        if self.tray is not None:
            return
        items = [pystray.MenuItem("Show",
                                  lambda *_: self.root.after(0, self._show_from_tray),
                                  default=True)]
        if self.presets:                      # apply a saved look without un-hiding
            items.append(pystray.Menu.SEPARATOR)
            for p in self.presets:
                items.append(pystray.MenuItem(
                    p["name"],
                    lambda *_a, n=p["name"]: self.root.after(0, self.on_preset_apply, n)))
            items.append(pystray.Menu.SEPARATOR)
        items.append(pystray.MenuItem("Quit", lambda *_: self.root.after(0, self.on_quit)))
        menu = pystray.Menu(*items)
        self.tray = pystray.Icon("m500", _tray_image(), "Apex M500 backlight", menu)
        threading.Thread(target=self.tray.run, daemon=True).start()

    def _show_from_tray(self):
        self._stop_tray()
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _stop_tray(self):
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                pass
            self.tray = None

    # -- presets --
    def refresh_presets(self):
        """Repaint the preset list and every dropdown that can point at one."""
        sel = self.preset_list.curselection()
        keep = self.preset_list.get(sel[0]) if sel else None
        self.preset_list.delete(0, "end")
        for p in self.presets:
            self.preset_list.insert("end", p["name"])
        if keep is not None:
            names = [p["name"] for p in self.presets]
            if keep in names:
                self.preset_list.selection_set(names.index(keep))
        self.refresh_action_choices()

    def _selected_preset(self):
        sel = self.preset_list.curselection()
        return self.presets[sel[0]] if sel else None

    def on_preset_add(self):
        """+ : save the current look under a name the user picks."""
        name = simpledialog.askstring("New preset", "Name for the current look:",
                                      parent=self.root)
        if name is None:
            return
        name = name.strip()
        if not name:
            self.set_status("preset needs a name")
            return
        if core.find_preset(self.presets, name):
            if not messagebox.askyesno("Preset exists",
                                       f"Replace the preset '{name}' with the current look?"):
                return
            self.presets = [p for p in self.presets if p["name"] != name]
        self.presets.append(core.preset_from_state(self.state, name))
        self.refresh_presets()
        self.save_settings()
        self.set_status(f"saved preset '{name}'")

    def on_preset_apply(self, name=None):
        p = core.find_preset(self.presets, name) if name else self._selected_preset()
        if p is None:
            self.set_status("pick a preset in the list first")
            return
        self._cancel_auto()                   # a preset is a deliberate choice
        core.apply_preset_to_state(self.state, p)
        self.widgets_from_state()
        self._sync_audio_engine()
        self.save_settings()
        self.set_status(f"applied preset '{p['name']}'")

    def on_preset_update(self):
        p = self._selected_preset()
        if p is None:
            self.set_status("pick a preset in the list first")
            return
        i = self.presets.index(p)
        self.presets[i] = core.preset_from_state(self.state, p["name"])
        self.save_settings()
        self.set_status(f"preset '{p['name']}' now holds the current look")

    def on_preset_delete(self):
        p = self._selected_preset()
        if p is None:
            self.set_status("pick a preset in the list first")
            return
        if not messagebox.askyesno("Delete preset", f"Delete the preset '{p['name']}'?"):
            return
        self.presets.remove(p)
        # Any special key pointing at it falls back to doing nothing.
        for slot, b in self.special.items():
            if b["action"] == "preset:" + p["name"]:
                b["action"] = ""
        self.refresh_presets()
        self.sync_special_widgets()
        self.save_settings()
        self.set_status(f"deleted preset '{p['name']}'")

    def widgets_from_state(self):
        """Push the live State back into the widgets (after applying a preset)."""
        with self.state.lock:
            s = self.state
            eff, lvl, fl, sp = s.effect, s.level, s.floor, s.speed
            rmax, rfade, ov = s.react_max, s.react_fade, s.overlay
            ag, asm, ahp, alp = s.audio_gain, s.audio_smooth, s.audio_hp, s.audio_lp
            morse = s.morse_text
        self.effect_var.set(eff)
        self.bright.set(lvl); self.floor.set(fl); self.speed.set(sp)
        self.react_max.set(rmax); self.react_fade.set(rfade)
        self.audio_gain.set(ag); self.audio_smooth.set(asm)
        self.audio_hp.set(ahp); self.audio_lp.set(alp)
        if eff in self.combine_vars:
            self.combine_vars[eff].set(bool(ov))
        self.morse_entry.delete(0, "end"); self.morse_entry.insert(0, morse or "")
        self._update_effects_toggle()
        self.schedule_waves()
        self.refresh_status()

    # -- action choices (what a learned key can do) --
    def action_choices(self):
        """(id, label) for everything a special key can be pointed at."""
        out = [("", ACTION_NONE)] + list(LIGHT_ACTIONS)
        out += [("preset:" + p["name"], PRESET_PREFIX + p["name"]) for p in self.presets]
        out += list(core.MEDIA_ACTIONS.items())
        return out

    def refresh_action_choices(self):
        choices = self.action_choices()
        labels = [lbl for _i, lbl in choices]
        self._action_label = {i: lbl for i, lbl in choices}
        self._action_id = {lbl: i for i, lbl in choices}
        for slot, box in getattr(self, "special_boxes", {}).items():
            box["values"] = labels
            cur = self.special[slot]["action"]
            self.special_action_vars[slot].set(self._action_label.get(cur, ACTION_NONE))

    def on_special_action(self, slot):
        label = self.special_action_vars[slot].get()
        self.special[slot]["action"] = self._action_id.get(label, "")
        self.save_settings()
        self.set_status(f"{dict(SPECIAL_KEYS)[slot]} → {label}")

    def sync_special_widgets(self):
        for slot, b in self.special.items():
            if slot in self.special_labels:
                self.special_labels[slot].config(text=self._chord_label(b["chord"]))
        self.refresh_action_choices()

    # -- keyboard learn / control --
    def start_learn(self, target):
        """target: a built-in action id, or 'sp:<slot>' for a special key."""
        if not self.kb_ok:
            messagebox.showwarning("No keyboard access",
                                   "Can't read /dev/input.\nAdd yourself to the 'input' "
                                   "group (sudo usermod -aG input $USER) and re-login.")
            return
        if self.learn_action is not None:
            return                          # already learning
        self.learn_action = target
        self.learn_chord = set()
        if target.startswith("sp:"):
            self.special_btns[target[3:]].config(text="press it now…")
            what = dict(SPECIAL_KEYS)[target[3:]]
        else:
            self.learn_btns[target].config(text="push & hold 1.5s…")
            what = target
        self.set_status(f"LEARNING '{what}': push & HOLD the key or combo for 1.5 seconds…")
        self.root.after(1500, self.finish_learn)

    def _chord_label(self, codes):
        return " + ".join(KEY_NAMES.get(c, f"code {c}") for c in codes) or "(unbound)"

    def _unbind_chord(self, chord, keep=None):
        """A chord drives exactly one thing — drop it from anywhere else."""
        cs = set(chord)
        for a, c in list(self.bindings.items()):
            if set(c) == cs and a != keep:
                del self.bindings[a]
                self.learn_labels[a].config(text="(unbound)")
        for slot, b in self.special.items():
            if set(b["chord"]) == cs and ("sp:" + slot) != keep:
                b["chord"] = []
                self.special_labels[slot].config(text="(unbound)")

    def finish_learn(self):
        target = self.learn_action
        if target is None:
            return
        self.learn_action = None
        is_special = target.startswith("sp:")
        slot = target[3:] if is_special else None
        if is_special:
            self.special_btns[slot].config(text=self.special_text[slot])
        else:
            self.learn_btns[target].config(text=self.learn_text[target])
        chord = sorted(self.learn_chord)
        if not chord:
            self.set_status("no keys detected — hold the key during the window, "
                            "or check keyboard permissions.")
            return
        self._unbind_chord(chord, keep=target)
        label = self._chord_label(chord)
        if is_special:
            self.special[slot]["chord"] = chord
            self.special_labels[slot].config(text=label)
            act = self._action_label.get(self.special[slot]["action"], ACTION_NONE)
            self.set_status(f"{dict(SPECIAL_KEYS)[slot]} = {label}  →  {act}"
                            + ("   (now pick what it should do)"
                               if act == ACTION_NONE else ""))
        else:
            self.bindings[target] = chord
            self.learn_labels[target].config(text=label)
            self.set_status(f"bound '{target}' -> {label}")
        self.save_settings()

    def run_action(self, action):
        """Dispatch a bound action id: lighting, preset or media."""
        if not action:
            return
        if action.startswith("act:"):
            self.do_action(action[4:])
        elif action.startswith("preset:"):
            self.on_preset_apply(action.split(":", 1)[1])
        elif action.startswith("media:"):
            ok, msg = core.media_action(action)
            self.set_status(msg if ok else "media: " + msg)

    def do_action(self, action):
        if action in ("prev", "next"):
            self._cancel_auto()          # picking an effect by hotkey is manual too
        with self.state.lock:
            if action in ("prev", "next"):
                i = CYCLE.index(self.state.effect) if self.state.effect in CYCLE else 0
                i = (i + (1 if action == "next" else -1)) % len(CYCLE)
                self.state.effect = CYCLE[i]
            elif action == "faster":
                self.state.speed = min(SPEED_MAX, self.state.speed + SPEED_STEP)
            elif action == "slower":
                self.state.speed = max(SPEED_MIN, self.state.speed - SPEED_STEP)
            elif action == "bright_up":
                self.state.level = min(BRIGHT_MAX, self.state.level + BRIGHT_STEP)
            elif action == "bright_down":
                self.state.level = max(0, self.state.level - BRIGHT_STEP)
            self.state.overlay = self.combine_vars[self.state.effect].get()
            self.state.bump()
        # reflect in widgets
        self.effect_var.set(self.state.effect)
        self.speed.set(self.state.speed)
        self.bright.set(self.state.level)
        self.schedule_waves()
        if action in ("prev", "next"):
            self._sync_audio_engine()
            self._update_effects_toggle()
        self.refresh_status()

    def poll_keys(self):
        try:
            while True:
                item = self.kb_queue.get_nowait()
                code, value = item[0], item[1]
                src = item[2] if len(item) > 2 else ""
                if code == "__error__":
                    self.kb_ok = False
                    self.set_status(f"keyboard read error: {value}")
                    continue
                # Track which keys are physically held, so we can match chords
                # (e.g. Ctrl+Up = two codes down at once). Modifiers don't autorepeat,
                # so a held set is the reliable way to see the whole combo.
                if value == 1:
                    self.held.add(code)
                elif value == 0:
                    self.held.discard(code)
                # Keystroke monitor: show press/release (skip autorepeat noise).
                if self.monitor_var.get() and value in (0, 1):
                    self.log_key(code, value, src)
                # While learning: remember the largest simultaneously-held set; don't act.
                if self.learn_action is not None:
                    if value in (1, 2) and len(self.held) > len(self.learn_chord):
                        self.learn_chord = set(self.held)
                    continue
                # reactive mode OR overlay: any key press pumps the light to MAX (100)
                if value == 1 and (self.state.effect == "reactive" or self.state.overlay):
                    with self.state.lock:
                        self.state.energy = float(self.state.react_max)
                # live control: fire a binding when its full chord is held. On ties,
                # the most specific (largest) chord wins so Ctrl+Up beats a bare Up.
                # Media keys shouldn't autorepeat into a burst of track skips, so
                # special-key bindings only fire on the initial press.
                if self.kb_enabled.get() and value in (1, 2):
                    best, best_len = None, -1
                    for act, chord in self.bindings.items():
                        cs = set(chord)
                        if code in cs and cs <= self.held and len(chord) > best_len:
                            best, best_len = "act:" + act, len(chord)
                    if value == 1:
                        for slot, b in self.special.items():
                            cs, chord = set(b["chord"]), b["chord"]
                            if not chord or not b["action"]:
                                continue
                            if code in cs and cs <= self.held and len(chord) > best_len:
                                best, best_len = b["action"], len(chord)
                    if best is not None:
                        self.run_action(best)
        except queue.Empty:
            pass
        self._update_audio_meter()
        self._poll_job = self.root.after(30, self.poll_keys)

    def _update_audio_meter(self):
        with self.state.lock:
            lvl, err = self.state.audio_level, self.state.audio_err
        self.audio_meter["value"] = max(0.0, min(100.0, lvl * 100.0))
        if err and self.effect_var.get() == "audio":
            self.set_status("AUDIO ERROR: " + err)

    # -- status --
    def refresh_status(self):
        with self.state.lock:
            e, s, lv, ov = self.state.effect, self.state.speed, self.state.level, self.state.overlay
            fl = self.state.floor
        combo = "  +keystroke→max" if ov else ""
        self.set_status(f"effect={e} ({effect_kind(e)})  brightness={lv}  min={fl}  "
                        f"speed={s}{combo}  [{self.dev.path}]")

    def set_status(self, msg):
        self.status.config(text=msg)

    # -- keystroke monitor --
    def on_monitor_toggle(self):
        if self.monitor_var.get():
            if not self.kb_ok:
                self.monitor_var.set(False)
                messagebox.showwarning("No keyboard access",
                                       "Can't read /dev/input.\nAdd yourself to the 'input' "
                                       "group (sudo usermod -aG input $USER) and re-login.")
                return
            self._monitor_write("--- monitor on ---\n")
        else:
            self._monitor_write("--- monitor off ---\n")

    def clear_monitor(self):
        self.monitor_log.config(state="normal")
        self.monitor_log.delete("1.0", "end")
        self.monitor_log.config(state="disabled")

    def log_key(self, code, value, src=""):
        name = KEY_NAMES.get(code, f"code {code}")
        action = core._EV_VALUE_NAMES.get(value, str(value))
        node = f"  [{src}]" if src else ""
        self._monitor_write(f"{name:<12} {action:<7} (code {code}){node}\n")

    def _monitor_write(self, line):
        self.monitor_log.config(state="normal")
        self.monitor_log.insert("end", line)
        # keep the log bounded so it can't grow without limit
        if int(self.monitor_log.index("end-1c").split(".")[0]) > 500:
            self.monitor_log.delete("1.0", "100.0")
        self.monitor_log.see("end")
        self.monitor_log.config(state="disabled")


def main():
    # --tray: start hidden in the system tray (used by the autostart entry). The
    # same thing can be set persistently with 'Start minimized in tray'.
    args = sys.argv[1:]
    if "-h" in args or "--help" in args:
        print(f"{APP_NAME} v{APP_VERSION}\n"
              f"usage: m500gui.py [--tray]\n"
              f"  --tray   start minimized in the system tray")
        return
    start_hidden = "--tray" in args
    try:
        dev = Device()
    except Exception as e:
        r = tk.Tk(); r.withdraw()
        messagebox.showerror("Device error",
                             f"Could not open the keyboard:\n{e}\n\n"
                             f"If this is 'Permission denied' on /dev/hidraw4, fix the "
                             f"hidraw udev rule + replug the keyboard (see terminal).")
        return
    root = tk.Tk()
    App(root, dev, start_hidden=start_hidden)
    root.mainloop()


if __name__ == "__main__":
    main()
