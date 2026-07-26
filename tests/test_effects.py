#!/usr/bin/env python3
"""Verify every animated effect produces a DISTINCT brightness waveform.

Samples gen_frames() at a fixed timestep and compares the resulting brightness-
over-time signatures. Catches regressions like 'breathe renders identically to
pulse'. Run: ~/m500venv/bin/python tests/test_effects.py
"""
import math, random, sys
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import m500core as M

FAILED = []
def check(name, cond, detail=""):
    print(("PASS" if cond else "FAIL"), "-", name, ("" if cond else ":: " + detail))
    if not cond: FAILED.append(name)


def sample(effect, level=100, speed=25, dt=20.0, dur_ms=8000.0, seed=1):
    """Return a list of brightness values sampled every `dt` ms for `dur_ms`."""
    random.seed(seed)
    gen = M.gen_frames(effect, speed, level)
    out = []
    b, ms = next(gen)
    held = ms
    t = 0.0
    while t < dur_ms:
        while held <= 0:
            b, ms = next(gen)
            held += ms
        out.append(b)
        t += dt
        held -= dt
    return out


def rms_diff(a, b):
    n = min(len(a), len(b))
    return math.sqrt(sum((a[i] - b[i]) ** 2 for i in range(n)) / n)


def stats(v):
    return min(v), max(v), sum(v) / len(v)


def test_smooth_distinct():
    names = ["breathe", "pulse", "throb", "ramp", "sawtooth"]
    sigs = {n: sample(n) for n in names}
    # Every pair must differ meaningfully (RMS diff over the sampled window).
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            d = rms_diff(sigs[names[i]], sigs[names[j]])
            check(f"{names[i]} vs {names[j]} distinct", d > 6.0, f"rms_diff={d:.1f}")


def test_breathe_not_pulse():
    br, pu = sample("breathe"), sample("pulse")
    # Breathe holds at the top (and rests dark), so it spends more frames pinned
    # near full than the sine pulse does.
    br_top = sum(1 for x in br if x >= 99) / len(br)
    pu_top = sum(1 for x in pu if x >= 99) / len(pu)
    check("breathe holds near-full more than pulse", br_top > pu_top * 1.5,
          f"breathe={br_top:.3f} pulse={pu_top:.3f}")


def test_random_textures_distinct():
    fmin, fmax, fmean = stats(sample("flicker"))
    tmin, tmax, tmean = stats(sample("twinkle"))
    cmin, cmax, cmean = stats(sample("candle"))
    check("flicker dips very low", fmin < 25, f"min={fmin}")
    check("candle stays high (min)", cmin > 30, f"min={cmin}")
    check("candle mean higher than twinkle mean", cmean > tmean + 8,
          f"candle={cmean:.1f} twinkle={tmean:.1f}")
    check("flicker dips lower than candle", fmin < cmin, f"flicker={fmin} candle={cmin}")


def test_all_effects_runnable():
    # Every non-morse effect in the cycle must yield frames without error.
    for e in M.CYCLE:
        if e in ("solid", "reactive", "audio"):
            continue
        v = sample(e, dur_ms=2000)
        check(f"{e} yields frames", len(v) > 10 and max(v) > 0, f"n={len(v)} max={max(v) if v else 0}")


def main():
    print("=== smooth effects distinct ==="); test_smooth_distinct()
    print("=== breathe != pulse ==="); test_breathe_not_pulse()
    print("=== random textures ==="); test_random_textures_distinct()
    print("=== all runnable ==="); test_all_effects_runnable()
    print()
    if FAILED:
        print("FAILURES:", ", ".join(FAILED)); sys.exit(1)
    print("ALL EFFECT TESTS PASSED"); sys.exit(0)


if __name__ == "__main__":
    main()
