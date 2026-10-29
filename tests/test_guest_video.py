#!/usr/bin/env python3
"""Tests for the guest-side video plane (controlled/guest_video.py) and the
window-origin input mapping added to agent.py.

Run:  python3 test_guest_video.py [path-to-controlled-dir]
Everything here runs against fakes (no adb, no device, no mss): the pure
helpers are checked exactly, and GuestCaptureThread is exercised through
injected popen/container factories the way the agent would run it.
"""
import asyncio
import importlib.util
import io
import sys
import threading
import time
from pathlib import Path

import numpy as np

SRC = Path(sys.argv[1] if len(sys.argv) > 1 else
           Path(__file__).parent.parent / "controlled")

spec = importlib.util.spec_from_file_location(
    "guest_video", SRC / "guest_video.py")
gv = importlib.util.module_from_spec(spec)
sys.modules["guest_video"] = gv
spec.loader.exec_module(gv)

# agent.py is imported like test_video.py does (needs aiortc + av + numpy)
spec2 = importlib.util.spec_from_file_location("agent_mod", SRC / "agent.py")
agent = importlib.util.module_from_spec(spec2)
sys.modules["agent_mod"] = agent
spec2.loader.exec_module(agent)

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  [{extra}]"))


# ── 1. screenrecord_argv ────────────────────────────────────────────────
argv = gv.screenrecord_argv("adb.exe", "127.0.0.1:5555")
check("argv: -s addr + flags + trailing dash",
      argv == ["adb.exe", "-s", "127.0.0.1:5555", "exec-out", "screenrecord",
               "--output-format=h264", "--bit-rate", "8000000",
               "--time-limit", "170", "-"], argv)
check("argv: no addr -> no -s",
      "-s" not in gv.screenrecord_argv("adb", ""))
check("argv: --size passed before the dash",
      gv.screenrecord_argv("adb", "h:1", size=(1280, 720)).index("--size")
      < gv.screenrecord_argv("adb", "h:1", size=(1280, 720)).index("-")
      and "1280x720" in gv.screenrecord_argv("adb", "h:1", size=(1280, 720)))
a2 = gv.screenrecord_argv("a", "b", bit_rate=6e6, time_limit="60")
check("argv: numeric coercion",
      a2[a2.index("--bit-rate") + 1] == "6000000"
      and a2[a2.index("--time-limit") + 1] == "60", a2)

# ── 2. pick_record_size ─────────────────────────────────────────────────
check("size: guest fits -> native (None)",
      gv.pick_record_size(1280, 720, 1920) is None)
check("size: 1080p capped to 720p", gv.pick_record_size(1920, 1080, 1280)
      == (1280, 720))
check("size: 1440p capped", gv.pick_record_size(2560, 1440, 1280)
      == (1280, 720))
check("size: portrait", gv.pick_record_size(1080, 1920, 720) == (720, 1280))
check("size: even dims on odd guest",
      gv.pick_record_size(1921, 1079, 1280) == (1280, 718))
check("size: unknown -> None", gv.pick_record_size(0, 0, 1280) is None)
check("size: no cap -> None", gv.pick_record_size(1920, 1080, 0) is None)
check("size: degenerate -> None", gv.pick_record_size(1920, 1080, 1) is None)

# ── 3. looks_like_annexb ────────────────────────────────────────────────
check("annexb: 4-byte start code",
      gv.looks_like_annexb(b"\x00\x00\x00\x01\x09\xf0\x00"))
check("annexb: 3-byte start code",
      gv.looks_like_annexb(b"\x00\x00\x01\x67\x42"))
check("annexb: adb error text is not a stream",
      not gv.looks_like_annexb(b"error: device offline"))
check("annexb: CR/LF garbage is not a stream",
      not gv.looks_like_annexb(b"\x00\x00\x0d\x0a\x01\x67"))
