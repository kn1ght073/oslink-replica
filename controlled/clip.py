"""clip.py — platform clipboard ports (task #18 polish: clipboard parity).

The proto has carried CLIPBOARD_SET / CLIPBOARD_REQ / CLIPBOARD since day
one but nothing implemented them. This module is the controlled side:

    set_text(str)   <- {"type":"clipboard_set","text":...}
    get_text() -> str  -> {"type":"clipboard","text":...} reply

Platform implementations (no new pip deps — stdlib/subprocess only):

  * Windows: Win32 clipboard via ctypes user32 (OpenClipboard /
    EmptyClipboard / SetClipboardData with CF_UNICODETEXT + GlobalAlloc)
  * macOS:   pbcopy / pbpaste subprocesses (always present)
  * Linux:    xclip -selection clipboard (print a hint if missing)

Everything is guarded — a clipboard failure must NEVER take the agent down
(headless servers, RDP sessions without a clipboard, etc.): set_text/get_text
return/raise nothing fatal and the InputHandler just logs at debug level.

Tests use a FakeClipboard; the real ports are exercised by the user in the
Stage J checklist (docs/TESTING_GUIDE_3_DEVICES.md).
"""

from __future__ import annotations

import logging
import subprocess

log = logging.getLogger("clip")

# keep datachannel frames comfortably under the 64 KiB SCTP ceiling after
# protobuf/JSON framing + base64 (JSON plane). Truncation is better than a
# dropped message nobody can send.
MAX_TEXT = 60000


def truncate(text: str) -> str:
    """Clamp to the datachannel-safe budget, marking a cut with an ellipsis."""
    if len(text) <= MAX_TEXT:
        return text
    return text[:MAX_TEXT - 1] + "\u2026"


class ClipboardPort:
    """Base: no-op clipboard (never crashes, never lies about success)."""

    def set_text(self, text: str) -> bool:
        return False

    def get_text(self) -> str:
        return ""


class WindowsClipboard(ClipboardPort):
    """Win32 clipboard over ctypes — CF_UNICODETEXT, GMEM_MOVEABLE."""

    def __init__(self):  # noqa: D107
        import ctypes
        from ctypes import wintypes
        self._ct = ctypes
        self._wt = wintypes

    def set_text(self, text: str) -> bool:
        ct, wt = self._ct, self._wt
        u32 = ct.windll.user32
        k32 = ct.windll.kernel32
        GMEM_MOVEABLE = 0x0002
        CF_UNICODETEXT = 13
        u32.OpenClipboard(None)
        try:
            u32.EmptyClipboard()
            data = ct.create_unicode_buffer(text)
            size = ct.sizeof(data)
            h = k32.GlobalAlloc(GMEM_MOVEABLE, size)
            if not h:
                return False
            dest = k32.GlobalLock(h)
            if not dest:
                k32.GlobalFree(h)
                return False
            try:
                ct.memmove(dest, data, size)
            finally:
                k32.GlobalUnlock(h)
            ok = bool(u32.SetClipboardData(CF_UNICODETEXT, h))
            if not ok:
                k32.GlobalFree(h)     # system did not take ownership
            return ok
        finally:
            u32.CloseClipboard()

    def get_text(self) -> str:
        ct = self._ct
        u32 = ct.windll.user32
        k32 = ct.windll.kernel32
        CF_UNICODETEXT = 13
        if not u32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return ""
        u32.OpenClipboard(None)
        try:
            h = u32.GetClipboardData(CF_UNICODETEXT)
            if not h:
                return ""
            src = k32.GlobalLock(h)
            if not src:
                return ""
            try:
                return ct.wstring_at(src)
            finally:
                k32.GlobalUnlock(h)
        finally:
            u32.CloseClipboard()


class MacClipboard(ClipboardPort):
    """pbcopy / pbpaste — present on every macOS install."""

    def set_text(self, text: str) -> bool:
        try:
            subprocess.run(["pbcopy"], input=text.encode("utf-8"),
                           check=True, timeout=3,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception as e:  # noqa: BLE001
            log.debug("pbcopy failed: %s", e)
            return False

    def get_text(self) -> str:
        try:
            r = subprocess.run(["pbpaste"], capture_output=True, timeout=3)
            return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""
        except Exception as e:  # noqa: BLE001
            log.debug("pbpaste failed: %s", e)
            return ""


class LinuxClipboard(ClipboardPort):
    """xclip (X11). Wayland users: wl-copy/wl-paste TODO — print a hint."""

    def set_text(self, text: str) -> bool:
        try:
            subprocess.run(["xclip", "-selection", "clipboard", "-in"],
                           input=text.encode("utf-8"), check=True, timeout=3,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception as e:  # noqa: BLE001
            log.debug("xclip set failed: %s (install xclip?)", e)
            return False

    def get_text(self) -> str:
        try:
            r = subprocess.run(["xclip", "-selection", "clipboard", "-out"],
                               capture_output=True, timeout=3)
            return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""
        except Exception as e:  # noqa: BLE001
            log.debug("xclip get failed: %s", e)
            return ""


def make_port() -> ClipboardPort:
    """Pick the platform clipboard port. Falls back to a safe no-op."""
    import sys
    try:
        if sys.platform == "win32":
            return WindowsClipboard()
        if sys.platform == "darwin":
            return MacClipboard()
        return LinuxClipboard()
    except Exception as e:  # noqa: BLE001
        log.debug("clipboard port unavailable: %s", e)
        return ClipboardPort()
