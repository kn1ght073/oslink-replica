#!/usr/bin/env python3
"""Unit tests for the win32 ADB-free input plane (controlled/win32io.py).

Run:  python3 test_win32io.py [path-to-controlled-dir]
Only the pure helpers (pack_lparam, GeomClient) are exercised here — the
Windows plumbing is import-safe stubbed on other OSes, which is itself
part of the contract (importing the module on Linux must not raise, and
the Windows-only surface must fail with RuntimeError, not ImportError).
"""
import importlib.util
import sys
from pathlib import Path

SRC = Path(sys.argv[1] if len(sys.argv) > 1 else
           Path(__file__).parent.parent / "controlled") / "win32io.py"

spec = importlib.util.spec_from_file_location("win32io_mod", SRC)
w = importlib.util.module_from_spec(spec)
sys.modules["win32io_mod"] = w
spec.loader.exec_module(w)

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  [{extra}]"))


# ── 1. pack_lparam (WM_* lParam word packing) ──────────────────────────
check("lparam: (10,20) -> 20<<16|10", w.pack_lparam(10, 20) == (20 << 16) | 10)
check("lparam: origin", w.pack_lparam(0, 0) == 0)
check("lparam: negatives clamp to 0", w.pack_lparam(-1, -1) == 0)
check("lparam: overflow clamps to 0xFFFF",
      w.pack_lparam(70000, 70000) == 0xFFFFFFFF)
check("lparam: mixed clamp", w.pack_lparam(-5, 70000) == (0xFFFF << 16))

# ── 2. GeomClient: video -> client mapping ─────────────────────────────
g = w.GeomClient()
check("geom: unset geometry maps to origin", g.video_to_client(0.5, 0.5) == (0, 0))
g.set(0, 0, 1320, 742)                       # whole client area is the video
check("geom: corners exact",
      g.video_to_client(0, 0) == (0, 0) and
      g.video_to_client(1, 1) == (1319, 741))
check("geom: center deterministic",
      g.video_to_client(0.5, 0.5) == (660, 370))
g.set(0, 30, 1280, 720)                      # aspect-fitted sub-rect
fx, fy, fw, fh = g.get()
check("geom: get/set roundtrip", (fx, fy, fw, fh) == (0, 30, 1280, 720))
check("geom: fit rect offsets applied",
      g.video_to_client(0.5, 0.5) == (640, 390))
check("geom: out-of-range clamps INTO the fit rect",
      g.video_to_client(2.0, -1.0) == (1279, 30))
g.set(100, 100, 0, 0)                        # degenerate -> safe origin
check("geom: degenerate fit rect maps to origin",
      g.video_to_client(0.5, 0.5) == (0, 0))

# ── 3. thread-safety smoke (set from one thread, read from another) ────
import threading
g2 = w.GeomClient()
errors = []


def _writer():
    for i in range(2000):
        g2.set(i, i, 100 + i, 200 + i)


def _reader():
    try:
        for _ in range(2000):
            g2.video_to_client(0.5, 0.5)
    except Exception as e:  # noqa: BLE001
        errors.append(e)


t1 = threading.Thread(target=_writer)
t2 = threading.Thread(target=_reader)
t1.start(); t2.start(); t1.join(); t2.join()
check("geom: concurrent set/read raises nothing", not errors, str(errors))

# ── 4. import safety on non-Windows ────────────────────────────────────
if sys.platform != "win32":
    try:
        w.Win32InputPlane("LDPlayer")
        check("stub: Win32InputPlane raises on linux", False)
    except RuntimeError as e:
        check("stub: Win32InputPlane raises RuntimeError (not ImportError)",
              "requires Windows" in str(e), str(e))
    except Exception as e:  # noqa: BLE001
        check("stub: Win32InputPlane raises on linux", False,
              f"wrong type: {type(e).__name__}")
    for fn in (w.find_hwnd, w.grab_window_bgra):
        try:
            fn("x" if fn is w.find_hwnd else 0)
            check(f"stub: {fn.__name__} raises on linux", False)
        except RuntimeError:
            check(f"stub: {fn.__name__} raises on linux", True)
        except Exception as e:  # noqa: BLE001
            check(f"stub: {fn.__name__} raises on linux", False,
                  f"wrong type: {type(e).__name__}")
else:
    check("stub: skipped on Windows host", True)

print()
print(f"win32io: {len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