check("annexb: empty", not gv.looks_like_annexb(b""))
check("annexb: 5 zeros then 1 is not a start code",
      not gv.looks_like_annexb(b"\x00\x00\x00\x00\x00\x01\x09"))

# ── 4. abs_mouse_xy (agent.py — window-origin input remap) ──────────────
am = agent.abs_mouse_xy
x, y = am(0.5, 0.5, 0, 0, 1920, 1080, 1920, 1080)
# (span-1) convention puts exact center a hair below 32767 — same as the
# guest_xy convention in ldplayer.py; anything within ~1.5 px is fine
check("mouse: center of full screen", 32700 < x < 32840
      and 32700 < y < 32840, (x, y))
x0, y0 = am(0.0, 0.0, 100, 200, 640, 360, 1920, 1080)
check("mouse: window origin", (x0, y0) ==
      (int(100 * 65535 / 1920), int(200 * 65535 / 1080)), (x0, y0))
xc, yc = am(1.0, 1.0, 100, 200, 640, 360, 1920, 1080)
check("mouse: window far corner",
      (xc, yc) == (int((100 + 639) * 65535 / 1920),
                   int((200 + 359) * 65535 / 1080)), (xc, yc))
check("mouse: clamps out-of-range", am(-1, -1, 0, 0, 100, 100, 1920, 1080)
      == (0, 0))
# regression pin: the formula maps video coords onto the screen rect;
# the pre-window-era mapping (nx*65535 direct) differs by < 1 px at 1080p
check("mouse: full-screen mapping stays classic (within ~1.5 px)",
      abs(am(0.25, 0.75, 0, 0, 1920, 1080, 1920, 1080)[0] - 0.25 * 65535) < 60
      and abs(am(0.25, 0.75, 0, 0, 1920, 1080, 1920, 1080)[1] - 0.75 * 65535) < 60)

# ── 5. GuestCaptureThread with fakes ────────────────────────────────────

class FakeFrame:
    def __init__(self, w, h):
        self.width, self.height = w, h

    def reformat(self, **kw):
        return self

    def to_ndarray(self):
        return np.zeros((self.height, self.width, 4), dtype=np.uint8)


class FakeContainer:
    """One decode pass over `frames`; raises instead if `err` set."""
    def __init__(self, frames=None, err=None):
        self.frames = list(frames or [])
        self.err = err

    def decode(self, video=0):
        if self.err:
            raise self.err
        yield from self.frames

    def close(self):
        pass


class FakeProc:
    def __init__(self, stdout=b"", stderr=b""):
        self.stdout = io.BytesIO(stdout)
        self.stderr = io.BytesIO(stderr)
        self.killed = False

    def poll(self):
        return 0 if self.killed else None

    def kill(self):
        self.killed = True


class PopenCounter:
    def __init__(self, stdout=b"", container=None):
        self.count = 0
        self.stdout = stdout
        self.container = container or FakeContainer(
            [FakeFrame(1280, 720), FakeFrame(1280, 720)])

    def __call__(self, argv, **kw):
        self.count += 1
        return FakeProc(self.stdout)


# 5a. probe success: first frame lands in the slot, ready fires, on_resize
pop = PopenCounter()
resized = []
gct = gv.GuestCaptureThread(adb_addr="", connect_first=False,
                            popen=pop, container_factory=lambda fh:
                            FakeContainer([FakeFrame(1280, 720),
                                           FakeFrame(1280, 720)]))
gct.on_resize = lambda w, h: resized.append((w, h))
gct.start()
check("guest cap: first frame decoded (probe)", gct.ready.wait(3.0))
frame = gct.frame
check("guest cap: slot tuple (bgra, w, h, ts)",
      frame is not None and frame[1] == 1280 and frame[2] == 720
      and frame[0].shape == (720, 1280, 4), str(type(frame)))
