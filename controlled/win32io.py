#!/usr/bin/env python3
"""
win32io.py — ADB-free Windows input plane for the LDPlayer window.

WHY THIS EXISTS
---------------
The original OSLink needs no "ADB debugging" toggle: its Windows side
drives LDPlayer through the window itself (and, for the guest framebuffer,
through its embedded scrcpy fork). The replica's ADB planes (ldplayer.py)
inject INSIDE Android — accurate, but they die when the guest's ADB
debugging setting is off. The host-SendInput degradation moves the REAL
cursor, so clicks land on whatever window happens to overlap the emulator.

The middle rung — implemented here — is the classic LDPlayer
"background control" technique: PostMessage mouse/keyboard messages
directly at the LDPlayer window handle with client coordinates.
LDPlayer's window procedure translates posted mouse messages into guest
touch events exactly as if the user had clicked, so:

  * ADB debugging can stay OFF — nothing touches adb.exe;
  * the window may be fully COVERED by other programs — messages go to
    the window, not to the screen position (occlusion-immune);
  * no focus stealing, no cursor movement, safe to run in the background.

Limits (documented, same as the original's host path): single pointer
(mouse messages carry one cursor — no pinch), and LDPlayer must not be
MINIMIZED (a minimized window stops rendering; restore it, covering is
fine). Keys/text are posted too (WM_KEYDOWN/WM_CHAR); LDPlayer's own
keymapper may ignore synthetic keys — use the ADB planes when you need
guaranteed key delivery.

Pure helpers (pack_lparam, video_to_client, GeomClient) are import-safe
on every OS and unit-tested on Linux; everything touching user32/gdi32
lives behind sys.platform == "win32".
"""
from __future__ import annotations

import logging
import sys
import threading
import time

log = logging.getLogger("win32io")

__all__ = ["pack_lparam", "GeomClient", "Win32InputPlane"]


# ───────────────────────── pure helpers (unit-tested) ──────────────────

def pack_lparam(x: int, y: int) -> int:
    """Client (x, y) -> the lParam word-packing every mouse message uses
    (LOWORD = x, HIWORD = y). Negative client coords are clamped to 0 —
    posted events must stay inside the client area or the target may
    route them to the non-client handler."""
    x = max(0, min(0xFFFF, int(x)))
    y = max(0, min(0xFFFF, int(y)))
    return (y << 16) | x


class GeomClient:
    """The video frame's rect in WINDOW-CLIENT coordinates.

    The capture thread refreshes (fx, fy, fw, fh) on every grab: when the
    guest aspect fit is active the video is the fitted sub-rect of the
    client area, otherwise the whole client area. Input mapping reads it
    per event so a live window move/resize never desyncs the planes.
    """

    def __init__(self):
        self.fx = self.fy = 0
        self.fw = self.fh = 0
        self._lock = threading.Lock()

    def set(self, fx: int, fy: int, fw: int, fh: int):
        with self._lock:
            self.fx, self.fy = int(fx), int(fy)
            self.fw, self.fh = int(fw), int(fh)

    def get(self):
        with self._lock:
            return self.fx, self.fy, self.fw, self.fh

    def video_to_client(self, nx: float, ny: float):
        """Normalized [0,1] video coords -> client-area pixels."""
        fx, fy, fw, fh = self.get()
        if fw <= 0 or fh <= 0:
            return 0, 0
        nx = min(1.0, max(0.0, float(nx)))
        ny = min(1.0, max(0.0, float(ny)))
        cx = int(round(fx + nx * (fw - 1)))
        cy = int(round(fy + ny * (fh - 1)))
        return max(fx, min(fx + fw - 1, cx)), max(fy, min(fy + fh - 1, cy))


