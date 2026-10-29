#!/usr/bin/env python3
"""
guest_video.py — guest-side video capture for the LDPlayer / Android path.

WHY THIS EXISTS
---------------
The original OSLink Windows client streams the LDPlayer guest from INSIDE
the guest: it pushes an embedded scrcpy fork ("ac_server",
com.wujie.aircontrol) over ADB and reads the display compositor's output
(docs/OSLINK_WINDOWS_ANALYSIS.md). Window overlap, focus and even
minimize state on the host are irrelevant — the stream is the guest's
framebuffer, not a screenshot of a host window region.

The replica's first cut cropped the LDPlayer *window* off the host
desktop with mss instead (fast to build, but occlusion-sensitive: cover
the window and the viewer sees the covering window). This module is the
correct architecture, using only stock tools — no server binary to ship:

    `adb exec-out screenrecord --output-format=h264 -`

streams a raw Annex-B H.264 elementary stream of the guest display to
stdout (binary-safe through `exec-out`). PyAV decodes it into BGRA
frames with the exact same slot/event interface as CaptureThread, so
ScreenTrack (and the multi-view + ROI planes) consume either source
without knowing the difference.

Trade-offs vs the original's scrcpy fork (documented, deliberate):
  * `screenrecord` caps a single run at 180 s — we restart segments
    every 170 s (a ~0.5 s freeze at each seam, no frame loss).
  * latency is a few hundred ms higher than a scrcpy socket.
  * audio is not captured (the desktop path doesn't either).

Helpers are pure (screenrecord_argv, pick_record_size, looks_like_annexb)
so they are unit-testable without a device — tests/test_guest_video.py.
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import threading
import time

log = logging.getLogger("guest_video")

# Import the adb plumbing from the sibling input-plane module. When this
# file is loaded standalone (tests load it via importlib spec; tools/ run
# it directly), the plain import fails and we add our own dir to sys.path.
try:
    from ldplayer import Adb, find_adb_bin
except ImportError:  # pragma: no cover — import bootstrap only
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from ldplayer import Adb, find_adb_bin


# ───────────────────────── pure helpers (unit-tested) ──────────────────

def screenrecord_argv(adb_bin: str, addr: str, size=None,
                      bit_rate: int = 8_000_000, time_limit: int = 170):
    """Build the guest-capture command line.

    `adb [-s addr] exec-out screenrecord --output-format=h264
     --bit-rate N --time-limit S [--size WxH] -`

    The trailing `-` makes screenrecord write the elementary stream to
    stdout instead of an .mp4 in /sdcard (binary-safe via `exec-out`,
    unlike `adb shell`). `--size` is only passed when we want the guest
    to pre-scale (screenrecord's scaler runs on the guest, cheaper than
    decoding full size just to downscale on the host).
    """
    argv = [adb_bin] + (["-s", addr] if addr else []) + [
        "exec-out", "screenrecord", "--output-format=h264",
        "--bit-rate", str(int(bit_rate)),
        "--time-limit", str(int(time_limit))]
    if size:
        argv += ["--size", "%dx%d" % (int(size[0]), int(size[1]))]
    argv.append("-")
    return argv


def pick_record_size(gw, gh, max_width):
    """Guest size -> `--size WxH` for screenrecord, or None = native.

    Only downscale (never upscale), keep dimensions even (H.264 4:2:0),
    preserve aspect. Returns None when the guest is unknown, fits, or
    the math degenerates.
    """
    if not gw or not gh or not max_width:
        return None
    gw, gh, mw = int(gw), int(gh), int(max_width)
    if gw <= mw:
        return None
    tw = mw - (mw % 2)
    th = int(round(gh * tw / gw))
    th -= th % 2
    if tw < 2 or th < 2:
        return None
    return tw, th


def looks_like_annexb(head: bytes) -> bool:
    """True if the first bytes look like an Annex-B H.264 start code
    (00 00 01 / 00 00 00 01). Used to classify a failed capture: adb
    error text or CR/LF-mangled output instead of a video stream."""
    h = bytes(head or b"")[:8]
    for zeros in (2, 3):
        if h[:zeros + 1] == b"\x00" * zeros + b"\x01":
            return True
    return False


# ───────────────────────── capture thread ──────────────────────────────

class _PeekReader:
    """read()-only file wrapper that remembers the first bytes of the
    stream. PyAV only needs read(); the head is kept purely for error
    reporting (adb errors come back as plain text on stdout)."""

    def __init__(self, fh, keep: int = 32):
        self._fh = fh
        self.head = b""
        self._keep = keep

    def read(self, n=-1):
        data = self._fh.read(n)
        if data and len(self.head) < self._keep:
            self.head += bytes(data)[:self._keep - len(self.head)]
        return data


class GuestCaptureThread:
    """Streams the Android guest display over ADB; CaptureThread-shaped.

    Interface contract (duck-typed, consumed by ScreenTrack/ROI/session):
      .frame  — (bgra ndarray, w, h, ts) latest-slot, replaced atomically
      .event  — asyncio.Event poked (thread-safe) on every new frame
      .w/.h   — current frame dimensions
      .start(loop) / .stop()  — idempotent, restartable
      .on_resize(w, h)        — called on first frame + dimension changes
      .ready  — threading.Event set once the FIRST frame is decoded
                (startup probe; lets __main__ fall back to window capture
                if screenrecord can't produce frames on this guest)

    Lifecycle: one daemon thread runs consecutive `screenrecord` segments
    (each capped at `time_limit` s by design — 180 s is screenrecord's
    hard limit). A segment that ends cleanly (EOF at the cap) restarts
    immediately; a segment that fails retries with backoff (1 s doubling
    to 5 s). stop() kills the subprocess and joins promptly.
    """

    def __init__(self, adb_addr: str = "127.0.0.1:5555", adb_bin: str = None,
                 size=None, bit_rate: int = 8_000_000,
                 time_limit: float = 170.0, connect_first: bool = True,
                 popen=None, container_factory=None):
        self.bin = find_adb_bin(adb_bin)
        self.addr = adb_addr or ""
        self.size = size                  # (w, h) or None = guest-native
        self.bit_rate = int(bit_rate)
        self.time_limit = int(max(10, min(180, time_limit)))
        # test seams: subprocess.Popen / av.open stand-ins
        self._popen = popen or subprocess.Popen
        self._open_container = container_factory or self._default_open
        # CaptureThread-compatible surface
        self.frame = None
        self.event = None                 # asyncio.Event (lazy — see start)
        self.w = self.h = 0
        self.on_resize = None
        self.on_region = None             # never used for guest capture
        self.region = None
        self.ready = threading.Event()    # first decoded frame
        self.error = None                # last failure text
        self.segments = 0
        self._loop = None
        self._running = False
        self._thread = None
        self._proc = None
        self._proc_lock = threading.Lock()
        if connect_first and self.addr:
            try:
                Adb(self.addr, self.bin).connect()
            except Exception as e:  # noqa: BLE001
                log.debug("adb connect (guest video): %s", e)

    # -- lifecycle ----------------------------------------------------------

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, loop=None):
        """Start the pump thread (idempotent). `loop` is bound whenever
        supplied so a thread started during the startup PROBE (loop=None,
        poke via `ready` only) can later be attached to the agent's event
        loop without restarting."""
        if loop is not None:
            self._loop = loop
            if self.event is None:
                self.event = asyncio.Event()
                if self.frame is not None:   # already streaming: wake waiters
                    try:
                        loop.call_soon_threadsafe(self.event.set)
                    except RuntimeError:
                        pass
        if self.is_alive():
            return
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="guest-video")
        self._thread.start()

    def stop(self):
        self._running = False
        with self._proc_lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    # -- internals -----------------------------------------------------------

    @staticmethod
    def _default_open(fh):
        import av
        return av.open(fh, format="h264")

    def _run(self):
        fails = 0
        while self._running:
            t0 = time.monotonic()
            try:
                ok = self._pump_segment()
                if not ok or not self._running:
                    break
                self.segments += 1
                fails = 0
                ran = time.monotonic() - t0
                if ran < 10.0:
                    # A segment is supposed to run for `time_limit` seconds.
                    # One that ends within seconds means the guest's
                    # screenrecord exited early (crashed, encoder error) —
                    # rate-limit the restart so we never spin-loop.
                    log.warning("guest video: segment #%d ended after only "
                                "%.1f s — restarting in 1 s",
                                self.segments, ran)
                    self._sleep(1.0)
                else:
                    log.info("guest video: screenrecord segment #%d reached "
                             "its time limit — restarting (seamless except "
                             "~0.5 s freeze)", self.segments)
            except Exception as e:  # noqa: BLE001 — logged, retried
                if not self._running:
                    break
                fails += 1
                delay = min(5.0, 1.0 * (1 << min(fails - 1, 3)))
                log.warning("guest video: %s — retry %d in %.1f s",
                            e, fails, delay)
                self._sleep(delay)

    def _sleep(self, seconds: float):
        t = time.monotonic()
        while self._running and time.monotonic() - t < seconds:
            time.sleep(0.05)

    def _pump_segment(self):
        """One screenrecord run: spawn, decode until EOF, publish frames.

        Returns True when the segment ended cleanly (time-limit EOF) so
        _run starts the next one; False when we were stopped. Raises on
        capture failure with a self-diagnostics-rich message (adb error
        text / CR-mangling detection / stderr tail)."""
        argv = screenrecord_argv(self.bin, self.addr, self.size,
                                 self.bit_rate, self.time_limit)
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        proc = self._popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           creationflags=flags)
        with self._proc_lock:
            self._proc = proc
        peek = _PeekReader(proc.stdout)
        container = None
        try:
            container = self._open_container(peek)
            for frame in container.decode(video=0):
                if not self._running:
                    return False
                self._publish(frame)
            return True
        except Exception as e:  # noqa: BLE001
            if not self._running:
                return False
            self.error = self._diagnose(peek, proc, e)
            raise RuntimeError(self.error) from e
        finally:
            with self._proc_lock:
                self._proc = None
            for fh in (container, proc.stdout, proc.stderr):
                try:
                    if fh is not None:
                        fh.close()
                except Exception:  # noqa: BLE001
                    pass
            if proc.poll() is None:
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass

    def _diagnose(self, peek: _PeekReader, proc, exc) -> str:
        """Turn a decode failure into a pasteable, actionable message."""
        detail = str(exc) or exc.__class__.__name__
        head = peek.head
        if head and not looks_like_annexb(head):
            text = head.decode("utf-8", "replace").strip()
            if text:
                detail += " — stream head: " + text[:160]
            if b"\r\n" in head:
                detail += (" (CR/LF corruption — your adb is too old for "
                           "binary exec-out; update platform-tools)")
        if b"\r\n" not in head and proc.poll() is not None:
            try:
                err = (proc.stderr.read() or b"").decode(
                    "utf-8", "replace").strip()
                if err:
                    detail += " — screenrecord: " + err[:200]
            except Exception:  # noqa: BLE001
                pass
        if "not found" in detail.lower():
            detail += (" — this guest has no screenrecord binary "
                       "(Android < 4.4?)")
        return detail

    def _publish(self, frame):
        """Latest-slot publish: bgra ndarray + dimension tracking + poke."""
        try:
            img = frame.reformat(format="bgra")
        except Exception:  # noqa: BLE001 — already bgra or exotic
            img = frame
        try:
            arr = img.to_ndarray()
        except Exception:  # noqa: BLE001
            return
        w, h = int(img.width), int(img.height)
        if w < 2 or h < 2:
            return
        self.frame = (arr, w, h, time.monotonic())
        if (w, h) != (self.w, self.h):
            self.w, self.h = w, h
            if self.on_resize:
                try:      # plain int assigns — safe from the capture thread
                    self.on_resize(w, h)
                except Exception:  # noqa: BLE001
                    pass
        loop = self._loop
        if loop is not None and self.event is not None:
            try:
                loop.call_soon_threadsafe(self.event.set)
            except RuntimeError:    # loop closed mid-shutdown
                pass
        if not self.ready.is_set():
            self.ready.set()
