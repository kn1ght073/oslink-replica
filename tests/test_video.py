#!/usr/bin/env python3
"""Video-plane tests: pacing, resolution guardrails, encoder tuning.

Run:  python3 test_video.py [path-to-controlled-dir]
These are timing-loose (>=25fps over a window) so they stay stable on
loaded CI machines, while still catching the "10 fps" class of regressions:
an unpaced or over-copying recv() cannot reach 30.
"""
import asyncio
import importlib.util
import sys
import threading
import time
from pathlib import Path

import numpy as np

AGENT = Path(sys.argv[1] if len(sys.argv) > 1 else
             Path(__file__).parent.parent / "controlled") / "agent.py"

spec = importlib.util.spec_from_file_location("agent_mod", AGENT)
agent = importlib.util.module_from_spec(spec)
sys.modules["agent_mod"] = agent
spec.loader.exec_module(agent)

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  [{extra}]"))


class FakeCap:
    """Stands in for CaptureThread: a real producer thread sets the event
    at 90 Hz (like the mss loop would), keeping the always-fresh frame."""
    def __init__(self, hz=90):
        self.event = None
        self.w, self.h = 100, 60
        self.frame = (np.zeros((60, 100, 4), dtype=np.uint8), 100, 60, 0.0)
        self._hz, self._running = hz, True
    def start(self, loop):
        self.event = asyncio.Event()
        def producer():
            while self._running:
                try:
                    loop.call_soon_threadsafe(self.event.set)
                except RuntimeError:   # loop closed — test case ended
                    return
                time.sleep(1.0 / self._hz)
        threading.Thread(target=producer, daemon=True).start()
    def stop(self):
        self._running = False


def timed_consume(track, seconds):
    async def go():
        track.cap = FakeCap()
        n = 0
        t0 = time.monotonic()
        while time.monotonic() - t0 < seconds:
            await track.recv()
            n += 1
        return n
    return asyncio.run(go())


# ── 1. default track paces at 30 fps ────────────────────────────────────
track = agent.ScreenTrack(fps=30, max_width=0)
n = timed_consume(track, 1.5)
check("30 fps pacing reached (>=25 observed)", 25 <= n <= 60, f"n={n}")

# ── 2. 60 fps target paces faster ────────────────────────────────────────
track = agent.ScreenTrack(fps=60, max_width=0)
n = timed_consume(track, 1.0)
check("60 fps pacing reached (>=48 observed)", 48 <= n <= 100, f"n={n}")

# ── 3. runtime quality setters clamp ─────────────────────────────────────
track = agent.ScreenTrack(fps=30, max_width=1920)
track.set_fps(60)
track.set_max_width(1280)
check("set_fps/set_max_width apply", track.fps == 60 and track.max_width == 1280)
track.set_fps(500)
track.set_max_width(1)
check("quality setters reject absurd values",
      track.fps == 60 and track.max_width == 1280)

# ── 4. odd dimensions are guarded before encode ─────────────────────────
track = agent.ScreenTrack(fps=30, max_width=0)
track.cap = FakeCap()
track.cap.frame = (np.zeros((61, 101, 4), dtype=np.uint8), 101, 61, 0.0)
f = asyncio.run(track.recv())
check("odd sizes cropped to even", f.width == 100 and f.height == 60,
      f"{f.width}x{f.height}")

# ── 5. max_width downscale path (bgra -> yuv420p via swscale) ────────────
track = agent.ScreenTrack(fps=30, max_width=64)
track.cap = FakeCap()                      # 100x60 source
f = asyncio.run(track.recv())
check("downscale: bgra -> yuv420p at target width",
      f.width == 64 and f.height == 38 and f.format.name == "yuv420p",
      f"{f.width}x{f.height} {f.format.name}")

# ── 6. pts strictly monotonic even with stalled capture timestamps ───────
track = agent.ScreenTrack(fps=30, max_width=0)
track.cap = FakeCap()
async def pts_run():
    prev = -1
    for _ in range(40):
        f = await track.recv()
        assert f.pts > prev, f"pts not monotonic: {f.pts} <= {prev}"
        prev = f.pts
asyncio.run(pts_run())
check("pts strictly monotonic under identical capture ts", True)

# ── 7. encoder tuning hooks work on this aiortc ──────────────────────────
import aiortc.codecs.h264 as h264
before = h264.DEFAULT_BITRATE
agent.tune_encoder_defaults(4_000_000, 60)
check("tune_encoder_defaults patches DEFAULT_BITRATE",
      h264.DEFAULT_BITRATE == 4_000_000)
check("tune_encoder_defaults raises MAX_FRAME_RATE for >30fps",
      h264.MAX_FRAME_RATE == 60)
agent.tune_encoder_defaults(before, 30)
check("tune restores values", h264.DEFAULT_BITRATE == before)

# apply_sender_bitrate on a real (pre-negotiation) pc must not raise
from aiortc import RTCPeerConnection
pc = RTCPeerConnection()
agent.apply_sender_bitrate(pc, 4_000_000)
check("apply_sender_bitrate safe pre-negotiation", True)
asyncio.run(pc.close())

# ── 8. encode-rate floor: 720p30 must be encodable on this machine ───────
#     (random noise is the worst case; real screen content is far cheaper)
from aiortc.codecs.h264 import H264Encoder
from av import VideoFrame
from fractions import Fraction
enc = H264Encoder()
arr = (np.random.rand(720, 1280, 4) * 255).astype(np.uint8)
t0 = time.perf_counter()
N = 45
for i in range(N):
    vf = VideoFrame.from_ndarray(arr, format="bgra")
    vf.pts, vf.time_base = i * 3000, Fraction(1, 90000)
    enc.encode(vf, force_keyframe=(i == 0))
dt = (time.perf_counter() - t0) / N
check(f"720p bgra encode floor 30fps (measured {1/dt:.0f} fps)", 1 / dt >= 30)

print()
print(f"video: {len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