# ───────────────────────── windows implementation ──────────────────────

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    WM_MOUSEMOVE = 0x0200
    WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0201, 0x0202
    WM_RBUTTONDOWN, WM_RBUTTONUP = 0x0204, 0x0205
    WM_MBUTTONDOWN, WM_MBUTTONUP = 0x0207, 0x0208
    WM_MOUSEWHEEL = 0x020A
    WM_KEYDOWN, WM_KEYUP, WM_CHAR = 0x0100, 0x0101, 0x0102
    MK_LBUTTON, MK_RBUTTON, MK_MBUTTON = 0x0001, 0x0002, 0x0010
    PW_RENDERFULLCONTENT = 0x00000002      # Win 8.1+: include DWM content
    MAPVK_VK_TO_VSC = 0
    WHEEL_DELTA = 120

    _BUTTON_MSG = {
        "left": (WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON),
        "right": (WM_RBUTTONDOWN, WM_RBUTTONUP, MK_RBUTTON),
        "middle": (WM_MBUTTONDOWN, WM_MBUTTONUP, MK_MBUTTON),
    }

    def find_hwnd(title_substr: str):
        """First visible top-level window whose title contains
        title_substr (case-insensitive), or None."""
        user32 = ctypes.windll.user32
        found = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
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
        return found[0] if found else None

    def enum_children(hwnd):
        """[(child_hwnd, class_name, title)] — diagnostics for the log
        (LDPlayer renders the guest in a child window; knowing its class
        tells us whether posted messages reach the render surface)."""
        user32 = ctypes.windll.user32
        out = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _cb(ch, _):
            cls = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(ch, cls, 256)
            n = user32.GetWindowTextLengthW(ch)
            buf = ctypes.create_unicode_buffer(n + 1) if n else None
            if n:
                user32.GetWindowTextW(ch, buf, n + 1)
            out.append((ch, cls.value, buf.value if buf else ""))
            return True

        user32.EnumChildWindows(hwnd, _cb, 0)
        return out

    def is_window(hwnd) -> bool:
        return bool(ctypes.windll.user32.IsWindow(hwnd))

    def is_iconic(hwnd) -> bool:
        return bool(ctypes.windll.user32.IsIconic(hwnd))

    def client_rect_wh(hwnd):
        """(w, h) of the window's client area, or None when it is gone."""
        cr = wintypes.RECT()
        if not ctypes.windll.user32.GetClientRect(hwnd, ctypes.byref(cr)):
            return None
        return cr.right - cr.left, cr.bottom - cr.top

    def grab_window_bgra(hwnd):
        """(bgra ndarray, w, h) of the window's CLIENT area via
        PrintWindow(PW_RENDERFULLCONTENT).

        Unlike an mss desktop crop this asks DWM for the window's OWN
        composed surface — other windows may cover it freely. Raises
        RuntimeError when the window is gone or PrintWindow fails; a
        black result (protected/legacy renderer) is the caller's call.
        """
        import numpy as np

        user32, gdi32 = ctypes.windll.user32, ctypes.windll.gdi32

        class BMIHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]

        class BMI(ctypes.Structure):
            _fields_ = [("bmiHeader", BMIHEADER), ("bmiColors", wintypes.DWORD * 3)]

        wr = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(wr)):
            raise RuntimeError("GetWindowRect failed — window gone?")
        W, H = wr.right - wr.left, wr.bottom - wr.top
        if W <= 0 or H <= 0:
            raise RuntimeError("degenerate window rect %dx%d" % (W, H))

        hdc_win = user32.GetWindowDC(hwnd)
        hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
        bmi = BMI()
        bmi.bmiHeader.biSize = ctypes.sizeof(BMIHEADER)
        bmi.bmiHeader.biWidth = W
        bmi.bmiHeader.biHeight = -H          # negative = top-down rows
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0      # BI_RGB
        bits = ctypes.c_void_p()
        hbmp = gdi32.CreateDIBSection(hdc_mem, ctypes.byref(bmi), 0,
                                      ctypes.byref(bits), None, 0)
        if not hbmp or not bits.value:
            gdi32.DeleteDC(hdc_mem)
            user32.ReleaseDC(hwnd, hdc_win)
            raise RuntimeError("CreateDIBSection failed")
        old = gdi32.SelectObject(hdc_mem, hbmp)
        try:
            ok = user32.PrintWindow(hwnd, hdc_mem, PW_RENDERFULLCONTENT)
            if not ok:
                raise RuntimeError("PrintWindow failed")
            buf = ctypes.string_at(bits.value, W * H * 4)
        finally:
            gdi32.SelectObject(hdc_mem, old)
            gdi32.DeleteObject(hbmp)
            gdi32.DeleteDC(hdc_mem)
            user32.ReleaseDC(hwnd, hdc_win)

        frame = np.frombuffer(buf, dtype=np.uint8).reshape(H, W, 4)

        # Crop to the client area (title bar / borders are not the game).
        cr = wintypes.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(cr))
        pt = wintypes.POINT(0, 0)
        user32.ClientToScreen(hwnd, ctypes.byref(pt))
        ox = max(0, min(pt.x - wr.left, W - 1))
        oy = max(0, min(pt.y - wr.top, H - 1))
        cw = max(2, min(cr.right - cr.left, W - ox))
        ch = max(2, min(cr.bottom - cr.top, H - oy))
        sub = np.ascontiguousarray(frame[oy:oy + ch, ox:ox + cw])
        return sub, cw, ch

    class Win32InputPlane:
        """Touch/key/text injection via PostMessage at the LDPlayer window.

        Same duck-type as the ADB planes (touch/scroll/key/text/close +
        gw/gh/refresh_guest_size), so InputHandler and the capture
        aspect-fit treat it identically.
        """

        def __init__(self, window_title: str, geometry: GeomClient = None,
                     guest_size=None):
            self.hwnd = find_hwnd(window_title)
            if not self.hwnd:
                raise RuntimeError(
                    "no visible window whose title contains %r — start the "
                    "emulator (covered is fine, minimized is not), or set "
                    "--window <title substring>" % window_title)
            self.title = window_title
            self.geometry = geometry if geometry is not None else GeomClient()
            self.guest_size = guest_size
            self.gw = self.gh = 0
            if guest_size:
                self.gw, self.gh = guest_size
            self._pressed = None      # button name while a pointer is down
            self._multi_warned = False
            self._geom_checked = 0.0
            self._closed = False
            kids = enum_children(self.hwnd)
            log.info("win32 input: target hwnd=%s title~%r children=%s",
                     self.hwnd, window_title,
                     [(c, k) for _, c, k in kids][:8] or "<none>")
            self._refresh_geometry(force=True)

        # -- input plane interface -----------------------------------------
        def refresh_guest_size(self):
            if self.guest_size:       # explicit override wins; no wm size
                return                # without ADB — geometry stays put

        def _refresh_geometry(self, force=False):
            """Re-sync the video->client mapping with the window.

            The mss window-crop capture path fits the client rect to the
            guest aspect (when the guest size is known) BEFORE grabbing;
            this plane mirrors that exact math from the CLIENT rect alone
            (fit_rect_to_aspect on 0,0,cw,ch), so the two sides agree
            whatever the window does. Re-checked at ~1 Hz — GetClientRect
            is a single syscall, and a moved/resized window self-heals
            without any capture-thread coupling."""
            now = time.monotonic()
            if not force and now - self._geom_checked < 1.0:
                return
            self._geom_checked = now
            wh = client_rect_wh(self.hwnd)
            if not wh or wh[0] < 2 or wh[1] < 2:
                return
            cw, ch = wh
            if self.gw and self.gh:
                from ldplayer import fit_rect_to_aspect
                fx, fy, fw, fh = fit_rect_to_aspect(0, 0, cw, ch,
                                                    self.gw / self.gh)
            else:
                fx, fy, fw, fh = 0, 0, cw, ch
            self.geometry.set(fx, fy, fw, fh)

        def _pt(self, p):
            nx = float(p.get("x", 0) or 0)
            ny = float(p.get("y", 0) or 0)
            return self.geometry.video_to_client(nx, ny)

        def _post(self, msg, wp, lp):
            ctypes.windll.user32.PostMessageW(self.hwnd, msg, wp, lp)

        def touch(self, pointers):
            """pointers: [{'id':N,'x':0..1,'y':0..1,'phase':...,
            'button':'left|right|middle|none'}] — single pointer only."""
            if self._closed or not pointers:
                return
            if len(pointers) > 1 and not self._multi_warned:
                self._multi_warned = True
                log.warning("multi-touch requested but the win32 plane is "
                            "single-pointer; enable ADB debugging and use "
                            "--input adb-evdev for real multi-touch")
            if not is_window(self.hwnd):      # window died — find it again
                self.hwnd = find_hwnd(self.title) or self.hwnd
            self._refresh_geometry()
            p = pointers[0]
            btn = p.get("button") or "left"
            if btn not in _BUTTON_MSG:
                btn = "left"
            down_msg, up_msg, mk = _BUTTON_MSG[btn]
            cx, cy = self._pt(p)
            lp = pack_lparam(cx, cy)
            phase = p.get("phase", "move")
            if phase == "down":
                self._pressed = btn
                self._post(WM_MOUSEMOVE, 0, lp)
                self._post(down_msg, mk, lp)
            elif phase == "move":
                self._post(WM_MOUSEMOVE, mk if self._pressed else 0, lp)
            elif phase in ("up", "cancel"):
                self._post(up_msg, 0, lp)
                self._pressed = None

        def scroll(self, nx, ny, dy):
            """WM_MOUSEWHEEL wants SCREEN coords in lParam (per Win32)."""
            if self._closed:
                return
            if not is_window(self.hwnd):
                self.hwnd = find_hwnd(self.title) or self.hwnd
            self._refresh_geometry()
            cx, cy = self._pt({"x": nx, "y": ny})
            pt = wintypes.POINT(cx, cy)
            ctypes.windll.user32.ClientToScreen(self.hwnd, ctypes.byref(pt))
            delta = int(-float(dy or 0) * WHEEL_DELTA)   # dy>0 = scroll down
            self._post(WM_MOUSEWHEEL, (delta & 0xFFFF) << 16,
                       pack_lparam(pt.x, pt.y))

        def key(self, vk, down):
            if self._closed or not vk:
                return
            scan = ctypes.windll.user32.MapVirtualKeyW(int(vk), MAPVK_VK_TO_VSC)
            lp = 1 | (scan << 16)
            if down:
                self._post(WM_KEYDOWN, int(vk), lp)
            else:
                self._post(WM_KEYUP, int(vk),
                           lp | (1 << 30) | (1 << 31))

        def text(self, s):
            if self._closed or not s:
                return
            for ch in str(s):
                cp = ord(ch)
                if cp < 0x10000:
                    self._post(WM_CHAR, cp, 1)
                else:
                    # astral-plane char -> UTF-16 surrogate pair
                    cp -= 0x10000
                    self._post(WM_CHAR, 0xD800 + (cp >> 10), 1)
                    self._post(WM_CHAR, 0xDC00 + (cp & 0x3FF), 1)

        def close(self):
            self._closed = True

else:
    # Non-Windows: geometry helpers above still work (unit tests), the
    # Windows-only surface fails loudly instead of at import time.
    def find_hwnd(title_substr):     # noqa: D103 — stub
        raise RuntimeError("win32io input/capture requires Windows")

    is_window = is_iconic = find_hwnd

    def grab_window_bgra(hwnd):
        raise RuntimeError("win32io input/capture requires Windows")

    class Win32InputPlane:           # noqa: D101 — stub
        def __init__(self, *a, **k):
            raise RuntimeError("win32io input/capture requires Windows")
