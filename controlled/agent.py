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
    viewer pointer [0,1] -> datachannel JSON -> denormalize to pixels ->
    SendInput / pyautogui / xdotool injection

Run (Windows — the classic case):
    pip install aiortc mss numpy av websockets
    python agent.py --server ws://<signaling-host>:8443 --room demo --token changeme-dev-token

Run (macOS — first grant the terminal Screen Recording + Accessibility in
System Settings > Privacy & Security, then):
    pip install aiortc mss numpy av websockets pyautogui
    python agent.py --server ws://localhost:8443 --room demo

Run (Linux/X11, for testing — injection uses xdotool):
    python agent.py --server ws://... --room demo --token changeme-dev-token

No screen or just want to verify the pipeline?
    python agent.py --server ws://localhost:8443 --test-pattern
"""
import argparse
import asyncio
import json
import logging
import sys
import time
from fractions import Fraction

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("agent")

try:
    import numpy as np
    from aiortc import RTCPeerConnection, RTCSessionDescription
    from aiortc.contrib.media import MediaStreamTrack
    from aiortc.sdp import candidate_from_sdp
    from av import VideoFrame
except ImportError as e:
    sys.exit(f"missing dependency: {e}\n  pip install aiortc numpy av websockets")

import websockets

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

    def _send_mouse(flags, dx=0, dy=0, data=0):
        inp = INPUT(type=INPUT_MOUSE)
        inp.union.mi = MOUSEINPUT(dx, dy, data, flags, 0, None)
        ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    def _send_key(vk, flags=0, scan=0):
        inp = INPUT(type=INPUT_KEYBOARD)
        inp.union.ki = KEYBDINPUT(vk, scan, flags, 0, None)
        ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    class Injector:
        """Windows implementation: absolute mouse, VK keys, unicode text."""

        def __init__(self, screen_w, screen_h):
            self.w, self.h = int(screen_w), int(screen_h)

        def resize(self, w, h):
            self.w, self.h = int(w), int(h)

        def move_abs(self, nx, ny):
            # SendInput absolute coords are 0..65535 across the virtual desktop
            x = int(max(0.0, min(1.0, nx)) * 65535)
            y = int(max(0.0, min(1.0, ny)) * 65535)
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


# ───────────────────────── screen capture track ────────────────────────

class ScreenTrack(MediaStreamTrack):
    """Captures the primary monitor with mss and yields aiortc VideoFrames.

    Mirrors the original app's custom-capture design (ScreenCaptureService ->
    setCustomVideoCaptureHandler): the RTC layer never owns the capture;
    we hand it frames. `max_width` downscales before encode (Retina displays
    capture at 2x — encode that and you melt the CPU).
    """

    kind = "video"

    def __init__(self, fps: int = 20, max_width: int = 0, monitor: int = 1):
        super().__init__()
        self.fps = fps
        self.max_width = max_width
        self.monitor_idx = monitor
        self.on_resize = None          # callback(real_w, real_h)
        self._queue = asyncio.Queue(maxsize=2)
        self._running = True
        self._w = self._h = 0

    @property
    def w(self):
        return self._w

    @property
    def h(self):
        return self._h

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
        import mss
        with mss.mss() as sct:
            mon = sct.monitors[min(self.monitor_idx, len(sct.monitors) - 1)]
            real_w, real_h = mon["width"], mon["height"]
            self._w, self._h = real_w, real_h
            if self.on_resize:
                self.on_resize(real_w, real_h)   # injector uses REAL screen size
            log.info("capturing monitor %dx%d @ %dfps", real_w, real_h, self.fps)
            while self._running:
                try:
                    shot = await loop.run_in_executor(None, sct.grab, mon)
                    frame = np.asarray(shot, dtype=np.uint8)      # BGRA
                    self._w, self._h = frame.shape[1], frame.shape[0]
                    if self.max_width and frame.shape[1] > self.max_width:
                        # nearest-neighbour downscale before encode
                        sw = self.max_width
                        sh = max(2, int(frame.shape[0] * sw / frame.shape[1]))
                        ys = (np.arange(sh) * (frame.shape[0] / sh)).astype(np.int32)
                        xs = (np.arange(sw) * (frame.shape[1] / sw)).astype(np.int32)
                        frame = frame[ys][:, xs]
                    rgb = frame[:, :, [2, 1, 0]]                  # -> RGB
                    video = VideoFrame.from_ndarray(rgb, format="rgb24")
                    pts = await self.next_timestamp()
                    video.pts = int(pts * 90000)
                    video.time_base = Fraction(1, 90000)
                    # backpressure: keep only the newest frame
                    try:
                        self._queue.put_nowait(video)
                    except asyncio.QueueFull:
                        try:
                            self._queue.get_nowait()
                        except asyncio.QueueEmpty:
                            pass
                        self._queue.put_nowait(video)
                except Exception as e:  # noqa: BLE001
                    log.warning("capture error: %s", e)
                    await asyncio.sleep(0.2)

    async def recv(self):  # aiortc pulls frames here
        if not hasattr(self, "_task"):
            self._task = asyncio.ensure_future(self.run())
        return await self._queue.get()

    async def stop(self):
        self._running = False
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

    def __init__(self, fps: int = 15, w: int = 1280, h: int = 720):
        super().__init__()
        self.fps, self.w, self.h = fps, w, h
        self.on_resize = None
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

    async def stop(self):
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

    def __init__(self, injector: Injector):
        self.inj = injector
        self.last_seq = -1
        self.missing = []
        self.count = 0

    def handle(self, raw: str):
        """Returns a list of reply messages (possibly empty)."""
        try:
            m = json.loads(raw)
        except json.JSONDecodeError:
            return []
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
            for p in m.get("pointers", []):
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
            self.inj.wheel(float(m.get("dy", 0)), float(m.get("dx", 0)))
        elif t == "key":
            self.inj.key(m.get("vk", 0), bool(m.get("down", True)),
                         bool(m.get("unicode", False)))
        elif t == "text":
            self.inj.text(m.get("text", ""))
        elif t == "hello":
            w = getattr(self.inj, "w", 0) or 1920
            h = getattr(self.inj, "h", 0) or 1080
            replies.append({"type": "screen_meta", "w": w, "h": h, "protocol": 1})

        # the original sends MultiTouchRsp every 100 input events
        if self.count and self.count % 100 == 0:
            replies.append({"type": "input_ack", "appliedSeq": self.last_seq,
                            "missing": self.missing[-20:], "protocol": 1})
        return replies


# ───────────────────────── WebRTC wiring ───────────────────────────────

class AgentSession:
    """One agent connection: joins a room, answers one viewer at a time."""

    def __init__(self, ws, room, token, args):
        self.ws = ws
        self.room = room
        self.token = token
        self.args = args
        self.pc: RTCPeerConnection = None
        self.track = None
        self.injector = None
        self.control = None
        self.input_handler = None

    def make_pc(self) -> RTCPeerConnection:
        from aiortc import RTCConfiguration, RTCIceServer

        pc = RTCPeerConnection(configuration=RTCConfiguration(
            iceServers=[RTCIceServer(u) for u in self.args.stun]))

        if self.args.test_pattern:
            self.track = PatternTrack(fps=self.args.fps)
        else:
            self.track = ScreenTrack(fps=self.args.fps,
                                     max_width=self.args.max_width,
                                     monitor=self.args.monitor)
        self.injector = Injector(screen_w=self.track.w or 1920,
                                 screen_h=self.track.h or 1080)
        self.track.on_resize = self.injector.resize
        # ONE persistent handler per session — its seq bookkeeping drives
        # the input_ack / missing-list feedback (like MultiTouchRsp).
        self.input_handler = InputHandler(self.injector)
        pc.addTrack(self.track)

        # The CONTROLLER creates the "control" datachannel in its offer;
        # we attach to it here — same as the original app, where the phone
        # owns the input channel.
        @pc.on("datachannel")
        def on_datachannel(channel):
            log.info("controller datachannel: %s", channel.label)
            self.control = channel

            @channel.on("open")
            def on_open():
                self._announce(channel)

            @channel.on("message")
            def on_message(raw):
                for reply in self.input_handler.handle(
                        raw if isinstance(raw, str) else raw.decode()):
                    try:
                        channel.send(json.dumps(reply))
                    except Exception:  # noqa: BLE001
                        pass

            # aiortc sets readyState="open" BEFORE emitting "datachannel",
            # so the "open" event may already have fired — announce now if so.
            if channel.readyState == "open":
                self._announce(channel)

        @pc.on("connectionstatechange")
        async def on_state():
            log.info("pc state: %s", pc.connectionState)
            if pc.connectionState in ("failed", "closed"):
                await self.close_pc()

        self.pc = pc
        return pc

    def _announce(self, channel):
        """Announce screen size on channel open (the original's HELLO)."""
        meta = {"type": "screen_meta",
                "w": self.injector.w or 1920,
                "h": self.injector.h or 1080,
                "fps": self.args.fps, "protocol": 1}
        try:
            channel.send(json.dumps(meta))
        except Exception:  # noqa: BLE001
            pass
        print("[agent] controller connected — streaming "
              f"{self.injector.w or '?'}x{self.injector.h or '?'}")

    def _handle_input(self, raw: str):  # kept for tests
        return self.input_handler.handle(raw)

    async def close_pc(self):
        if self.pc is not None:
            try:
                await self.pc.close()
            except Exception:  # noqa: BLE001
                pass
        if self.track is not None:
            try:
                await self.track.stop()
            except Exception:  # noqa: BLE001
                pass
        self.pc, self.track, self.control = None, None, None
        self.input_handler = None

    async def handle_offer(self, msg):
        if self.pc is not None:
            log.warning("new offer — replacing existing session")
            await self.close_pc()
        pc = self.make_pc()
        sdp = msg["sdp"]
        await pc.setRemoteDescription(
            RTCSessionDescription(sdp["sdp"], sdp["type"]))
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)
        await self.ws.send(json.dumps({
            "op": "sdp", "to": msg.get("pid"),
            "sdp": {"type": pc.localDescription.type,
                    "sdp": pc.localDescription.sdp}}))
        print(f"[agent] answered offer from {msg.get('pid', '?')} — waiting for media")

    async def run(self):
        await self.ws.send(json.dumps({"op": "join", "role": "agent",
                                       "room": self.room, "token": self.token}))
        print(f"[agent] joined room '{self.room}' — waiting for a controller…")
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                op = msg.get("op")
                if op == "welcome":
                    continue
                if op == "peer_joined":
                    log.info("sig: %s %s", op, msg.get("role", ""))
                    if msg.get("role") == "viewer":
                        print("[agent] viewer in room — waiting for its offer")
                    continue
                if op == "peer_left":
                    log.info("sig: %s %s", op, msg.get("role", ""))
                    if msg.get("role") == "viewer":
                        await self.close_pc()
                        print("[agent] viewer left — waiting for a new controller…")
                    continue
                if op == "sdp":
                    if msg.get("sdp", {}).get("type") == "offer":
                        await self.handle_offer(msg)
                    continue
                if op == "ice":
                    cand = msg.get("candidate")
                    if cand and self.pc is not None:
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
                        await self.pc.addIceCandidate(c)
                    continue
                if op == "pong":
                    continue
        finally:
            await self.close_pc()