check("guest cap: w/h tracked", (gct.w, gct.h) == (1280, 720))
check("guest cap: on_resize fired once", resized == [(1280, 720)], resized)
check("guest cap: no error", gct.error is None, gct.error)

# 5b. attaching an event loop later pokes with the stale frame
loop = asyncio.new_event_loop()


async def _wait_evt():
    await asyncio.wait_for(gct.event.wait(), 1.0)


gct.stop()                           # stop the probe-phase thread first
t0 = time.monotonic()
while gct.is_alive() and time.monotonic() - t0 < 1.5:
    time.sleep(0.02)
gct.start(loop)                      # bind loop AFTER the probe phase
try:
    loop.run_until_complete(_wait_evt())
    check("guest cap: loop attach pokes existing frame", True)
except Exception as e:  # noqa: BLE001
    check("guest cap: loop attach pokes existing frame", False, str(e))
loop.close()
gct.stop()

# 5c. segment restart: early-exit segments are rate-limited but DO
# re-spawn screenrecord (clean EOF is the --time-limit path)
pop2 = PopenCounter()
gct2 = gv.GuestCaptureThread(adb_addr="", connect_first=False, popen=pop2,
                             container_factory=lambda fh:
                             FakeContainer([FakeFrame(64, 48)]))
gct2.start()
t0 = time.monotonic()
while pop2.count < 3 and time.monotonic() - t0 < 6.0:
    time.sleep(0.02)
check("guest cap: segments restart after clean EOF (3 spawns)",
      pop2.count >= 3, pop2.count)
gct2.stop()

# 5d. failure: error surfaces, thread retries, stop() reaps it
pop3 = PopenCounter()
gct3 = gv.GuestCaptureThread(adb_addr="", connect_first=False, popen=pop3,
                             container_factory=lambda fh:
                             FakeContainer(err=RuntimeError("boom")))
gct3.start()
t0 = time.monotonic()
while gct3.error is None and time.monotonic() - t0 < 2.0:
    time.sleep(0.02)
check("guest cap: failure recorded with the cause",
      gct3.error is not None and "boom" in gct3.error, gct3.error)
check("guest cap: no frame on failure", not gct3.ready.is_set())
check("guest cap: still retrying after a failure", pop3.count >= 1
      and gct3.is_alive())
gct3.stop()

# 5e. stream-head diagnostics: adb error text lands in the message
def _err_factory(fh):
    fh.read(64)          # simulate av consuming the head before failing
    raise ValueError("Invalid data found when processing input")


pop4 = PopenCounter(stdout=b"error: device offline\r\n")
gct4 = gv.GuestCaptureThread(
    adb_addr="", connect_first=False, popen=pop4,
    container_factory=_err_factory)
gct4.start()
t0 = time.monotonic()
while gct4.error is None and time.monotonic() - t0 < 2.0:
    time.sleep(0.02)
check("guest cap: adb error text quoted in the diagnostic",
      gct4.error and "stream head: error: device offline" in gct4.error
      and "CR/LF" in gct4.error, gct4.error)
gct4.stop()

# 5f. restartable: start() after stop() spawns a fresh segment
pop5 = PopenCounter()
gct5 = gv.GuestCaptureThread(adb_addr="", connect_first=False, popen=pop5,
                             container_factory=lambda fh:
                             FakeContainer([FakeFrame(32, 16)]))
gct5.start()
check("guest cap: restart — first phase ready", gct5.ready.wait(3.0))
gct5.stop()
t0 = time.monotonic()
while gct5.is_alive() and time.monotonic() - t0 < 1.5:
    time.sleep(0.02)
before = pop5.count
gct5.start()                          # thread was reaped -> new thread
check("guest cap: restart — new frame after restart",
      gct5.frame is not None and gct5.frame[1] == 32 and pop5.count > before,
      (before, pop5.count))
gct5.stop()

# ── report ──────────────────────────────────────────────────────────────
print()
print(f"guest-video plane: {len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
    sys.exit(1)
