#!/usr/bin/env python3
"""Automated tests for the desktop-audio effect (v2).

Run with the venv python (needs the 'hid' module the app imports):
    ~/m500venv/bin/python tests/test_audio.py

Covers, without needing anyone to watch the keyboard:
  * DSP: rms_level() on known buffers, envelope_step() attack/decay.
  * Live end-to-end: AudioEngine capturing real desktop audio (parec) while a
    generated tone plays through the default sink — level must rise, then decay.
  * Animator: the 'audio' branch maps audio_level between floor and Level, and
    honours the minimum floor. Uses a fake device that records frames.
  * Robustness: a bogus monitor name must not crash; stop() must kill parec.
"""
import math
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave

import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import m500core as M
import m500platform as P

FAILED = []


def check(name, cond, detail=""):
    print(("PASS" if cond else "FAIL"), "-", name, ("" if cond else ":: " + detail))
    if not cond:
        FAILED.append(name)


# ---------------------------------------------------------------- DSP unit tests
def sine_bytes(freq, secs, amp, rate=M.AUDIO_RATE):
    out = bytearray()
    for n in range(int(rate * secs)):
        v = int(amp * 32767 * math.sin(2 * math.pi * freq * n / rate))
        out += struct.pack("<h", max(-32768, min(32767, v)))
    return bytes(out)


def test_rms():
    check("rms(silence)=0", M.rms_level(b"\x00\x00" * 1000) == 0.0)
    check("rms(empty)=0", M.rms_level(b"") == 0.0)
    r = M.rms_level(sine_bytes(440, 0.2, 1.0))
    check("rms(full sine)≈0.707", abs(r - 0.7071) < 0.02, f"got {r:.4f}")
    r2 = M.rms_level(sine_bytes(440, 0.2, 0.5))
    check("rms(half sine)≈0.354", abs(r2 - 0.3536) < 0.02, f"got {r2:.4f}")
    check("rms scales ~linearly with amplitude", abs(r - 2 * r2) < 0.03,
          f"{r:.4f} vs 2*{r2:.4f}")


def test_envelope():
    # Attack: one step toward a higher instantaneous value moves ~60% of the way.
    lv = M.envelope_step(0.0, 1.0, smooth=60)
    check("envelope attack rises fast", 0.5 < lv < 0.7, f"got {lv:.3f}")
    # Decay: from a high level with 0 input, snappy (smooth=1) falls faster than
    # smooth (smooth=100).
    d_snappy = M.envelope_step(1.0, 0.0, smooth=1)
    d_smooth = M.envelope_step(1.0, 0.0, smooth=100)
    check("snappy decays more than smooth", d_snappy < d_smooth < 1.0,
          f"snappy={d_snappy:.3f} smooth={d_smooth:.3f}")
    # Repeated decay converges toward 0.
    lv = 1.0
    for _ in range(300):
        lv = M.envelope_step(lv, 0.0, smooth=60)
    check("envelope decays to ~0 over time", lv < 0.01, f"got {lv:.4f}")


def sine_samples(freq, secs=0.3, amp=0.8, rate=M.AUDIO_RATE):
    return [int(amp * 32767 * math.sin(2 * math.pi * freq * n / rate))
            for n in range(int(rate * secs))]


