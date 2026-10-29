"""roi.py — ROI quality regions (task #16c): the fovea patch plane.

THE PROBLEM
    aiortc gives each video sender ONE encoder that quantizes the whole
    frame uniformly. At low bitrates (or when the base stream is downscaled
    by --max-width) small text under the cursor is unreadable — and the
    region under the cursor is exactly where the user is reading.

THE TRICK (per-MB QP is not reachable through PyAV, so:)
    Crop the region under the pointer from the LATEST captured frame at
    NATIVE resolution, JPEG-compress it (PyAV mjpeg — no new dependencies),
    and send it as an rc.Msg RoiPatch on a dedicated "roi" datachannel that
    is UNORDERED with maxPacketLifeTime=500 ms:
      * a stale patch is worthless — dropping beats retransmitting;
      * the ordered "control" channel is never head-of-line blocked by a
        10-40 KB patch in front of a queued input event;
      * the base video plane (H.264 or H.265) is completely untouched.

    The viewer composites patches onto a canvas overlay positioned over the
    rendered video rect for a short TTL. Patches ride a path that is 100-200
    ms faster than the video plane, so while the pointer dwells the fovea
    converges to a sharp, current image; the TTL bounds any "patch ahead of
    video" tearing on moving content.

CADENCE (zero traffic when idle — this is a background quality plane):
      move >= dead-zone (16 px)  -> patch now (rate-limited to 12/s)
      pointer dwelling           -> refresh every 250 ms
      idle > 2 s                 -> silence until the pointer moves again

MULTI-VIEW (#16a): one RoiStream per agent (there is one pointer — input is
    last-writer-wins), fanned out to every viewer's open roi channel.

HEADLESS: the frame source is a plain callable returning
    (ndarray HxWxC, w, h, ts) with C=4 (BGRA, the mss path) or C=3 (RGB24,
    the test pattern); tests therefore cover everything without a screen.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from fractions import Fraction

log = logging.getLogger("roi")

# defaults (seconds / pixels) — mirrors the module docstring
DEFAULTS = {
    "size": 320,          # patch edge in capture pixels
    "qscale": 3,          # mjpeg qscale (2 best .. 31 worst); 3 ~= JPEG q90
    "min_interval": 0.08,  # hard rate cap between patches
    "dwell": 0.25,        # refresh cadence while the pointer dwells
    "idle_timeout": 2.0,  # stop after this much pointer idleness
    "deadzone": 16.0,     # px of pointer travel that forces a fresh patch
}


class RoiStream:
    """Watches the pointer, crops the fovea, emits RoiPatch dicts.

    Lives on the agent's asyncio loop; ``update_pointer`` is called from
    the datachannel message handler (same thread), the tick loop reads the
    latest capture through ``frame_source`` and calls ``emit(dict)`` for
    every patch that should go out. ``is_wanted`` (optional) gates the whole
    pipeline — the agent passes "any viewer's roi channel is open" so an
    idle room costs literally nothing.
    """

    def __init__(self, frame_source, emit, is_wanted=None,
                 size=DEFAULTS["size"], qscale=DEFAULTS["qscale"],
                 min_interval=DEFAULTS["min_interval"],
                 dwell=DEFAULTS["dwell"],
                 idle_timeout=DEFAULTS["idle_timeout"],
                 deadzone=DEFAULTS["deadzone"]):
        self._src = frame_source          # () -> (arr, w, h, ts) | None
        self._emit = emit                 # dict -> None
        self._wanted = is_wanted or (lambda: True)
        self.size = max(64, int(size))    # keep it a square, even
        self.size -= self.size % 2
        self.qscale = max(2, min(31, int(qscale)))
        self.min_interval = float(min_interval)
        self.dwell = float(dwell)
        self.idle_timeout = float(idle_timeout)
        self.deadzone = float(deadzone)

        self.nx = None                    # last pointer, normalized [0,1]
        self.ny = None
        self._last_move = -1e9            # monotonic() of last pointer update
        self._last_emit = -1e9
        self._last_center = None          # (px, py) the last patch covered
        self.running = True
        self.sent = 0                     # patches emitted (for logs/tests)

        self._jpeg = None                 # av CodecContext, re-keyed on size
        self._jpeg_size = None
        self._jpeg_pts = 0                  # mjpeg wants monotonic pts (PyAV
                                           # rejects a repeated pts with EINVAL)

    # ── pointer input (from the control plane) ──────────────────────────

    def update_pointer(self, nx: float, ny: float):
        """Normalized pointer position from a touch/wheel event."""
        self.nx = min(1.0, max(0.0, float(nx)))
        self.ny = min(1.0, max(0.0, float(ny)))
        self._last_move = time.monotonic()

    # ── jpeg encoding (PyAV mjpeg; contexts are per-size, re-keyed) ─────

    def _encode_jpeg(self, crop) -> bytes:
        import av
        h, w = crop.shape[0], crop.shape[1]
        if self._jpeg is None or self._jpeg_size != (w, h):
            self._jpeg = av.CodecContext.create("mjpeg", "w")
            self._jpeg.width = w
            self._jpeg.height = h
            self._jpeg.pix_fmt = "yuvj420p"
            self._jpeg.time_base = Fraction(1, 25)
            self._jpeg.options = {"qscale": str(self.qscale)}
            self._jpeg_size = (w, h)
        frame = av.VideoFrame.from_ndarray(
            crop, format="bgra" if crop.shape[2] == 4 else "rgb24")
        frame = frame.reformat(width=w, height=h, format="yuvj420p")
        self._jpeg_pts += 1
        frame.pts = self._jpeg_pts
        frame.time_base = Fraction(1, 25)
        out = b"".join(bytes(p) for p in self._jpeg.encode(frame))
        return out

    # ── the tick loop ───────────────────────────────────────────────────

    async def run(self):
        try:
            while self.running:
                await asyncio.sleep(1.0 / 60.0)
                try:
                    self.tick()
                except Exception as e:  # noqa: BLE001  — never kill the loop
                    log.debug("roi tick failed: %s", e)
        except asyncio.CancelledError:
            pass

    def tick(self) -> bool:
        """One decision step (exposed for tests). Returns True when a patch
        was emitted."""
        now = time.monotonic()
        if self.nx is None or not self._wanted():
            return False
        if now - self._last_move > self.idle_timeout:
            return False                       # idle — silence
        if now - self._last_emit < self.min_interval:
            return False                       # hard rate cap

        f = self._src()
        if not f:
            return False
        arr, w, h, ts = f
        if arr is None or w < 2 or h < 2:
            return False

        px = min(w - 1, max(0, int(self.nx * w)))
        py = min(h - 1, max(0, int(self.ny * h)))
        size = min(self.size, w, h)

        # due? dead-zone movement OR dwell-refresh cadence
        moved = (self._last_center is None or
                 math.hypot(px - self._last_center[0],
                            py - self._last_center[1]) >= self.deadzone)
        dwell_due = (now - self._last_emit) >= self.dwell
        if not (moved or dwell_due):
            return False

        # crop, clamped inside the frame, even-sized for yuvj420p
        x0 = max(0, min(w - size, px - size // 2))
        y0 = max(0, min(h - size, py - size // 2))
        size -= size % 2
        crop = arr[y0:y0 + size, x0:x0 + size]
        if crop.shape[0] < 2 or crop.shape[1] < 2:
            return False

        jpeg = self._encode_jpeg(crop)
        self._last_center = (px, py)
        self._last_emit = now
        self.sent += 1
        self._emit({
            "type": "roi_patch", "seq": self.sent,
            "x": int(x0), "y": int(y0), "w": int(size), "h": int(size),
            "jpeg": jpeg, "ts": ts,
        })
        return True

    def stop(self):
        self.running = False
