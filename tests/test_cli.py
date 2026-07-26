#!/usr/bin/env python3
"""Tests for the headless CLI (m500ctl.py) and its parity with the shared core.

No keyboard required: the informational paths run as real subprocesses, and the
paths that talk to hardware run in-process against a fake HID device that
records the exact brightness values the CLI would have written.

    ~/m500venv/bin/python tests/test_cli.py
"""
import os, signal, subprocess, sys, time

import os as _os, sys as _sys
ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
_sys.path.insert(0, ROOT)
import m500core as C
import m500ctl as ctl

PY = sys.executable
FAILED = []
def check(name, cond, detail=""):
    print(("PASS" if cond else "FAIL"), "-", name, ("" if cond else ":: " + detail))
    if not cond:
        FAILED.append(name)


class FakeDev:
    """Stands in for the M500: records frames instead of writing HID reports."""
    path = "/dev/hidraw-fake"
    def __init__(self):
        self.frames, self.commits, self.closed = [], 0, False
    def frame(self, b, seven=1): self.frames.append(int(b))
    def commit(self): self.commits += 1
    def close(self): self.closed = True


def run_cli(*args, timeout=20):
    return subprocess.run([PY, os.path.join(ROOT, "m500ctl.py"), *args],
                          capture_output=True, text=True, timeout=timeout)


def run_main(argv, dev=None):
    """Run ctl.main() in-process with a fake device and a fake argv."""
    dev = dev or FakeDev()
    old_argv, old_device = sys.argv, C.Device
    sys.argv = ["m500ctl.py", *argv]
    C.Device = lambda: dev
    try:
        ctl.main()
    finally:
        sys.argv, C.Device = old_argv, old_device
    return dev


# ----------------------------------------------------------------- informational
def test_info():
    r = run_cli("--version")
    check("--version prints the shared version", C.APP_VERSION in r.stdout, r.stdout)

    r = run_cli("--list")
    missing = [e for e in C.CYCLE + ["morse"] if e not in r.stdout]
    check("--list covers every effect the GUI has", not missing, str(missing))
    check("--list states the real speed range",
          f"{C.SPEED_MIN} (slow) .. {C.SPEED_MAX} (fast)" in r.stdout, r.stdout)

    r = run_cli("--about")
    check("--about lists the project files",
          all(n in r.stdout for n, _ in C.FILE_MEMO), r.stdout[:200])

    r = run_cli("--help")
    check("--help exits cleanly", r.returncode == 0, str(r.returncode))

    r = run_cli()
    check("no arguments explains itself and fails", r.returncode == 1, str(r.returncode))
    check("no arguments suggests a next step", "--list" in r.stderr, r.stderr)

    r = run_cli("--effect", "nonsense")
    check("unknown effect is rejected", r.returncode != 0, str(r.returncode))

    check("CLI offers exactly the core's effects",
          ctl.EFFECTS == C.CYCLE + ["morse"], str(ctl.EFFECTS))
    check("only 'solid' is treated as static", ctl.STATIC == C.HW_EFFECTS,
          f"{ctl.STATIC} vs {C.HW_EFFECTS}")


# ------------------------------------------------------------------- device paths
def test_static():
    dev = run_main(["--brightness", "70"])
    check("--brightness writes that level once", dev.frames == [70], str(dev.frames))
    check("static run commits nothing without --save", dev.commits == 0, str(dev.commits))
    check("device is closed on the static path", dev.closed)

    dev = run_main(["--brightness", "20", "--floor", "40"])
    check("floor is clamped to the peak, never above it", dev.frames == [20],
          str(dev.frames))

    dev = run_main(["--brightness", "100", "--save"])
    check("--save commits once", dev.commits == 1, str(dev.commits))

    dev = run_main(["--restore"])
    check("--restore writes full brightness", dev.frames[-1] == C.BRIGHT_MAX,
          str(dev.frames))

    dev = run_main(["--brightness", "999"])
    check("out-of-range brightness is clamped", dev.frames == [C.BRIGHT_MAX],
          str(dev.frames))


def test_animated_interrupt():
    """An animated effect must render frames and restore the light on Ctrl-C."""
    code = (
        "import sys; sys.path.insert(0, %r);"
        "import m500core as C, m500ctl as ctl;"
        "frames=[];"
        "C.Device = lambda: type('D',(),{'path':'/dev/fake',"
        "'frame':lambda s,b,seven=1: frames.append(int(b)),"
        "'commit':lambda s: None,"
        # on close, report the frame count and the peak EXCLUDING the final
        # restore-to-100 write, which is deliberate and not part of the effect
        "'close':lambda s: print('FRAMES', len(frames), max(frames[:-1] or [-1]), min(frames[:-1] or [-1]))})();"
        "ctl.main()" % ROOT
    )
    p = subprocess.Popen([PY, "-c", code, "--effect", "pulse", "--speed", "90",
                          "--brightness", "80", "--floor", "10"],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    time.sleep(2.0)
    p.send_signal(signal.SIGINT)
    out, err = p.communicate(timeout=15)
    check("animated run reports what it's doing", "running:" in out, out + err)
    check("animated run renders frames", "FRAMES" in out, out + err)
    if "FRAMES" in out:
        line = [l for l in out.split("\n") if l.startswith("FRAMES")][0].split()
        n, peak, low = int(line[1]), int(line[2]), int(line[3])
        check("many frames rendered in 2s", n > 20, line[1])
        check("frames respect the brightness peak", peak <= 80, line[2])
        check("frames respect the brightness floor", low >= 10, line[3])
    check("Ctrl-C restores the light", "restored" in out, out + err)
    check("no traceback on Ctrl-C", "Traceback" not in err, err)


def main():
    test_info()
    test_static()
    test_animated_interrupt()
    if FAILED:
        print("\nFAILURES:", ", ".join(FAILED)); sys.exit(1)
    print("\nALL CLI TESTS PASSED"); sys.exit(0)


if __name__ == "__main__":
    main()
