#!/usr/bin/env python3
"""
agent.py — CONTROLLED side (the machine being viewed/controlled).

Stack (all open source):
  * aiortc        — WebRTC peer: publishes the screen as a video track and
                    receives input events on the controller's RTCDataChannel
  * mss           — fast cross-platform screen capture
  * injection     — Windows: SendInput (ctypes)  |  macOS: pyautogui
                    Linux/X11: xdotool (testing fallback)
  * websockets    — signaling client for signaling_server.py

Video path mirrors the original app's data plane:
    capture -> VideoFrame -> aiortc H.264 encoder -> RTP/SRTP -> P2P -> viewer

Input path mirrors the original input plane:
    controller pointer [0,1] -> datachannel (JSON or rc.Msg protobuf) ->
    denormalize to pixels -> SendInput / pyautogui / xdotool injection

Multi-view (task #16a): one agent serves N controllers at once — every
controller gets its own peer connection + control datachannel, all fed
from ONE shared screen capture; input is last-writer-wins across
controllers (each controller keeps its own seq/ack space).

Run (Windows — the classic case, now 30 fps):
    pip install aiortc mss numpy av websockets
    python agent.py --server ws://<signaling-host>:8443 --room demo --token changeme-dev-token
    # smoother/sharper knobs: --fps 60 --bitrate 6000 --max-width 1920

Run (Windows — LDPlayer "accurate control" mode: video is streamed from
INSIDE the Android guest over adb screenrecord — window overlap/minimize
don't matter, exactly like the original's embedded scrcpy — and taps land
inside the guest via ADB with real multi-touch where the guest exposes a
touch evdev node; see docs/SETUP_LDPLAYER.md):
    python agent.py --server ws://<host>:8443 --room demo --ldplayer
    # equivalent manual flags: --window LDPlayer --input adb-evdev \
    #     --adb 127.0.0.1:5555      (--input adb = input-tap fallback)
    # --video window forces the old host-window crop (occlusion-sensitive)
    # --video guest forces screenrecord video even without --ldplayer

Run (macOS — first grant the terminal Screen Recording + Accessibility in
System Settings > Privacy & Security, then):
    pip install aiortc mss numpy av websockets pyautogui
    python agent.py --server ws://localhost:8443 --room demo

Run (Linux/X11, for testing — injection uses xdotool):
    python agent.py --server ws://... --room demo --token changeme-dev-token

No screen or just want to verify the pipeline?
    python agent.py --server ws://localhost:8443 --test-pattern

Video quality defaults: 30 fps at up to 1920 px, H.264 zerolatency @
4 Mbps (aiortc's 1 Mbps default is patched up — see tune_encoder_defaults).
The controller can also request lower quality via URL: /?w=1280&fps=30&bw=2500
(w=px width cap, bw=kbit/s) — the agent clamps it against its own limits.
"""
import argparse
import asyncio
import json
import logging
import os
import ssl
import sys
import threading
import time
from fractions import Fraction

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("agent")

try:
    import numpy as np
    from aiortc import RTCPeerConnection, RTCSessionDescription
    from aiortc.contrib.media import MediaStreamTrack
    from aiortc.mediastreams import MediaStreamError
    from aiortc.sdp import candidate_from_sdp
    from av import VideoFrame
except ImportError as e:
    sys.exit(f"missing dependency: {e}\n  pip install aiortc numpy av websockets")

import websockets

# Binary (protobuf) framing of the control datachannel — task #14. Pure
# Python, no deps; lives next to this file. If it cannot be imported the
# agent silently stays on the JSON protocol (full backward compatibility).
try:
    import rcpb
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import rcpb
    except ImportError:
        rcpb = None

# H.265 option (task #15) — registered lazily in main() when --codec h265.
# Import the module itself here so handle_offer can always call prefer_h265;
# it only mutates aiortc's registries when install() ran.
try:
    import h265
    from h265 import prefer_h265
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import h265
        from h265 import prefer_h265
    except ImportError:   # h265.py missing — the flag will fall back
        h265 = None

        def prefer_h265(pc):  # type: ignore[misc]
            return False

# Gamepad mapping (task #16b) — XInput snapshots from the control channel
# become local key events (android profile via the ADB path in --ldplayer
# mode, desktop profile through the normal key injector). Stdlib-only.
try:
    from gamepad import GamepadMapper
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        from gamepad import GamepadMapper
    except ImportError:
        GamepadMapper = None

# ROI quality regions (task #16c) — the fovea patch plane. Optional module
# in the same spirit as rcpb/h265: absent -> the agent just never opens the
# roi datachannel and everything else works unchanged.
try:
    from roi import RoiStream, DEFAULTS as ROI_DEFAULTS
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        from roi import RoiStream, DEFAULTS as ROI_DEFAULTS
    except ImportError:
        RoiStream = None

# Clipboard parity (task #18 polish) — CLIPBOARD_SET / CLIPBOARD_REQ impl.
# Absent -> the base no-op port (messages are accepted, nothing breaks).
try:
    from clip import ClipboardPort, make_port, truncate as clip_truncate
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        from clip import ClipboardPort, make_port, truncate as clip_truncate
    except ImportError:
        class ClipboardPort:                          # type: ignore[no-redef]
            def set_text(self, text): return False
            def get_text(self): return ""

        def make_port(): return ClipboardPort()

        def clip_truncate(t): return t