async def main_async(args):
    # keep trying to reach the signaling server — the agent is often
    # started before the server is fully up (or the server restarts)
    ws = None
    for attempt in range(60):
        try:
            ws = await websockets.connect(args.server, max_size=1 << 20,
                                          open_timeout=10)
            break
        except (OSError, asyncio.TimeoutError):
            if attempt == 0:
                log.info("signaling server not reachable yet — retrying…")
            if attempt == 59:
                raise
            await asyncio.sleep(1)
    try:
        await AgentSession(ws, args.room, args.token, args).run()
    finally:
        await ws.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="controlled side of the replica")
    ap.add_argument("--server", required=True, help="ws://host:8443")
    ap.add_argument("--room", default="demo")
    ap.add_argument("--token", default="changeme-dev-token")
    ap.add_argument("--fps", type=int, default=20)
    ap.add_argument("--max-width", type=int, default=1920,
                    help="downscale capture before encode (0 = native). "
                         "Retina Macs capture 2x — keep this at 1920.")
    ap.add_argument("--monitor", type=int, default=1,
                    help="mss monitor index (1 = primary)")
    ap.add_argument("--stun", action="append", default=None,
                    help="STUN url, repeatable ('none' disables; loopback "
                         "needs none and starts fastest)")
    ap.add_argument("--test-pattern", action="store_true",
                    help="synthetic video source (no screen/permissions needed)")
    args = ap.parse_args()
    args.stun = [u for u in (args.stun or ["stun:stun.l.google.com:19302"])
                 if u != "none"]
    asyncio.run(main_async(args))