def test_filters():
    rate = M.AUDIO_RATE
    lo = sine_samples(100)      # bass
    hi = sine_samples(5000)     # treble
    # Low-pass at 400 Hz: keep bass, kill treble.
    lp_lo = M.rms_seq(M.one_pole(lo, 0, 400, rate, {}))
    lp_hi = M.rms_seq(M.one_pole(hi, 0, 400, rate, {}))
    check("low-pass passes bass", lp_lo > 0.4, f"{lp_lo:.3f}")
    check("low-pass cuts treble", lp_hi < 0.12, f"{lp_hi:.3f}")
    check("low-pass bass >> treble", lp_lo > 4 * lp_hi, f"{lp_lo:.3f} vs {lp_hi:.3f}")
    # High-pass at 1500 Hz: keep treble, kill bass.
    hp_lo = M.rms_seq(M.one_pole(lo, 1500, 0, rate, {}))
    hp_hi = M.rms_seq(M.one_pole(hi, 1500, 0, rate, {}))
    check("high-pass passes treble", hp_hi > 0.4, f"{hp_hi:.3f}")
    check("high-pass cuts bass", hp_lo < 0.12, f"{hp_lo:.3f}")
    check("high-pass treble >> bass", hp_hi > 4 * hp_lo, f"{hp_hi:.3f} vs {hp_lo:.3f}")
    # Band-pass (hp+lp) around 1 kHz passes mid, rejects both extremes.
    mid = sine_samples(1000)
    bp_mid = M.rms_seq(M.one_pole(mid, 300, 3000, rate, {}))
    bp_lo = M.rms_seq(M.one_pole(lo, 300, 3000, rate, {}))
    bp_hi = M.rms_seq(M.one_pole(sine_samples(9000), 300, 3000, rate, {}))
    check("band-pass keeps mid over lows", bp_mid > 2 * bp_lo, f"mid={bp_mid:.3f} lo={bp_lo:.3f}")
    check("band-pass keeps mid over highs", bp_mid > 2 * bp_hi, f"mid={bp_mid:.3f} hi={bp_hi:.3f}")
    # filters_active gating
    check("filters off at defaults", not M.filters_active(0, rate // 2))
    check("filters on with high-pass", M.filters_active(100, rate // 2))
    check("filters on with low-pass", M.filters_active(0, 500))


# ---------------------------------------------------------------- live capture
def gen_tone_wav(path, secs=3.0, freq=440.0, amp=0.6):
    rate = 44100
    w = wave.open(path, "w")
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
    frames = bytearray()
    for n in range(int(rate * secs)):
        v = int(amp * 32767 * math.sin(2 * math.pi * freq * n / rate))
        frames += struct.pack("<h", v)
    w.writeframes(bytes(frames)); w.close()


# Isolated null sink so tests are immune to whatever the user is really playing,
# and non-disruptive (never touches the default sink). Name: m500test.
NULL_SINK = "m500test"

def make_null_sink():
    r = subprocess.run(["pactl", "load-module", "module-null-sink",
                        f"sink_name={NULL_SINK}",
                        f"sink_properties=device.description={NULL_SINK}"],
                       capture_output=True, text=True)
    return r.stdout.strip()

def remove_null_sink(mod):
    if mod:
        subprocess.run(["pactl", "unload-module", mod], capture_output=True)


def test_live_capture():
    mod = make_null_sink()
    orig = P.default_monitor
    P.default_monitor = lambda: NULL_SINK + ".monitor"
    st = M.State()
    eng = M.AudioEngine(st)
    try:
        eng.start()
        time.sleep(0.4)                    # parec warm-up
        with st.lock:
            err = st.audio_err
        if err:
            check("live capture (parec available)", False, err); return

        # Baseline: nothing plays into our sink, so level must be ~0 regardless of
        # any real desktop audio.
        with st.lock:
            baseline = st.audio_level
        check("isolated sink quiet at rest", baseline < 0.05, f"baseline={baseline:.3f}")

        wav = os.path.join(tempfile.gettempdir(), "m500_test_tone.wav")
        gen_tone_wav(wav)
        play = subprocess.Popen(["paplay", "--device=" + NULL_SINK, wav])
        peak = 0.0
        t0 = time.time()
        while time.time() - t0 < 2.0 and play.poll() is None:
            with st.lock:
                peak = max(peak, st.audio_level)
            time.sleep(0.02)
        play.wait()
        check("level rises while audio plays", peak > 0.5, f"peak={peak:.3f}")

        # After playback stops, the envelope should decay toward silence.
        time.sleep(1.2)
        with st.lock:
            resting = st.audio_level
        check("level decays after audio stops", resting < 0.2, f"resting={resting:.3f}")

        eng.stop()
        time.sleep(0.3)
        proc = getattr(eng.reader, "proc", None)
        check("stop() kills parec process", proc is not None and proc.poll() is not None)
        with st.lock:
            check("stop() zeroes level", st.audio_level == 0.0)
    finally:
        eng.stop()
        P.default_monitor = orig
        remove_null_sink(mod)


def test_toggle_stress():
    """Rapid stop/start must leave the engine actually running and capturing."""
    st = M.State()
    eng = M.AudioEngine(st)
    for _ in range(8):
        eng.start(); time.sleep(0.02); eng.stop(); time.sleep(0.02)
    eng.start()                            # final state should be running
    time.sleep(0.5)
    with st.lock:
        err = st.audio_err
    ok = eng.running() and not err
    check("engine running after rapid toggling", ok,
          f"running={eng.running()} err={err!r}")
    eng.stop()
    time.sleep(0.2)
    proc = getattr(getattr(eng, "reader", None), "proc", None)
    check("no orphaned parec after toggling", proc is None or proc.poll() is not None)


def test_live_filter():
    """End-to-end: with a low-pass on, a real bass tone must drive the level much
    harder than a real treble tone (the engine applies the filter to captured PCM)."""
    mod = make_null_sink()
    orig = P.default_monitor
    P.default_monitor = lambda: NULL_SINK + ".monitor"
    st = M.State()
    st.audio_gain = 2                       # low, so bass doesn't clip at 1.0
    st.audio_hp = 0
    st.audio_lp = 500                       # cut everything well above 500 Hz
    eng = M.AudioEngine(st)

    def peak_for(freq):
        wav = os.path.join(tempfile.gettempdir(), f"m500_f{int(freq)}.wav")
        gen_tone_wav(wav, secs=2.0, freq=freq, amp=0.7)
        with st.lock:
            st.audio_level = 0.0
        play = subprocess.Popen(["paplay", "--device=" + NULL_SINK, wav])
        pk = 0.0; t0 = time.time()
        while time.time() - t0 < 1.6 and play.poll() is None:
            with st.lock:
                pk = max(pk, st.audio_level)
            time.sleep(0.02)
        play.wait(); time.sleep(0.6)        # let it settle before next tone
        return pk

    try:
        eng.start(); time.sleep(0.4)
        with st.lock:
            err = st.audio_err
        if err:
            check("live filter (parec available)", False, err); return
        bass = peak_for(180.0)
        treble = peak_for(6000.0)
        check("low-pass: bass drives level", bass > 0.4, f"bass={bass:.3f}")
        check("low-pass: treble suppressed vs bass", treble < bass * 0.5,
              f"treble={treble:.3f} bass={bass:.3f}")
    finally:
        eng.stop()
        P.default_monitor = orig
        remove_null_sink(mod)


def test_bad_monitor(monkey):
    """A bogus capture device must not crash the engine, and stop() must clean up.
    (parec may or may not fall back to a default device; either way the app stays
    healthy — that's the invariant we assert, not an exact level.)"""
    st = M.State()
    orig = P.default_monitor
    P.default_monitor = lambda: "this_device_does_not_exist_xyz.monitor"
    try:
        eng = M.AudioEngine(st)
        eng.start()               # must not raise
        time.sleep(0.8)
        eng.stop()
        time.sleep(0.3)
        check("bogus monitor: engine stops cleanly (no crash)", not eng.running())
        with st.lock:
            check("bogus monitor: level reset to 0 after stop", st.audio_level == 0.0)
    finally:
        P.default_monitor = orig


# ---------------------------------------------------------------- animator map
class RecDev:
    path = "/dev/hidraw-rec"
    def __init__(self): self.frames = []
    def frame(self, b, seven=1): self.frames.append(int(b))
    def commit(self): pass
    def close(self): pass


def run_audio_frame(level, floor, audio_level, overlay=False, energy=0.0, secs=0.15):
    st = M.State()
    st.effect = "audio"; st.level = level; st.floor = floor; st.audio_level = audio_level
    st.overlay = overlay; st.energy = float(energy)
    dev = RecDev()
    th = threading.Thread(target=M.animate, args=(dev, st), daemon=True)
    th.start()
    time.sleep(secs)
    st.stop = True
    th.join(timeout=1.0)
    return dev.frames


def test_animator_mapping():
    f = run_audio_frame(level=100, floor=0, audio_level=0.5)
    check("audio maps 0.5 -> ~50", f and abs(f[-1] - 50) <= 2, f"last={f[-1:]}")
    f = run_audio_frame(level=100, floor=20, audio_level=0.5)
    check("audio respects floor+range (20+0.5*80=60)", f and abs(f[-1] - 60) <= 2, f"last={f[-1:]}")
    f = run_audio_frame(level=100, floor=20, audio_level=0.0)
    check("audio at silence sits at floor", f and f[-1] == 20, f"last={f[-1:]}")
    f = run_audio_frame(level=80, floor=10, audio_level=1.0)
    check("audio at full sits at Level", f and abs(f[-1] - 80) <= 1, f"last={f[-1:]}")


def test_audio_overlay():
    """Reactive keystroke overlay must boost brightness on top of audio (and only
    when overlay is on)."""
    # Overlay ON: fresh keystroke energy (90) beats the quiet audio floor (~20).
    f = run_audio_frame(level=100, floor=0, audio_level=0.2, overlay=True, energy=90)
    check("audio + overlay: keystroke boosts above audio", f and max(f) >= 85, f"max={max(f) if f else 0}")
    # Overlay OFF: the same energy is ignored; brightness follows audio only.
    f = run_audio_frame(level=100, floor=0, audio_level=0.2, overlay=False, energy=90)
    check("audio without overlay ignores keystroke energy", f and max(f) <= 25, f"max={max(f) if f else 0}")


def main():
    print("=== DSP ===");        test_rms(); test_envelope(); test_filters()
    print("=== animator ===");   test_animator_mapping(); test_audio_overlay()
    print("=== robustness ==="); test_bad_monitor(None); test_toggle_stress()
    print("=== live capture ==="); test_live_capture()
    print("=== live filter ==="); test_live_filter()
    print()
    if FAILED:
        print("FAILURES:", len(FAILED), "->", ", ".join(FAILED)); sys.exit(1)
    print("ALL TESTS PASSED"); sys.exit(0)


if __name__ == "__main__":
    main()