# ───────────────────────── input injection ─────────────────────────────
# Windows VK codes match the LDMessage.KeyEvent mapping (they ARE Windows
# virtual-key codes in the original protocol too).

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    ULONG_PTR = ctypes.POINTER(ctypes.c_ulong)

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                    ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                    ("dwExtraInfo", ULONG_PTR)]

    class _INPUTunion(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("union", _INPUTunion)]

    INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
    MOUSEEVENTF_MOVE = 0x0001
    MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
    MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
    MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x0020, 0x0040
    MOUSEEVENTF_WHEEL = 0x0800
    MOUSEEVENTF_HWHEEL = 0x1000
    MOUSEEVENTF_ABSOLUTE = 0x8000
    KEYEVENTF_KEYUP = 0x0002
    KEYEVENTF_UNICODE = 0x0004
    WHEEL_DELTA = 120

    def _make_dpi_aware():
        # physical pixels everywhere — keeps mss monitor coords and
        # GetWindowRect in the same (physical) coordinate space on HiDPI
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:  # noqa: BLE001
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:  # noqa: BLE001
                pass

    def find_window_client_rect(title_substr):
        """(x, y, w, h) of the first visible window whose title contains
        title_substr (case-insensitive), in screen coords, or None."""
        from ctypes import wintypes as _wt
        user32 = ctypes.windll.user32
        found = []

        @ctypes.WINFUNCTYPE(_wt.BOOL, _wt.HWND, _wt.LPARAM)
        def _cb(hwnd, _):
            if user32.IsWindowVisible(hwnd):
                n = user32.GetWindowTextLengthW(hwnd)
                if n > 0:
                    buf = ctypes.create_unicode_buffer(n + 1)
                    user32.GetWindowTextW(hwnd, buf, n + 1)
                    if title_substr.lower() in buf.value.lower():
                        found.append(hwnd)
                        return False
            return True

        user32.EnumWindows(_cb, 0)
        if not found:
            return None
        rect = _wt.RECT()
        user32.GetClientRect(found[0], ctypes.byref(rect))
        pt = _wt.POINT(rect.left, rect.top)
        user32.ClientToScreen(found[0], ctypes.byref(pt))
        return pt.x, pt.y, rect.right - rect.left, rect.bottom - rect.top

    def _send_mouse(flags, dx=0, dy=0, data=0):
        inp = INPUT(type=INPUT_MOUSE)
        inp.union.mi = MOUSEINPUT(dx, dy, data, flags, 0, None)
        ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    def _send_key(vk, flags=0, scan=0):
        inp = INPUT(type=INPUT_KEYBOARD)
        inp.union.ki = KEYBDINPUT(vk, scan, flags, 0, None)
        ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    class Injector:
        """Windows implementation: absolute mouse, VK keys, unicode text.

        move_abs maps the video's normalized [0,1] coords onto the capture
        REGION — the full screen by default, or the window's client rect
        when the video is a window crop (set_region, driven by the capture
        thread each grab) — so clicks land where the controller SEES them,
        not at the same coords on the whole desktop."""

        def __init__(self, screen_w, screen_h):
            self.w, self.h = int(screen_w), int(screen_h)
            u = ctypes.windll.user32
            self._scr_w = u.GetSystemMetrics(0) or int(screen_w) or 1920
            self._scr_h = u.GetSystemMetrics(1) or int(screen_h) or 1080
            self.x0, self.y0 = 0, 0
            self.span_w, self.span_h = self._scr_w, self._scr_h

        def resize(self, w, h):
            self.w, self.h = int(w), int(h)

        def set_region(self, x, y, w, h):
            """Capture-region origin/span in screen pixels (window crop)."""
            self.x0, self.y0 = int(x), int(y)
            self.span_w, self.span_h = max(2, int(w)), max(2, int(h))

        def move_abs(self, nx, ny):
            x, y = abs_mouse_xy(nx, ny, self.x0, self.y0,
                                self.span_w, self.span_h,
                                self._scr_w, self._scr_h)
            _send_mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE, x, y)

        def button(self, which, down):
            f = {"left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
                 "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
                 "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP)}[which]
            _send_mouse(f[0] if down else f[1])

        def wheel(self, dy, dx):
            # convention: dy>0 = scroll down, dx>0 = scroll right
            if dy:
                _send_mouse(MOUSEEVENTF_WHEEL, data=int(-dy * WHEEL_DELTA))
            if dx:
                _send_mouse(MOUSEEVENTF_HWHEEL, data=int(dx * WHEEL_DELTA))

        def key(self, vk, down, unicode=False):
            if unicode:
                self.text(chr(vk) if isinstance(vk, int) else vk)
            else:
                _send_key(vk, 0 if down else KEYEVENTF_KEYUP)

        def text(self, s):
            # KEYEVENTF_UNICODE path — the IME-equivalent on Windows
            for ch in s:
                _send_key(0, KEYEVENTF_UNICODE, ord(ch))
                _send_key(0, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, ord(ch))

    _make_dpi_aware()

elif sys.platform == "darwin":
    # macOS — pyautogui (CoreGraphics/Quartz events under the hood).
    # Needs: System Settings > Privacy & Security > Accessibility (input)
    # and Screen Recording (capture) granted to your terminal app.
    try:
        import pyautogui
    except ImportError:
        sys.exit("on macOS run:  pip install pyautogui\n"
                 "(plus grant Accessibility + Screen Recording to your terminal)")

    pyautogui.PAUSE = 0        # no artificial sleeps between events
    pyautogui.FAILSAFE = False # remote cursor may visit screen corners

    VK_TO_PA = {8: "backspace", 9: "tab", 13: "enter", 16: "shift", 17: "ctrl",
                18: "option", 20: "capslock", 27: "esc", 32: "space",
                33: "pageup", 34: "pagedown", 35: "end", 36: "home",
                37: "left", 38: "up", 39: "right", 40: "down",
                45: "insert", 46: "delete", 91: "command", 92: "command",
                93: "menu", 144: "numlock", 145: "scrolllock"}
    VK_TO_PA.update({0x6A: "multiply", 0x6B: "plus", 0x6D: "minus",
                     0x6E: "decimal", 0x6F: "divide"})
    for _i in range(1, 13):
        VK_TO_PA[0x6F + _i] = f"f{_i}"

    class Injector:
        """macOS implementation: normalized mouse, named keys, typewrite."""

        def __init__(self, screen_w, screen_h):
            self.w, self.h = int(screen_w), int(screen_h)

        def resize(self, w, h):
            self.w, self.h = int(w), int(h)

        def move_abs(self, nx, ny):
            x = int(max(0.0, min(1.0, nx)) * (self.w - 1))
            y = int(max(0.0, min(1.0, ny)) * (self.h - 1))
            try:
                pyautogui.moveTo(x, y, _pause=False)
            except Exception as e:  # noqa: BLE001
                log.debug("moveTo failed: %s", e)

        def button(self, which, down):
            try:
                (pyautogui.mouseDown if down else pyautogui.mouseUp)(
                    button=which, _pause=False)
            except Exception as e:  # noqa: BLE001
                log.debug("button failed: %s", e)

        def wheel(self, dy, dx):
            # convention: dy>0 = scroll down, dx>0 = scroll right
            try:
                if dy:
                    pyautogui.scroll(int(-dy), _pause=False)
                if dx:
                    pyautogui.hscroll(int(dx), _pause=False)
            except Exception as e:  # noqa: BLE001
                log.debug("scroll failed: %s", e)

        def _name(self, vk):
            if vk in VK_TO_PA:
                return VK_TO_PA[vk]
            if 48 <= vk <= 57 or 65 <= vk <= 90:
                return chr(vk).lower()
            return None

        def key(self, vk, down, unicode=False):
            if unicode:
                self.text(chr(vk) if isinstance(vk, int) else vk)
                return
            name = self._name(vk)
            if not name:
                return
            try:
                (pyautogui.keyDown if down else pyautogui.keyUp)(name)
            except Exception as e:  # noqa: BLE001
                log.debug("key %s failed: %s", name, e)

        def text(self, s):
            if s:
                try:
                    pyautogui.typewrite(s, interval=0, _pause=False)
                except Exception as e:  # noqa: BLE001
                    log.debug("typewrite failed: %s", e)

else:
    # Linux/X11 test fallback — xdotool injection, same interface.
    import shlex  # noqa: F401
    import subprocess

    class Injector:
        def __init__(self, screen_w, screen_h):
            self.w, self.h = int(screen_w), int(screen_h)

        def resize(self, w, h):
            self.w, self.h = int(w), int(h)

        def _xd(self, *args):
            try:
                subprocess.run(["xdotool", *args], check=True, timeout=2,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception as e:  # noqa: BLE001
                log.debug("xdotool failed: %s", e)

        def move_abs(self, nx, ny):
            x = int(max(0.0, min(1.0, nx)) * (self.w - 1))
            y = int(max(0.0, min(1.0, ny)) * (self.h - 1))
            self._xd("mousemove", str(x), str(y))

        def button(self, which, down):
            b = {"left": "1", "right": "3", "middle": "2"}[which]
            self._xd("mousedown" if down else "mouseup", b)

        def wheel(self, dy, dx):
            # convention: dy>0 = scroll down, dx>0 = scroll right
            if dy:
                self._xd("click", "--repeat", str(max(1, abs(int(dy)))),
                         "5" if dy > 0 else "4")
            if dx:
                self._xd("click", "--repeat", str(max(1, abs(int(dx)))),
                         "7" if dx > 0 else "6")

        def key(self, vk, down, unicode=False):
            if unicode:
                self.text(chr(vk) if isinstance(vk, int) else vk)
                return
            name = VK_TO_X.get(vk)
            if not name:
                if 48 <= vk <= 57 or 65 <= vk <= 90:
                    name = chr(vk)
                else:
                    return
            self._xd("keydown" if down else "keyup", name)

        def text(self, s):
            if s:
                self._xd("type", "--delay", "0", s)

    VK_TO_X = {13: "Return", 9: "Tab", 27: "Escape", 8: "BackSpace", 32: "space",
               37: "Left", 38: "Up", 39: "Right", 40: "Down", 46: "Delete", 36: "Home",
               35: "End", 33: "Prior", 34: "Next", 16: "Shift_L", 17: "Control_L",
               18: "Alt_L", 91: "Super_L", 92: "Super_R", 112: "F1", 113: "F2"}


# ───────────────────────── screen capture ─────────────────────────────

def abs_mouse_xy(nx, ny, x0, y0, span_w, span_h, scr_w, scr_h):
    """Normalized [0,1] coords within a capture REGION -> the 0..65535
    absolute space SendInput uses for the whole screen.

    (x0, y0) + (span_w, span_h) is the region's rect in screen pixels
    (the window's client rect when the video is a window crop; 0,0 +
    screen size otherwise, which reproduces the classic full-screen
    mapping). Pure so it is unit-tested cross-platform. """
    nx = min(1.0, max(0.0, float(nx)))
    ny = min(1.0, max(0.0, float(ny)))
    sw = max(1, int(scr_w))
    sh = max(1, int(scr_h))
    px = min(float(sw) - 1.0, max(0.0, x0 + nx * max(1, int(span_w) - 1)))
    py = min(float(sh) - 1.0, max(0.0, y0 + ny * max(1, int(span_h) - 1)))
    return int(px * 65535 / sw), int(py * 65535 / sh)


if sys.platform != "win32":
    def find_window_client_rect(title_substr):     # stub — Windows only
        return None


class CaptureThread:
    """Grabs the screen (or one window's client area) on a dedicated thread.

    The original's ScreenCaptureService ran its own capture loop and handed
    frames to the RTC layer; the RTC layer never owned capture. Same here:
    this thread is the sole user of its mss instance (mss instances are not
    thread-safe), it keeps ONLY the newest frame (latest-slot — a slow
    encoder can never build latency), and it pokes an asyncio.Event so
    recv() can pick frames up. On Windows a --window title crops to that
    window's client rect, refreshed on every grab so the window may move
    or resize live; in LDPlayer mode the crop is additionally fitted to
    the guest's aspect ratio so the video contains ONLY the Android
    content (no letterbox bars) and normalized coords map 1:1.
    """

    def __init__(self, monitor=1, window=None, guest_view=None):
        self.monitor_idx = monitor
        self.window_title = window
        self.guest_view = guest_view        # touch injector (gw/gh) or None
        self.frame = None                   # (bgra ndarray, w, h, ts)
        self.event = None                   # asyncio.Event (threadsafe set)
        self.on_resize = None
        self.on_region = None               # injector.set_region (host input
        self.region = None                  # + window crop); latest region
        self.w = self.h = 0
        self._running = False
        self._thread = None
        self._guest_checked = 0.0

    def start(self, loop):
        if self._thread is not None and self._thread.is_alive():
            return      # shared capture already running (multi-view #16a)
        self.event = asyncio.Event()
        self._running = True
        self._thread = threading.Thread(target=self._run, args=(loop,),
                                        daemon=True, name="capture")
        self._thread.start()

    def stop(self):
        self._running = False

    def _region(self, sct):
        mon = sct.monitors[min(self.monitor_idx, len(sct.monitors) - 1)]
        left, top = mon["left"], mon["top"]
        width, height = mon["width"], mon["height"]
        if self.window_title:
            rect = find_window_client_rect(self.window_title)
            if rect:
                left, top, width, height = rect
            else:
                log.debug("window %r not found — capturing full monitor",
                          self.window_title)
        if self.window_title and self.guest_view is not None:
            # fit the crop to the guest aspect ratio (rotation-aware:
            # guest size is re-queried every few seconds)
            now = time.monotonic()
            if now - self._guest_checked > 5.0:
                self._guest_checked = now
                try:
                    self.guest_view.refresh_guest_size()
                except Exception:  # noqa: BLE001
                    pass
            if self.guest_view.gw and self.guest_view.gh:
                from ldplayer import fit_rect_to_aspect
                left, top, width, height = fit_rect_to_aspect(
                    left, top, width, height,
                    self.guest_view.gw / self.guest_view.gh)
        # clamp to the monitor; mss explodes on empty/out-of-bounds regions
        width = max(2, min(width, mon["left"] + mon["width"] - left))
        height = max(2, min(height, mon["top"] + mon["height"] - top))
        self.region = (left, top, width, height)
        if self.on_region:      # keep host-input coordinate mapping fresh
            try:
                self.on_region(left, top, width, height)
            except Exception:  # noqa: BLE001
                pass
        return {"left": left, "top": top, "width": width, "height": height}

    def _run(self, loop):
        import mss
        period = 1.0 / 90.0          # grab hard; recv() paces the output
        with mss.mss() as sct:
            region = self._region(sct)
            if self.on_resize:
                loop.call_soon_threadsafe(self.on_resize,
                                          region["width"], region["height"])
            while self._running:
                t0 = time.monotonic()
                try:
                    region = self._region(sct)      # refresh window rect
                    shot = sct.grab(region)
                    buf = np.frombuffer(shot.raw, dtype=np.uint8)
                    frame = buf.reshape(shot.height, shot.width, 4)  # BGRA
                    self.frame = (frame, shot.width, shot.height,
                                  time.monotonic())
                    self.w, self.h = shot.width, shot.height
                    loop.call_soon_threadsafe(self.event.set)
                except Exception as e:  # noqa: BLE001
                    log.debug("capture: %s", e)
                    time.sleep(0.2)
                dt = period - (time.monotonic() - t0)
                if dt > 0:
                    time.sleep(dt)


class ScreenTrack(MediaStreamTrack):
    """Publishes the newest captured frame at a paced rate (default 30 fps).

    Frames go into PyAV as bgra and swscale does the colorspace conversion
    (and any downscale) in C — the numpy BGRA->RGB fancy-index reorder that
    capped the old pipeline at ~10 fps is gone, so 30 fps at 1080p is
    comfortable and 60 fps is reachable on decent hosts. Mirrors the
    original's custom-capture design: the RTC layer never owns capture.
    """

    kind = "video"

    def __init__(self, fps: int = 30, max_width: int = 1920, monitor: int = 1,
                 window=None, guest_view=None, cap: CaptureThread = None):
        super().__init__()
        self.fps = fps
        self.max_width = max_width
        # cap= shares ONE CaptureThread across N viewer tracks (multi-view
        # #16a): every track paces independently but reads the same
        # latest-slot frame (asyncio.Event.set wakes all waiters). Only the
        # owner stops the thread — a shared capture outlives its viewers.
        self._owns_cap = cap is None
        self.cap = cap if cap is not None else CaptureThread(
            monitor=monitor, window=window, guest_view=guest_view)
        self.on_resize = None
        self._last_pts = -1
        self._t0 = None
        self._slot = None
        self._sent = 0
        self._report_t = 0.0
        self._report_n = 0

    @property
    def w(self):
        return self.cap.w

    @property
    def h(self):
        return self.cap.h

    def set_fps(self, fps):
        if fps and 1 <= int(fps) <= 60:
            self.fps = int(fps)

    def set_max_width(self, mw):
        if mw and int(mw) >= 2:
            self.max_width = int(mw)

    async def recv(self):  # aiortc pulls frames here
        loop = asyncio.get_event_loop()
        if not hasattr(self, "_started"):
            self._started = True
            if getattr(self.cap, "on_resize", None) is None:
                self.cap.on_resize = self.on_resize
            self.cap.start(loop)
            self._report_t = time.monotonic()

        # 1) pace to the target fps (resync if we fell far behind)
        now = loop.time()
        if self._slot is None:
            self._slot = now
        if now - self._slot > 0.5:
            self._slot = now
        if self._slot > now:
            await asyncio.sleep(self._slot - now)
        self._slot += 1.0 / max(1, self.fps)

        # 2) newest frame available? (with a fresh capture it already is;
        #    first frame may take seconds on the guest-video path —
        #    screenrecord must boot MediaCodec on the emulator — so the
        #    wait is generous until the first frame ever arrives)
        try:
            await asyncio.wait_for(self.cap.event.wait(),
                                   timeout=8.0 if self.cap.frame is None
                                   else 1.0)
        except asyncio.TimeoutError:
            if self.cap.frame is None:
                raise MediaStreamError
        self.cap.event.clear()
        f = self.cap.frame
        if f is None:
            raise MediaStreamError
        arr, w, h, ts = f

        # odd sizes break yuv420p — drop the last row/col if needed
        if h % 2:
            arr, h = arr[:-1], h - 1
        if w % 2:
            arr, w = arr[:, :-1], w - 1

        video = VideoFrame.from_ndarray(arr, format="bgra")
        if self.max_width and w > self.max_width:
            tw = self.max_width - (self.max_width % 2)
            th = max(2, round(h * tw / w / 2) * 2)
            video = video.reformat(width=tw, height=th, format="yuv420p")

        if self._t0 is None:
            self._t0 = ts
        pts = int((ts - self._t0) * 90000)
        if pts <= self._last_pts:
            pts = self._last_pts + 1
        self._last_pts = pts
        video.pts = pts
        video.time_base = Fraction(1, 90000)

        # measured-fps heartbeat (5s cadence, matches the log style)
        self._sent += 1
        now2 = time.monotonic()
        if now2 - self._report_t >= 5.0:
            if self._report_n:
                fps = (self._sent - self._report_n) / (now2 - self._report_t)
                log.info("video: %dx%d -> %.1f fps sent", w, h, fps)
            self._report_t, self._report_n = now2, self._sent
        return video

    def stop(self):
        # sync on purpose: aiortc's rtcrtpsender calls track.stop() WITHOUT
        # awaiting (aiortc issue) — an async def here leaves an unawaited
        # coroutine warning on every viewer disconnect. All stop work is
        # synchronous anyway (flags + super().stop()).
        if self._owns_cap:
            self.cap.stop()
        super().stop()


# ───────────────────────── test pattern track ──────────────────────────
# Synthetic moving pattern (color bars + bouncing box + running clock) so
# the whole pipeline can be verified with no screen / no permissions.

_PALETTE = [(66, 133, 244), (219, 68, 55), (244, 180, 0),
            (15, 157, 88), (171, 71, 188), (0, 172, 193)]

_FONT = {  # 3x5 bitmaps, MSB left
    '0': (7, 5, 5, 5, 7), '1': (2, 6, 2, 2, 7), '2': (7, 1, 7, 4, 7),
    '3': (7, 1, 7, 1, 7), '4': (5, 5, 7, 1, 1), '5': (7, 4, 7, 1, 7),
    '6': (7, 4, 7, 5, 7), '7': (7, 1, 1, 1, 1), '8': (7, 5, 7, 5, 7),
    '9': (7, 5, 7, 1, 7), '.': (0, 0, 0, 0, 2), ' ': (0, 0, 0, 0, 0),
    's': (0, 0, 0, 0, 0)}


def _draw_text(img, text, x, y, scale=8, color=(255, 255, 255)):
    for ch in text:
        for ry, bits in enumerate(_FONT.get(ch, _FONT[' '])):
            for rx in range(3):
                if bits & (4 >> rx):
                    img[y + ry * scale:y + (ry + 1) * scale,
                        x + rx * scale:x + (rx + 1) * scale] = color
        x += 4 * scale
    return x


class PatternTrack(MediaStreamTrack):
    """Synthetic test source: gradient sweep + bouncing box + clock."""

    kind = "video"

    def __init__(self, fps: int = 30, w: int = 1280, h: int = 720,
                 roi_sink: dict = None):
        super().__init__()
        self.fps, self.w, self.h = fps, w, h
        self.on_resize = None
        # task #16c: the ROI plane needs a frame source even in test-pattern
        # mode — every pattern track stashes its latest rgb frame here (a
        # shared dict, so whichever viewer's track is alive feeds the one
        # RoiStream the agent owns).
        self.roi_sink = roi_sink
        self._queue = asyncio.Queue(maxsize=2)
        self._running = True

    async def next_timestamp(self):
        loop = asyncio.get_event_loop()
        wait = self._start + (len(self._timestamps) + 1) / self.fps
        delay = wait - loop.time()
        if delay > 0:
            await asyncio.sleep(delay)
        self._timestamps.append(loop.time())
        return self._timestamps[-1]

    async def run(self):
        loop = asyncio.get_event_loop()
        self._start = loop.time()
        self._timestamps = []
        if self.on_resize:
            self.on_resize(self.w, self.h)
        n = 0
        while self._running:
            t = n / self.fps
            img = np.zeros((self.h, self.w, 3), dtype=np.uint8)
            # colour bars with a slow brightness sweep
            bar = self.w // len(_PALETTE)
            for i, c in enumerate(_PALETTE):
                img[:, i * bar:(i + 1) * bar] = c
            sweep = int(60 + 60 * (n % 120) / 120)
            img = img.astype(np.int16)
            img += np.array([sweep // 3, sweep // 4, sweep // 5], np.int16)
            img = np.clip(img, 0, 255).astype(np.uint8)
            if self.roi_sink is not None:
                self.roi_sink["frame"] = (img, self.w, self.h, t)
            # bouncing white box (motion is what proves liveness/latency)
            bw = 140
            bx = int((self.w - bw) * (0.5 + 0.45 * np.sin(t * 1.3)))
            by = int((self.h - bw) * (0.5 + 0.45 * np.cos(t * 1.7)))
            img[by:by + bw, bx:bx + bw] = 255
            # running clock + frame counter (readable latency check)
            _draw_text(img, f"{t:07.2f}", 24, 24, scale=10)
            _draw_text(img, f"frame {n:06d}", 24, 96, scale=6,
                       color=(10, 10, 10))
            video = VideoFrame.from_ndarray(img, format="rgb24")
            pts = await self.next_timestamp()
            video.pts = int(pts * 90000)
            video.time_base = Fraction(1, 90000)
            try:
                self._queue.put_nowait(video)
            except asyncio.QueueFull:
                try:
                    self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                self._queue.put_nowait(video)
            n += 1

    async def recv(self):
        if not hasattr(self, "_task"):
            self._task = asyncio.ensure_future(self.run())
        return await self._queue.get()

    def stop(self):    # sync — see ScreenTrack.stop for why
        self._running = False
        super().stop()


# ───────────────────────── input message handling ──────────────────────

CLICK_DIST = 0.004  # normalized; below this a tap counts as a click


class InputHandler:
    """Applies normalized-coordinate input events to the local machine.

    Message format (JSON over the "control" datachannel):
      {"type":"touch","seq":N,"pointers":[{"id":0,"x":0.5,"y":0.5,
                                           "phase":"down","button":"left"}]}
      {"type":"wheel","seq":N,"x":..,"y":..,"dy":2,"dx":0}   # dy>0 = down
      {"type":"key","seq":N,"vk":13,"down":true,"unicode":false}
      {"type":"text","seq":N,"text":"hello"}

    `button` is optional (Android omits it -> "left"); the web controller
    sends "left"/"middle"/"right" and "none" for hover moves.
    """

    def __init__(self, injector: Injector, touch=None, pad_profile="auto",
                 on_pointer=None, clip: ClipboardPort = None):
        self.inj = injector
        self.touch = touch        # LDPlayer/Android touch injector, if any
        self.last_seq = -1
        self.missing = []
        self.count = 0
        # ROI quality plane (task #16c): every touch/wheel event knows where
        # the controller's pointer is — forward it so the agent can crop the
        # high-quality patch around it. Called with normalized (x, y).
        self.on_pointer = on_pointer
        # Clipboard parity (task #18): the machine-global clipboard port.
        # The no-op base never raises — a headless box simply "has no text".
        self.clip = clip if clip is not None else ClipboardPort()
        # gamepad snapshots -> local key events (task #16b); profile is
        # picked by the agent's --pad-profile (auto: android with --ldplayer,
        # desktop otherwise). None only if gamepad.py is missing.
        self.pad = None
        if GamepadMapper is not None:
            self.pad = GamepadMapper(inj=injector, touch=touch,
                                     profile=pad_profile)

    def handle(self, raw: str):
        """Returns a list of reply messages (possibly empty)."""
        try:
            m = json.loads(raw)
        except json.JSONDecodeError:
            return []
        return self.handle_dict(m)

    def handle_dict(self, m: dict):
        """Dict entry point (JSON and protobuf frames normalize to this)."""
        t = m.get("type")
        seq = m.get("seq", 0)

        # loss detection exactly like MultiTouchRsp in the original protocol:
        # monotonic seq; gaps collected; acknowledged every 100 events.
        if isinstance(seq, int) and seq > 0:
            if self.last_seq >= 0 and seq > self.last_seq + 1:
                self.missing.extend(range(self.last_seq + 1, seq))
            self.last_seq = max(self.last_seq, seq)
            self.count += 1

        replies = []

        if t == "touch":
            pointers = m.get("pointers", [])
            if self.on_pointer is not None:
                # ROI plane: the pointer position rides along with every touch
                # event (hover moves included — they carry the position too)
                for p in pointers:
                    try:
                        self.on_pointer(float(p.get("x", 0)), float(p.get("y", 0)))
                    except Exception:  # noqa: BLE001
                        pass
            if self.touch is not None:
                # touchscreen semantics: events land inside the Android
                # guest (hover-only frames are meaningless there)
                real = [p for p in pointers
                        if not (p.get("button") == "none"
                                and p.get("phase") == "move")]
                if real:
                    self.touch.touch(real)
            else:
                for p in pointers:
                    x, y = float(p.get("x", 0)), float(p.get("y", 0))
                    phase = p.get("phase", "move")
                    btn = p.get("button", "left")
                    self.inj.move_abs(x, y)
                    if btn in ("left", "right", "middle"):
                        if phase == "down":
                            self.inj.button(btn, True)
                        elif phase in ("up", "cancel"):
                            self.inj.button(btn, False)
                    # phase "move" (or button "none") only positions the cursor
        elif t == "wheel":
            if self.on_pointer is not None:
                try:
                    self.on_pointer(float(m.get("x", 0.5)), float(m.get("y", 0.5)))
                except Exception:  # noqa: BLE001
                    pass
            if self.touch is not None:
                self.touch.scroll(float(m.get("x", 0.5)), float(m.get("y", 0.5)),
                                  float(m.get("dy", 0)))
            else:
                self.inj.wheel(float(m.get("dy", 0)), float(m.get("dx", 0)))
        elif t == "key":
            if self.touch is not None:
                self.touch.key(m.get("vk", 0), bool(m.get("down", True)))
            else:
                self.inj.key(m.get("vk", 0), bool(m.get("down", True)),
                             bool(m.get("unicode", False)))
        elif t == "text":
            if self.touch is not None:
                self.touch.text(m.get("text", ""))
            else:
                self.inj.text(m.get("text", ""))
        elif t == "clipboard_set":
            # controller pushes ITS clipboard to this machine (task #18)
            try:
                self.clip.set_text(clip_truncate(str(m.get("text", ""))))
            except Exception as e:  # noqa: BLE001
                log.debug("clipboard_set failed: %s", e)
        elif t == "clipboard_req":
            # controller pulls THIS machine's clipboard; reply on the same
            # channel (broken port -> empty text, never a hang)
            try:
                text = clip_truncate(self.clip.get_text())
            except Exception as e:  # noqa: BLE001
                log.debug("clipboard_req failed: %s", e)
                text = ""
            replies.append({"type": "clipboard", "text": text, "protocol": 1})
        elif t == "pad":
            # gamepad snapshot (task #16b) — XInput bitmap + triggers +
            # thumbs; the mapper diffs and injects transitions only
            if self.pad is not None:
                self.pad.apply(m)
        elif t == "hello":
            w = getattr(self.inj, "w", 0) or 1920
            h = getattr(self.inj, "h", 0) or 1080
            replies.append({"type": "screen_meta", "w": w, "h": h, "protocol": 1})

        # the original sends MultiTouchRsp every 100 input events
        if self.count and self.count % 100 == 0:
            replies.append({"type": "input_ack", "appliedSeq": self.last_seq,
                            "missing": self.missing[-20:], "protocol": 1})
        return replies


# ───────────────────────── encoder/bitrate tuning ─────────────────────

def tune_encoder_defaults(bitrate_bps: int, fps: int):
    """aiortc's H264Encoder hardcodes a 1 Mbps default and a 30 fps codec
    timebase, and its only adaptive path is REMB — which Chrome stopped
    sending (it now uses transport-cc, which aiortc ignores). Raise the
    module defaults BEFORE any encoder exists; apply_sender_bitrate() then
    lands the exact value on the negotiated sender. Same treatment for the
    optional H.265 encoder (controlled/h265.py)."""
    try:
        import aiortc.codecs.h264 as _h264
        _h264.DEFAULT_BITRATE = int(bitrate_bps)
        if fps and int(fps) > 30:
            _h264.MAX_FRAME_RATE = int(fps)
    except Exception as e:  # noqa: BLE001
        log.debug("encoder default tuning skipped: %s", e)
    try:
        import h265 as _h265
        _h265.DEFAULT_BITRATE = int(bitrate_bps)
        if fps and int(fps) > 30:
            _h265.MAX_FRAME_RATE = int(fps)
    except ImportError:
        pass
    except Exception as e:  # noqa: BLE001
        log.debug("h265 default tuning skipped: %s", e)


def apply_sender_bitrate(pc, bitrate_bps: int):
    """Set the negotiated sender's encoder target — the exact knob aiortc's
    REMB handler uses (H264Encoder.target_bitrate; the codec re-keys when
    the value changes by more than 10%)."""
    try:
        for t in pc.getTransceivers():
            enc = getattr(t.sender, "_RTCRtpSender__encoder", None)
            if enc is not None and hasattr(enc, "target_bitrate"):
                enc.target_bitrate = int(bitrate_bps)
    except Exception as e:  # noqa: BLE001
        log.debug("sender bitrate not applied: %s", e)


# ───────────────────────── WebRTC wiring ───────────────────────────────

class ViewerSession:
    """State for ONE connected controller (multi-view #16a: there are N).

    Everything per-viewer lives here: the RTCPeerConnection, its view
    track (own pacing/pts over the shared capture), the control
    datachannel, the protobuf-framing flag, its bitrate ceiling and its
    InputHandler — each controller has its OWN seq space, so acks and
    missing-lists never mix between controllers.
    """

    def __init__(self, pid: str):
        self.pid = pid
        self.pc: RTCPeerConnection = None
        self.track = None
        self.control = None
        self.roi = None          # fovea patch channel (task #16c)
        self.input_handler = None
        self.bitrate = 0
        self.pb = False   # protobuf framing negotiated (JSON until proven)


class AgentSession:
    """One agent connection: joins a room, serves N viewers at once.

    Multi-view (task #16a): every controller gets its own peer
    connection, control datachannel and input/ack state, all fanning
    out of ONE shared capture — a single mss grab loop whose latest
    frame every viewer's track reads and encodes independently.
    Offers are keyed by the signaling server's pid, so a second viewer
    joining (or an old one leaving) never disturbs the others. Input is
    last-writer-wins: any controller may inject; two controllers typing
    at once interleave on the machine like two local users would.

    ROI quality plane (task #16c): ONE RoiStream (there is one pointer —
    input is last-writer-wins) crops the fovea around the last pointer
    position and fans the patches out to every viewer's roi channel.
    """

    def __init__(self, ws, room, token, args, touch=None, guest_cap=None):
        self.ws = ws
        self.room = room
        self.token = token
        self.args = args
        self.touch = touch          # LDPlayer/Android touch injector
        self.guest_cap = guest_cap  # guest-side video (adb screenrecord);
        self.viewers = {}           # pid -> ViewerSession — both survive
        self.injector = None        # ONE injector — it is one machine  # reconnects
        self.shared_cap = None      # ONE capture — fans out to all tracks
        self.bitrate = int(getattr(args, "bitrate", 4000)) * 1000
        self.clip = make_port()    # ONE machine clipboard (task #18)
        # ROI patch plane: one stream, one shared pattern-frame sink
        self._pattern_roi = {}      # test-pattern mode frame stash
        self.roi = None            # RoiStream (lazy — see _start_roi)
        self._roi_task = None

    def _roi_frame(self):
        """Latest full-resolution frame for the fovea cropper: the shared
        capture (screen mode) or the pattern stash (test mode)."""
        if getattr(self.args, "test_pattern", False):
            return self._pattern_roi.get("frame")
        if self.shared_cap is not None:
            return self.shared_cap.frame
        return None

    def _roi_wanted(self):
        return any(v.roi is not None and v.roi.readyState == "open"
                   for v in self.viewers.values())

    def _emit_roi(self, patch: dict):
        """Fan one fovea patch out to every listening viewer, in that
        viewer's negotiated framing (binary rc.Msg or JSON+base64)."""
        import base64
        for v in list(self.viewers.values()):
            ch = v.roi
            if ch is None or ch.readyState != "open":
                continue
            try:
                if v.pb and rcpb is not None:
                    ch.send(rcpb.encode_msg(patch))
                else:
                    ch.send(json.dumps({
                        "type": "roi_patch", "seq": patch["seq"],
                        "x": patch["x"], "y": patch["y"],
                        "w": patch["w"], "h": patch["h"],
                        "jpegB64": base64.b64encode(patch["jpeg"]).decode("ascii")}))
            except Exception:  # noqa: BLE001 — one dead viewer must not stop the rest
                pass

    def _on_pointer(self, nx: float, ny: float):
        if self.roi is not None:
            self.roi.update_pointer(nx, ny)

    def _start_roi(self):
        """Lazy RoiStream creation + the 60 Hz tick task."""
        if self.roi is not None or RoiStream is None:
            return
        if not getattr(self.args, "roi", True):
            return
        self.roi = RoiStream(
            frame_source=self._roi_frame,
            emit=self._emit_roi,
            is_wanted=self._roi_wanted,
            size=getattr(self.args, "roi_size", 320),
            qscale=getattr(self.args, "roi_qscale", 3))
        self._roi_task = asyncio.ensure_future(self.roi.run())

    def _stop_roi(self):
        if self.roi is not None:
            self.roi.stop()
            self.roi = None
        if self._roi_task is not None:
            self._roi_task.cancel()
            self._roi_task = None

    def make_pc(self, v: ViewerSession) -> RTCPeerConnection:
        from aiortc import RTCConfiguration

        pc = RTCPeerConnection(configuration=RTCConfiguration(
            ice_servers_ice(self.args,
                            remote=getattr(self.args, "ice_servers_remote",
                                           None))))

        if self.args.test_pattern:
            v.track = PatternTrack(fps=self.args.fps,
                                   roi_sink=self._pattern_roi)
        else:
            # Guest-side video (--ldplayer with ADB up): stream the guest
            # display from INSIDE the guest — the original's architecture.
            # shared_cap is aliased to it so the ROI plane and the
            # stop-with-last-viewer lifecycle work unchanged; a later
            # viewer reuses the same object (start() restarts its thread).
            if self.guest_cap is not None:
                self.shared_cap = self.guest_cap
            elif self.shared_cap is None:
                self.shared_cap = CaptureThread(
                    monitor=self.args.monitor,
                    window=getattr(self.args, "window", None),
                    guest_view=self.touch)
            v.track = ScreenTrack(fps=self.args.fps,
                                  max_width=self.args.max_width,
                                  cap=self.shared_cap)
        if self.injector is None:
            self.injector = Injector(screen_w=v.track.w or 1920,
                                     screen_h=v.track.h or 1080)
        v.track.on_resize = self.injector.resize
        # Window-crop + HOST input (the ADB-less fallback): remap the
        # video's [0,1] pointer coords into the window's screen rect so
        # clicks land inside the LDPlayer window instead of at the same
        # normalized position on the whole desktop. Guest paths inject
        # inside Android and never need this.
        if (self.touch is None and self.shared_cap is not None
                and getattr(self.args, "window", None)
                and self.shared_cap is not self.guest_cap
                and hasattr(self.injector, "set_region")):
            self.shared_cap.on_region = self.injector.set_region
        # ONE persistent handler per viewer — its seq bookkeeping drives
        # the input_ack / missing-list feedback (like MultiTouchRsp), in
        # that viewer's own seq space.
        v.input_handler = InputHandler(
            self.injector, touch=self.touch,
            pad_profile=getattr(self.args, "pad_profile", "auto") or "auto",
            on_pointer=self._on_pointer, clip=self.clip)
        v.bitrate = self.bitrate
        pc.addTrack(v.track)

        # ROI quality plane (task #16c): a SECOND datachannel for the fovea
        # patches — unordered + maxPacketLifeTime so a stale patch is simply
        # dropped instead of retransmitted, and never blocks the ordered
        # input channel behind 10-40 KB of JPEG. Created by the agent
        # (answerer side); DCEP opens it in the browser as ondatachannel.
        if RoiStream is not None and getattr(self.args, "roi", True):
            v.roi = pc.createDataChannel("roi", ordered=False,
                                         maxPacketLifeTime=500)

        # The CONTROLLER creates the "control" datachannel in its offer;
        # we attach to it here — same as the original app, where the phone
        # owns the input channel.
        @pc.on("datachannel")
        def on_datachannel(channel):
            log.info("viewer %s datachannel: %s", v.pid, channel.label)
            v.control = channel

            @channel.on("open")
            def on_open():
                self._announce(v, channel)

            @channel.on("message")
            def on_message(raw):
                # Binary = one rc.Msg protobuf frame; string = JSON (v1).
                # Both are accepted on every message, so the switch-over
                # (and a peer that never negotiated) cannot lose input.
                if isinstance(raw, (bytes, bytearray, memoryview)):
                    if rcpb is None:
                        return
                    msg = rcpb.decode_msg(bytes(raw))
                    if msg is None:
                        log.debug("bad protobuf frame dropped")
                        return
                    if not v.pb:
                        v.pb = True
                        log.info("control channel: protobuf framing on")
                else:
                    try:
                        msg = json.loads(raw)
                    except json.JSONDecodeError:
                        msg = None
                if isinstance(msg, dict):
                    if msg.get("type") == "hello":
                        self._apply_hello(v, msg)
                    for reply in v.input_handler.handle_dict(msg):
                        try:
                            if v.pb and rcpb is not None:
                                channel.send(rcpb.encode_msg(reply))
                            else:
                                channel.send(json.dumps(reply))
                        except Exception:  # noqa: BLE001
                            pass

            # aiortc sets readyState="open" BEFORE emitting "datachannel",
            # so the "open" event may already have fired — announce now if so.
            if channel.readyState == "open":
                self._announce(v, channel)

        @pc.on("connectionstatechange")
        async def on_state():
            log.info("pc[%s] state: %s", v.pid, pc.connectionState)
            if pc.connectionState in ("failed", "closed"):
                await self._drop_viewer(v.pid)

        v.pc = pc
        self._start_roi()      # the fovea plane starts with the first viewer
        return pc

    def _apply_hello(self, v: ViewerSession, m):
        """Optional runtime quality hints from the controller (URL params
        ?w=&fps=&bw=). Clamped by the agent's own limits — a controller can
        only lower them, like the original where the phone picks the stream
        quality within the profile the host negotiated. Per-viewer: one
        viewer asking for 720p must not downgrade the others."""
        a = self.args
        if m.get("pb") and rcpb is not None and not v.pb:
            # controller speaks protobuf (remotecontrol.proto framing) —
            # everything we send from now on is binary rc.Msg frames; the
            # controller confirms by seeing its first binary frame from us
            v.pb = True
            log.info("control channel: viewer %s offered protobuf — using it",
                     v.pid)
        try:
            if m.get("mw"):
                v.track.set_max_width(min(int(m["mw"]), a.max_width))
            if m.get("fps"):
                v.track.set_fps(min(int(m["fps"]), a.fps))
            if m.get("bw"):
                v.bitrate = min(int(m["bw"]), a.bitrate * 1000)
                apply_sender_bitrate(v.pc, v.bitrate)
        except Exception as e:  # noqa: BLE001
            log.debug("hello quality hints ignored: %s", e)

    def _announce(self, v: ViewerSession, channel):
        """Announce screen size on channel open (the original's HELLO)."""
        meta = {"type": "screen_meta",
                "w": self.injector.w or 1920,
                "h": self.injector.h or 1080,
                "fps": self.args.fps, "protocol": 1}
        try:
            channel.send(json.dumps(meta))
        except Exception:  # noqa: BLE001
            pass
        print("[agent] viewer", v.pid, "connected —",
              f"{len(self.viewers)} viewer(s) live, streaming "
              f"{self.injector.w or '?'}x{self.injector.h or '?'}")

    async def _drop_viewer(self, pid):
        """Tear down ONE viewer's session; the shared capture dies only
        with the LAST viewer (the others keep streaming)."""
        v = self.viewers.pop(pid, None)
        if v is None:
            return
        # a controller that vanishes mid-hold must not leave its gamepad
        # keys stuck down on the machine — release everything it held
        if v.input_handler is not None and v.input_handler.pad is not None:
            try:
                v.input_handler.pad.zero_all()
            except Exception:  # noqa: BLE001
                pass
        if v.pc is not None:
            try:
                await v.pc.close()
            except Exception:  # noqa: BLE001
                pass
        if v.track is not None:
            try:
                v.track.stop()
            except Exception:  # noqa: BLE001
                pass
        print(f"[agent] viewer {pid} gone — {len(self.viewers)} watching")
        if not self.viewers and self.shared_cap is not None:
            self.shared_cap.stop()
            self.shared_cap = None

    async def close_pc(self):
        """Tear down ALL viewer sessions + the shared capture + the ROI
        plane (signaling lost / agent shutting down)."""
        for pid in list(self.viewers):
            await self._drop_viewer(pid)
        self._stop_roi()
        self.injector = None

    async def handle_offer(self, msg):
        # Offers are keyed by the sender's signaling pid: a NEW viewer adds
        # a session; a re-offer from the SAME viewer replaces only its own
        # session. Other viewers' streams keep running untouched.
        pid = msg.get("pid") or f"viewer-{len(self.viewers) + 1}"
        max_v = int(getattr(self.args, "max_viewers", 0) or 0)
        if max_v and pid not in self.viewers and len(self.viewers) >= max_v:
            # room full (#16a rest): answer with NO media (video transceivers
            # inactive) and a polite bye on the control channel — the viewer
            # sees a clean refusal instead of a timeout. Existing viewers are
            # never touched.
            await self._reject_viewer(msg, pid, "agent full")
            return
        if pid in self.viewers:
            log.info("new offer from %s — replacing that viewer's session", pid)
            await self._drop_viewer(pid)
        v = ViewerSession(pid)
        self.viewers[pid] = v
        pc = self.make_pc(v)
        sdp = msg["sdp"]
        await pc.setRemoteDescription(
            RTCSessionDescription(sdp["sdp"], sdp["type"]))
        if getattr(self.args, "codec", "h264") == "h265":
            if prefer_h265(pc):
                log.info("H.265 offered by controller — answering with HEVC")
            else:
                log.info("controller did not offer H.265 — using H.264")
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)
        apply_sender_bitrate(pc, v.bitrate)      # 1 Mbps default is too low
        await self.ws.send(json.dumps({
            "op": "sdp", "to": pid,
            "sdp": {"type": pc.localDescription.type,
                    "sdp": pc.localDescription.sdp}}))
        print(f"[agent] answered offer from {pid} "
              f"({len(self.viewers)} viewer(s) live) — waiting for media")

    async def _reject_viewer(self, msg, pid, reason):
        """Room-full path: negotiate, send media nowhere, say why, leave."""
        from aiortc import RTCConfiguration
        pc = RTCPeerConnection(configuration=RTCConfiguration(
            ice_servers_ice(self.args,
                            remote=getattr(self.args, "ice_servers_remote",
                                           None))))

        def _reap():
            asyncio.ensure_future(pc.close())

        @pc.on("datachannel")
        def on_datachannel(channel):
            def _say_bye():
                try:
                    channel.send(json.dumps(
                        {"type": "bye", "reason": reason, "protocol": 1}))
                except Exception:  # noqa: BLE001
                    pass
                print(f"[agent] rejected viewer {pid} — {reason} "
                      f"(--max-viewers {getattr(self.args, 'max_viewers', 0)})")
                try:
                    asyncio.get_running_loop().call_later(3.0, _reap)
                except RuntimeError:      # loop already gone
                    _reap()

            @channel.on("open")
            def on_open():
                _say_bye()

            # aiortc sets readyState="open" BEFORE emitting "datachannel",
            # so the "open" event may already have fired — say it now if so
            # (same guard as make_pc's control-channel announce).
            if channel.readyState == "open":
                _say_bye()

        @pc.on("connectionstatechange")
        async def on_state():
            if pc.connectionState in ("failed", "closed"):
                await pc.close()

        try:
            sdp = msg["sdp"]
            await pc.setRemoteDescription(
                RTCSessionDescription(sdp["sdp"], sdp["type"]))
            for t in pc.getTransceivers():      # no media for you
                if t.kind == "video":
                    t.direction = "inactive"
            answer = await pc.createAnswer()
            await pc.setLocalDescription(answer)
            await self.ws.send(json.dumps({
                "op": "sdp", "to": pid,
                "sdp": {"type": pc.localDescription.type,
                        "sdp": pc.localDescription.sdp}}))
        except Exception as e:  # noqa: BLE001
            log.debug("reject path failed: %s", e)
            try:
                await pc.close()
            except Exception:  # noqa: BLE001
                pass

    async def run(self):
        await self.ws.send(json.dumps({"op": "join", "role": "agent",
                                       "room": self.room, "token": self.token}))
        print(f"[agent] joined room '{self.room}' — waiting for controllers…")
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                op = msg.get("op")
                if op == "welcome":
                    remote = msg.get("ice_servers")
                    if remote:
                        self.args.ice_servers_remote = remote
                        urls = [u for e in remote for u in e.get("urls", [])]
                        log.info("server announced ice servers: %s", urls)
                    continue
                if op == "peer_joined":
                    log.info("sig: %s %s", op, msg.get("role", ""))
                    if msg.get("role") == "viewer":
                        print(f"[agent] viewer {msg.get('pid', '?')} in room "
                              f"— waiting for its offer")
                    continue
                if op == "peer_left":
                    log.info("sig: %s %s", op, msg.get("role", ""))
                    if msg.get("role") == "viewer":
                        await self._drop_viewer(msg.get("pid"))
                    continue
                if op == "sdp":
                    if msg.get("sdp", {}).get("type") == "offer":
                        await self.handle_offer(msg)
                    continue
                if op == "ice":
                    # relayed ICE carries the SENDER's pid — route it to
                    # that viewer's peer connection only.
                    cand = msg.get("candidate")
                    v = self.viewers.get(msg.get("pid"))
                    if cand and v is not None and v.pc is not None:
                        # browsers trickle JSON candidates ({candidate:
                        # "candidate:...", sdpMid, sdpMLineIndex}); aiortc
                        # wants an RTCIceCandidate — parse the SDP line.
                        if isinstance(cand, dict):
                            s = cand.get("candidate") or ""
                            if not s:
                                continue
                            c = candidate_from_sdp(
                                s.split(":", 1)[1] if s.startswith("candidate:") else s)
                            c.sdpMid = cand.get("sdpMid")
                            c.sdpMLineIndex = cand.get("sdpMLineIndex", 0)
                        else:
                            c = cand
                        await v.pc.addIceCandidate(c)
                    continue
                if op == "pong":
                    continue
        finally:
            await self.close_pc()


def parse_ice_server(spec: str, user: str = None, pwd: str = None) -> dict:
    """Parse an --ice-server spec into an RTCIceServer-shaped dict.

    Accepted forms:
      stun:host:port                        no credentials
      turn:host:port?transport=udp          credentials from --turn-user/--turn-pass
      turn:user:pass@host:port              inline credentials
    Returns {"urls": [..], "username": .., "credential": ..} (credential
    keys omitted when unknown) — the same shape the signaling server puts
    into welcome.ice_servers.
    """
    spec = spec.strip()
    scheme = spec.split(":", 1)[0].lower()
    if scheme not in ("stun", "turn", "turns"):
        raise ValueError(f"unsupported ice-server scheme: {spec!r}")
    entry = {"urls": [spec]}
    if "@" in spec and scheme in ("turn", "turns"):
        creds, _, hostpart = spec.rpartition("@")
        userinfo = creds.partition(":")[2]      # drop the "turn:" scheme
        u, _, p = userinfo.partition(":")
        if u:
            entry["username"] = u
            entry["credential"] = p
            entry["urls"] = [f"{scheme}:{hostpart}"]
    elif user and scheme in ("turn", "turns"):
        entry["username"] = user
        entry["credential"] = pwd or ""
    return entry


def ice_servers_ice(args, remote: list = None) -> list:
    """Final RTCIceServer list for make_pc.

    Merge order (first wins on duplicate urls):
      1. local flags: --ice-server (+ --turn-user/--turn-pass), --stun
      2. remote: the signaling server's welcome.ice_servers (TURN the
         operator deployed) — used only for urls not seen locally
    """
    from aiortc import RTCIceServer

    merged, seen = [], set()
    for spec in (getattr(args, "ice_server", None) or []):
        try:
            e = parse_ice_server(spec, getattr(args, "turn_user", None),
                                 getattr(args, "turn_pass", None))
        except ValueError as exc:
            log.warning("%s — ignoring", exc)
            continue
        u = tuple(e["urls"])
        if u not in seen:
            seen.add(u)
            merged.append(e)
    for u in (args.stun or []):
        if (u,) not in seen:
            seen.add((u,))
            merged.append({"urls": [u]})
    for e in (remote or []):
        if not isinstance(e, dict) or not e.get("urls"):
            continue
        u = tuple(e["urls"])
        if u not in seen:
            seen.add(u)
            merged.append({"urls": list(e["urls"]),
                           "username": e.get("username"),
                           "credential": e.get("credential")})
    if not merged:
        merged = [{"urls": ["stun:stun.l.google.com:19302"]}]
    return [RTCIceServer(urls=e["urls"], username=e.get("username"),
                         credential=e.get("credential")) for e in merged]


def agent_ssl_context(args):
    """Client TLS for wss:// signaling.

    * --tls-ca <pem>      trust exactly that CA/cert (self-signed pinning)
    * --tls-insecure      accept any cert — dev only, loud warning
    * default: system CA store (Let's Encrypt etc. just work)
    ws:// URLs get None (plaintext, loopback dev).
    """
    if not str(args.server).lower().startswith("wss://"):
        return None
    ctx = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH)
    if args.tls_ca:
        ctx.load_verify_locations(args.tls_ca)
        log.info("tls: pinning CA from %s", args.tls_ca)
    elif args.tls_insecure:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        log.warning("tls: CERT VERIFICATION DISABLED (--tls-insecure) — "
                    "anyone between you and the server can impersonate it")
    return ctx


def backoff_delays(base: float = 1.0, factor: float = 1.7,
                    cap: float = 30.0):
    """Infinite reconnect-delay ladder: base, base*factor, ... capped.

    Pure and deterministic (no jitter HERE) so tests can assert the exact
    sequence; main_async multiplies each run by a ±20% random spread so a
    fleet of agents doesn't stampede the server in lockstep. After a
    connection has been STABLE for a while, the caller resets the ladder."""
    d = float(base)
    while True:
        yield d
        d = min(d * factor, cap)


async def main_async(args, touch=None, guest_cap=None):
    """Agent entry: connect to signaling, serve viewers, and REJOIN forever.

    Task #18 polish (reconnect backoff tuning): the old loop was 60 fixed
    1-second attempts to REACH the server, and any mid-session WebSocket
    drop ended the process. Now:
      * reaching the server: exponential backoff (1s -> 1.7x -> 30s cap,
        +-20% jitter) with unlimited attempts — the agent is a service;
      * mid-session loss: close viewers cleanly and rejoin the room on the
        same backoff ladder (fresh AgentSession per connection; the LDPlayer
        touch injector SURVIVES reconnects — it owns the ADB connection);
      * a connection that lasted >= 60 s resets the ladder (the server was
        healthy, whatever failed was a blip).

    touch and guest_cap (the LDPlayer adb plane and the guest-side video
    capture) are created ONCE in __main__ and passed to every session —
    they own their ADB connection / screenrecord pipe and survive
    reconnects; a fresh session only rebuilds WebRTC state.
    """
    import random

    def _jitter(d):
        return d * random.uniform(0.8, 1.2)

    ladder = backoff_delays()
    while True:
        t0 = time.monotonic()
        try:
            ws = await websockets.connect(args.server, max_size=1 << 20,
                                          open_timeout=10,
                                          ssl=agent_ssl_context(args))
        except (OSError, asyncio.TimeoutError):
            delay = _jitter(next(ladder))
            log.info("signaling server not reachable — retrying in %.1fs",
                     delay)
            await asyncio.sleep(delay)
            continue
        try:
            await AgentSession(ws, args.room, args.token, args,
                               touch=touch, guest_cap=guest_cap).run()
        except Exception as e:  # noqa: BLE001 — log, rejoin, never die
            log.warning("agent session ended: %s", e)
        finally:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass
        # the session ran its course — if it was stable, start the ladder over
        if time.monotonic() - t0 >= 60.0:
            ladder = backoff_delays()
        delay = _jitter(next(ladder))
        log.info("signaling lost — rejoining room '%s' in %.1fs",
                 args.room, delay)
        await asyncio.sleep(delay)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="controlled side of the replica")
    ap.add_argument("--server", required=True, help="ws://host:8443")
    ap.add_argument("--room", default="demo")
    ap.add_argument("--token", default="changeme-dev-token")
    ap.add_argument("--fps", type=int, default=30,
                    help="target frame rate (default 30; 60 needs a strong "
                         "host and --bitrate headroom)")
    ap.add_argument("--bitrate", type=int, default=4000,
                    help="H.264 ceiling in kbps (default 4000; 1080p30 wants "
                         ">=3000, 720p60 >=4000, 720p30 >=1500)")
    ap.add_argument("--max-width", type=int, default=1920,
                    help="downscale capture before encode (0 = native). "
                         "Retina Macs capture 2x — keep this at 1920.")
    ap.add_argument("--monitor", type=int, default=1,
                    help="mss monitor index (1 = primary)")
    ap.add_argument("--window", default=None,
                    help="crop capture to a window whose title contains this "
                         "string (e.g. \"LDPlayer\") instead of the monitor")
    ap.add_argument("--input", default="auto",
                    choices=["auto", "adb", "adb-evdev", "win32"],
                    help="injection backend: auto = platform default "
                         "(SendInput/pyautogui/xdotool); adb / adb-evdev = "
                         "inject into an Android guest over ADB "
                         "(LDPlayer mode — see controlled/ldplayer.py); "
                         "win32 = PostMessage mouse/key events at the "
                         "LDPlayer window (no ADB, works while the window "
                         "is covered; single pointer)")
    ap.add_argument("--adb", default=None,
                    help="adb endpoint of the Android guest, e.g. "
                         "127.0.0.1:5555 (LDPlayer) — overrides detection")
    ap.add_argument("--adb-bin", default=None,
                    help="path to adb.exe (default: PATH, then LDPlayer's)")
    ap.add_argument("--guest-size", default=None,
                    help="guest resolution override WxH (default: `wm size`)")
    ap.add_argument("--ldplayer", action="store_true",
                    help="LDPlayer shorthand: guest-side video via adb "
                         "screenrecord + ldconsole adb autodetect + "
                         "adb-evdev multi-touch; degrades to window crop + "
                         "host input when ADB is off")
    ap.add_argument("--video", choices=["auto", "guest", "window"],
                    default="auto",
                    help="video source for the LDPlayer/ADB path: guest = "
                         "stream the Android display from INSIDE the guest "
                         "via `adb screenrecord` (survives window overlap "
                         "and minimize — what the original does); window = "
                         "crop the host window (occlusion-sensitive); "
                         "auto = guest when the ADB device is reachable, "
                         "else window")
    ap.add_argument("--ld-dir", default=None,
                    help="LDPlayer install dir (to find ldconsole.exe)")
    ap.add_argument("--stun", action="append", default=None,
                    help="STUN url, repeatable ('none' disables; loopback "
                         "needs none and starts fastest)")
    ap.add_argument("--ice-server", action="append", default=None,
                    help="full ICE server (repeatable): stun:host:port, "
                         "turn:host:port, turn:user:pass@host:port. If the "
                         "signaling server announces TURN (OSLINK_TURN_URLS) "
                         "you normally don't need this")
    ap.add_argument("--turn-user", default=None,
                    help="TURN username for --ice-server turn: entries "
                         "(not needed for the server-announced config)")
    ap.add_argument("--turn-pass", default=None,
                    help="TURN password/secret for --ice-server turn: entries")
    ap.add_argument("--tls-ca", default=None, metavar="PEM",
                    help="trust this CA/cert for wss:// signaling "
                         "(self-signed: pass the server's cert.pem)")
    ap.add_argument("--tls-insecure", action="store_true",
                    help="skip TLS verification for wss:// (dev only!)")
    ap.add_argument("--codec", choices=["h264", "h265"], default="h264",
                    help="video codec; h265 is used only when the controller "
                         "offers it and libx265 is available (Chrome 136+/Safari "
                         "on HEVC-capable hardware) — otherwise H.264")
    ap.add_argument("--test-pattern", action="store_true",
                    help="synthetic video source (no screen/permissions needed)")
    ap.add_argument("--roi", action=argparse.BooleanOptionalAction, default=True,
                    help="ROI quality regions (task #16c): send high-quality "
                         "patches of the region under the pointer on a side "
                         "datachannel (default on; --no-roi disables)")
    ap.add_argument("--roi-size", type=int, default=320,
                    help="ROI patch edge in capture pixels (default 320)")
    ap.add_argument("--roi-qscale", type=int, default=3,
                    help="ROI patch mjpeg qscale 2 (best) .. 31 (worst), "
                         "default 3 (~ JPEG quality 90)")
    ap.add_argument("--max-viewers", type=int, default=4,
                    help="viewer capacity cap (multi-view #16a): beyond "
                         "this, new offers get an inactive-video answer + "
                         "a bye on the control channel instead of a "
                         "timeout (0 = unlimited; each viewer is one "
                         "encoder, so this also caps CPU)")
    ap.add_argument("--pad-profile", choices=["auto", "android", "desktop"],
                    default="auto",
                    help="gamepad mapping table (task #16b): android = ADB "
                         "KEYCODE_BUTTON_* into the LDPlayer guest (default "
                         "with --ldplayer), desktop = Windows VK keys via the "
                         "normal injector (default otherwise), auto = pick by "
                         "input mode")
    args = ap.parse_args()
    args.stun = [u for u in (args.stun or ["stun:stun.l.google.com:19302"])
                 if u != "none"]

    want_h265 = args.codec == "h265"
    if want_h265:
        import h265
        if h265.install():
            print("[agent] codec: H.265 preferred (falls back to H.264 when "
                  "the controller does not offer it)")
        else:
            print("[agent] codec: libx265 unavailable — staying on H.264")
            args.codec = "h264"

    input_was_auto = (args.input == "auto")   # before --ldplayer rewrites it
    guest = None
    if args.guest_size:
        try:
            w_, h_ = args.guest_size.lower().split("x")
            guest = (int(w_), int(h_))
        except ValueError:
            sys.exit("--guest-size must look like 1280x720")
    touch = None
    if args.ldplayer:
        from ldplayer import detect_ldplayer
        info = detect_ldplayer(args.ld_dir, adb_bin=args.adb_bin)
        if info:
            if args.adb is None:            # explicit --adb beats detection
                args.adb = info.adb
            args.window = args.window or info.window
            print(f"[agent] LDPlayer detected: {info.title!r} -> adb {args.adb}")
        else:
            args.adb = args.adb or "127.0.0.1:5555"
            print("[agent] ldconsole not found/running — falling back to "
                  f"{args.adb} and window title {args.window!r}")
        if args.input == "auto":
            args.input = "adb-evdev"
    if args.adb is None:                    # --input adb* without --ldplayer
        args.adb = "127.0.0.1:5555"
    if args.input in ("adb", "adb-evdev"):
        from ldplayer import build_touch
        try:
            touch, plane = build_touch(
                adb_addr=args.adb, guest_size=guest, adb_bin=args.adb_bin,
                prefer_evdev=(args.input == "adb-evdev"),
                allow_fallback=input_was_auto)   # auto (--ldplayer) degrades,
            print(f"[agent] input plane -> {plane} @ {args.adb}")  # explicit dies
        except Exception as e:
            if not input_was_auto:                # explicit --input: stay loud
                raise
            # auto (--ldplayer): ADB is off — degrade by fidelity, instead
            # of dying: 1) win32 window messages (occlusion-immune, no ADB,
            # exactly how background-control tools drive LDPlayer),
            # 2) host SendInput (clicks land on whatever is on top).
            print(f"[agent] ADB input unavailable: {e}")
            if sys.platform == "win32":
                try:
                    import win32io
                    touch = win32io.Win32InputPlane(
                        args.window or "LDPlayer", guest_size=guest)
                    if getattr(args, "pad_profile", "auto") == "auto":
                        args.pad_profile = "desktop"   # VKs, not KEYCODEs
                    if args.video == "auto":
                        args.video = "window"   # screenrecord needs ADB too
                    print("[agent] degrading to win32 window-message "
                          "input — clicks reach the LDPlayer window even "
                          "when other programs cover it (single pointer, "
                          "no pinch; un-minimize the window to resume)")
                except RuntimeError as e2:
                    print(f"[agent] win32 input unavailable: {e2}")
            if touch is None:
                print("[agent] degrading to HOST input (SendInput over the "
                      "LDPlayer window) — the window must stay visible and "
                      "unobstructed; enable ADB debugging in the emulator "
                      "settings for in-guest control (original behavior)")
    if args.input == "win32":
        if sys.platform != "win32":
            sys.exit("--input win32 requires Windows")
        import win32io
        try:
            touch = win32io.Win32InputPlane(args.window or "LDPlayer",
                                            guest_size=guest)
        except RuntimeError as e:
            sys.exit(f"[agent] win32 input failed: {e}")
        if getattr(args, "pad_profile", "auto") == "auto":
            args.pad_profile = "desktop"           # VKs, not KEYCODEs
        if args.video == "guest":
            print("[agent] note: --input win32 with --video guest mixes "
                  "coordinate spaces unless the window client area equals "
                  "the guest resolution 1:1")
        print(f"[agent] input plane -> win32 window messages "
              f"(target: {args.window or 'LDPlayer'!r})")

    # ── video source: guest-side (adb screenrecord) vs window crop ──────
    guest_cap = None
    want_guest = (args.video == "guest" or
                  (args.video == "auto" and args.ldplayer
                   and touch is not None))
    if want_guest and args.test_pattern:
        sys.exit("--video guest and --test-pattern are mutually exclusive")
    if want_guest and not args.ldplayer and args.input not in ("adb", "adb-evdev"):
        sys.exit("--video guest needs --ldplayer (or --input adb*) for "
                 "coordinate mapping; it is not a desktop mode")
    if want_guest:
        from guest_video import GuestCaptureThread, pick_record_size
        gw, gh = (getattr(touch, "gw", 0), getattr(touch, "gh", 0)) \
            if touch is not None else (0, 0)
        cap = GuestCaptureThread(
            adb_addr=args.adb, adb_bin=args.adb_bin,
            size=pick_record_size(gw, gh, args.max_width))
        print(f"[agent] guest video: probing adb screenrecord @ {args.adb}…")
        cap.start()                     # no loop yet — probe via `ready`
        if cap.ready.wait(timeout=10.0):
            print(f"[agent] guest video OK — streaming the guest display "
                  f"({cap.w}x{cap.h}) from inside the guest; window overlap "
                  f"and minimize no longer matter (original behavior)")
            guest_cap = cap             # reused by every session/reconnect
        else:
            cap.stop()
            reason = cap.error or "no frame decoded within 10 s"
            if args.video == "guest":
                sys.exit(f"guest video failed: {reason}")
            print(f"[agent] guest video unavailable ({reason}) — falling "
                  f"back to window capture (occlusion-sensitive)")

    tune_encoder_defaults(args.bitrate * 1000, args.fps)
    asyncio.run(main_async(args, touch, guest_cap=guest_cap))
