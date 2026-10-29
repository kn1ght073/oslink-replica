#!/usr/bin/env python3
"""
ldplayer.py — LDPlayer / Android-guest input plane for the replica agent.

The original OSLink Windows client controls LDPlayer two ways (see
docs/OSLINK_WINDOWS_ANALYSIS.md): desktop-style capture+SendInput for the
"computer" profile, and an embedded scrcpy fork ("ac_server",
com.wujie.aircontrol) that talks to the emulator guest over ADB for the
"LDPlayer" profile. This module is the replica's equivalent of the second
path: it injects REAL touch/key events into the Android guest through the
emulator's ADB interface, so taps land inside Android (no focus stealing,
no mouse acceleration, true multi-touch) exactly like the original.

Two injectors, same interface:

  AdbEvdevTouch  — "accurate" mode: raw multi-touch on the guest's
                   /dev/input/eventX via batched sendevent lines
                   (type-B slot protocol, device parsed from `getevent -pl`).
                   LDPlayer's adbd runs as root, so /dev/input is writable.
                   ~2-6 ms per sample on a persistent shell -> 60 Hz capable.
  AdbInputTouch  — universal fallback: `input tap` / `input swipe` /
                   `input keyevent` / `input text` on a persistent shell.
                   Single pointer only, higher latency (~50-150 ms/event),
                   works on any emulator or real phone.

Helpers here are deliberately pure/parse-only (parse_wm_size,
parse_getevent_pl, build_sendevent_line, fit_rect_to_aspect, guest_xy) so
they are unit-testable without a device — see tests/test_ldplayer.py.
"""
from __future__ import annotations

import logging
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field

log = logging.getLogger("ldplayer")

EV_SYN, EV_KEY, EV_ABS = 0, 1, 3
SYN_REPORT = 0
BTN_TOUCH = 330
ABS_MT_SLOT = 47
ABS_MT_TOUCH_MAJOR = 48
ABS_MT_POSITION_X = 53
ABS_MT_POSITION_Y = 54
ABS_MT_PRESSURE = 58
ABS_MT_TRACKING_ID = 57

# Windows VK -> Android KEYCODE (subset that makes sense on a touchscreen
# guest; printable characters arrive as `text` events, not keycodes).
VK_TO_KEYCODE = {
    0x08: 67,   # backspace -> DEL
    0x09: 61,   # tab
    0x0D: 66,   # enter
    0x1B: 4,    # esc -> BACK (what the original maps too)
    0x20: 62,   # space
    0x21: 92,   # page up
    0x22: 93,   # page down
    0x23: 123,  # end -> MOVE_END
    0x24: 122,  # home -> MOVE_HOME
    0x25: 21,   # left
    0x26: 20,   # up
    0x27: 22,   # right
    0x28: 19,   # down
    0x2D: 120,  # insert -> FORWARD? (KEYCODE_INSERT doesn't exist; 120=NUMPAD_5)
    0x2E: 112,  # delete -> FORWARD_DEL
    0x5B: 3,    # WIN -> HOME (the phone's home button, effectively)
    0x5C: 3,
    0x70: 131, 0x71: 132, 0x72: 133, 0x73: 134, 0x74: 135, 0x75: 136,
    0x76: 137, 0x77: 138, 0x78: 139, 0x79: 140, 0x7A: 141, 0x7B: 142,  # F1..F12
    0x6A: 155,  # numpad multiply
    0x6B: 157,  # numpad add
    0x6D: 156,  # numpad subtract
    0x6E: 158,  # numpad dot
    0x6F: 154,  # numpad divide
}


# ───────────────────────── pure helpers (unit-tested) ──────────────────

def parse_wm_size(out: str):
    """'Physical size: 1280x720\\nOverride size: 960x540' -> (960, 540)."""
    override = physical = None
    for line in out.splitlines():
        m = re.search(r"(?:Override|Physical) size:\s*(\d+)\s*x\s*(\d+)", line)
        if m:
            w, h = int(m.group(1)), int(m.group(2))
            if "Override" in line:
                override = (w, h)
            else:
                physical = (w, h)
    return override or physical


def parse_getevent_pl(text: str):
    """Parse `adb shell getevent -pl` into touch-device descriptors.

    Returns a list of dicts:
      {"path": "/dev/input/event5", "btn_touch": True, "slot": True,
       "tracking_id": True, "abs": {"x": (min,max), "y": (min,max), ...}}
    Blocks look like (real AOSP getevent.c format — note the INDEX after
    "add device", which older revisions of this parser missed):
        add device 1: /dev/input/event5
          name:     "sec_touchscreen"
          events:
            KEY (0001): BTN_TOUCH
            ABS (0003): ABS_MT_POSITION_X  : value 0, min 0, max 1079 ...
                         ABS_MT_POSITION_Y  : value 0, min 0, max 2339 ...
    Some builds/translations print the index-less "add device:" variant;
    both are accepted.
    """
    devices = []
    cur = None
    for line in text.splitlines():
        m = re.match(r"\s*add device(?:\s+\d+)?\s*:\s*(\S+)", line)
        if m:
            cur = {"path": m.group(1), "btn_touch": False, "slot": False,
                   "tracking_id": False, "abs": {}}
            devices.append(cur)
            continue
        if cur is None:
            continue
        if re.search(r"BTN_TOUCH(?!\w)", line):
            cur["btn_touch"] = True
        if re.search(r"ABS_MT_SLOT(?!\w)", line):
            cur["slot"] = True
        if re.search(r"ABS_MT_TRACKING_ID(?!\w)", line):
            cur["tracking_id"] = True
        for name, key in (("ABS_MT_POSITION_X", "x"), ("ABS_MT_POSITION_Y", "y")):
            m2 = re.search(name + r"\s*:?\s*(?:<[^>]*>\s*)?"
                           r"(?:value\s+\d+,\s*)?min\s+(\d+),\s*max\s+(\d+)", line)
            if m2:
                cur["abs"][key] = (int(m2.group(1)), int(m2.group(2)))
    # a usable multi-touch device reports both axes
    return [d for d in devices if "x" in d["abs"] and "y" in d["abs"]]


def pick_touch_device(devices):
    """Prefer slot+tracking (type B) devices with BTN_TOUCH, else any."""
    if not devices:
        return None
    ranked = sorted(devices, key=lambda d: (
        not (d.get("slot") and d.get("tracking_id")), not d.get("btn_touch")))
    return ranked[0]


def guest_xy(nx: float, ny: float, gw: int, gh: int):
    """Normalized [0,1] video coords -> guest pixels."""
    nx = min(1.0, max(0.0, float(nx)))
    ny = min(1.0, max(0.0, float(ny)))
    x = int(round(nx * (gw - 1))) if gw > 1 else 0
    y = int(round(ny * (gh - 1))) if gh > 1 else 0
    return x, y


def to_abs_units(px: int, guest: int, amin: int, amax: int) -> int:
    """Guest pixel coordinate -> evdev ABS units (e.g. 0..32767)."""
    if amax <= amin or guest <= 1:
        return amin
    px = min(guest - 1, max(0, px))
    return amin + int(round(px / (guest - 1) * (amax - amin)))


def build_sendevent_line(dev_path: str, events) -> str:
    """[(type, code, value), ...] -> one shell line of sendevent calls."""
    return "; ".join(f"sendevent {dev_path} {t} {c} {v}" for t, c, v in events)


def fit_rect_to_aspect(x: int, y: int, w: int, h: int, aspect: float):
    """Largest centered sub-rect of (x,y,w,h) with width/height == aspect.

    Used to crop the LDPlayer window to the guest's exact aspect ratio, so
    the video shows ONLY the Android content (no letterbox bars) and
    normalized video coords map 1:1 onto the guest screen.
    """
    if w <= 0 or h <= 0 or aspect <= 0:
        return x, y, w, h
    cur = w / h
    if abs(cur - aspect) < 1e-6:
        return x, y, w, h
    if cur > aspect:  # too wide -> trim sides
        nw = int(round(h * aspect))
        nw -= nw % 2
        if nw < 2:
            return x, y, w, h
        return x + (w - nw) // 2, y, nw, h
    nh = int(round(w / aspect))       # too tall -> trim top/bottom
    nh -= nh % 2
    if nh < 2:
        return x, y, w, h
    return x, y + (h - nh) // 2, w, nh


def shell_quote_text(s: str) -> str:
    """Quote a string for `input text '...'` (single-quote shell safe)."""
    return "'" + s.replace("'", "'\\''") + "'"


# ───────────────────────── adb plumbing ────────────────────────────────

def find_adb_bin(explicit: str = None) -> str:
    """Locate an adb executable: explicit > PATH > LDPlayer bundles."""
    if explicit:
        return explicit
    if shutil.which("adb"):
        return "adb"
    for cand in (r"C:\LDPlayer\LDPlayer9\adb.exe",
                 r"C:\LDPlayer\LDPlayer4\adb.exe",
                 r"D:\LDPlayer\LDPlayer9\adb.exe",
                 os.path.expandvars(r"%LOCALAPPDATA%\LDPlayer\adb.exe")):
        if cand and os.path.isfile(cand):
            return cand
    return "adb"


class Adb:
    """Thin adb wrapper: one-shot shell + a persistent raw shell.

    The persistent shell runs `adb shell -T` (no pty, so no CR/LF
    mangling) and is drained in the background so writes never block.
    """

    def __init__(self, addr: str, adb_bin: str = None):
        self.addr = addr
        self.bin = find_adb_bin(adb_bin)
        self._shell = None
        self._shell_lock = threading.Lock()
        self._no_tty = self._probe_no_tty()

    # -- lifecycle ---------------------------------------------------------
    def connect(self) -> bool:
        if not self.addr:
            return True
        try:
            r = subprocess.run([self.bin, "connect", self.addr],
                               capture_output=True, text=True, timeout=10)
            out = (r.stdout or "") + (r.stderr or "")
            ok = "connected" in out or "already" in out
            if not ok:
                log.warning("adb connect %s: %s", self.addr, out.strip())
            return ok
        except Exception as e:  # noqa: BLE001
            log.warning("adb connect failed: %s", e)
            return False

    def close(self):
        with self._shell_lock:
            if self._shell and self._shell.poll() is None:
                try:
                    self._shell.stdin.close()
                    self._shell.kill()
                except Exception:  # noqa: BLE001
                    pass
            self._shell = None

    # -- one-shot ----------------------------------------------------------
    def shell(self, cmd: str, timeout: float = 8.0):
        argv = [self.bin] + (["-s", self.addr] if self.addr else []) + \
            ["shell", cmd]
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            raise RuntimeError(f"adb shell failed ({r.returncode}): "
                               f"{(r.stderr or '').strip()}")
        return r.stdout

    def _probe_no_tty(self) -> bool:
        try:
            r = subprocess.run(
                [self.bin] + (["-s", self.addr] if self.addr else []) +
                ["shell", "-T", "echo", "ok"],
                capture_output=True, text=True, timeout=8)
            return r.returncode == 0 and "ok" in (r.stdout or "")
        except Exception:  # noqa: BLE001
            return False

    # -- persistent raw shell ------------------------------------------------
    def persistent_send(self, line: str):
        """Run one shell line on the long-lived shell (fast path)."""
        with self._shell_lock:
            if self._shell is None or self._shell.poll() is not None:
                flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
                argv = [self.bin] + (["-s", self.addr] if self.addr else []) + \
                    ["shell"] + (["-T"] if self._no_tty else [])
                self._shell = subprocess.Popen(
                    argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, creationflags=flags)
                threading.Thread(target=self._drain, args=(self._shell,),
                                 daemon=True).start()
            try:
                self._shell.stdin.write((line + "\n").encode())
                self._shell.stdin.flush()
            except (BrokenPipeError, OSError):
                self._shell = None  # reopen on next call
                raise

    @staticmethod
    def _drain(proc):
        try:
            while proc.stdout.read(4096):
                pass
        except Exception:  # noqa: BLE001
            pass


# ───────────────────────── touch injectors ─────────────────────────────

@dataclass
class _Ptr:
    slot: int
    tracking: int
    gx: int = 0
    gy: int = 0


class AdbEvdevTouch:
    """Accurate multi-touch via raw evdev (the scrcpy-style path).

    talk protocol per sample (type B):
      down:  ABS_MT_SLOT i, ABS_MT_TRACKING_ID id, X, Y [, PRESSURE] [BTN_TOUCH 1] SYN
      move:  ABS_MT_SLOT i, X, Y, SYN
      up:    ABS_MT_SLOT i, ABS_MT_TRACKING_ID -1, SYN [BTN_TOUCH 0]
    """

    def __init__(self, adb_addr: str = "127.0.0.1:5555", guest_size=None,
                 adb_bin: str = None):
        self.adb = Adb(adb_addr, adb_bin)
        if not self.adb.connect():
            raise RuntimeError(
                f"cannot reach adb device {adb_addr} — is the emulator "
                "booted and its ADB debugging enabled (LDPlayer settings)? "
                "Override with --adb host:port (e.g. 127.0.0.1:5555)")
        self.guest_size = guest_size          # (w,h) override or None
        self.gw = self.gh = 0
        if guest_size:
            self.gw, self.gh = guest_size
        self.dev = None                       # parsed touch device
        self._slots: dict[int, _Ptr] = {}     # controller pointer id -> state
        self._next_tracking = 9000
        self._closed = False
        self._startup()

    # -- setup --------------------------------------------------------------
    def _startup(self):
        out = self.adb.shell("getevent -pl") or ""
        devs = parse_getevent_pl(out)
        self.dev = pick_touch_device(devs)
        if not self.dev:
            # Self-diagnose: dump the guest's ACTUAL device tree so the
            # report can be pasted as-is. Two very different causes:
            # (a) adb returned nothing (guest half-booted / wrong device)
            # (b) devices listed but none expose ABS_MT_POSITION_X/Y —
            #     an output-format drift we can adapt the parser to.
            raw = out.strip()
            shown = raw if len(raw) <= 3000 else raw[:3000] + \
                f"… (+{len(raw) - 3000} chars)"
            log.warning("getevent -pl raw output (paste this in a bug "
                        "report):\n%s", shown or "<EMPTY>")
            n = len(re.findall(r"\s*add device(?:\s+\d+)?\s*:\s*\S+", out))
            if n == 0:
                hint = ("adb shell returned no device list — is the guest "
                        "fully booted? Check:  adb -s %s shell getevent -pl"
                        % self.adb.addr)
            else:
                hint = ("%d input device(s) listed but none report "
                        "ABS_MT_POSITION_X/Y (LDPlayer guests often expose "
                        "no multi-touch device at all) — multi-touch is then "
                        "impossible over evdev; 'input tap' (adb) or win32 "
                        "window-message input still work. Full list:  "
                        "adb -s %s shell getevent -pl"
                        % (n, self.adb.addr))
            raise RuntimeError("no multi-touch input device found (%s)"
                               % hint)
        if not (self.gw and self.gh):
            self.refresh_guest_size()
        log.info("evdev touch device: %s abs=%s slot=%s tracking=%s guest=%dx%d",
                 self.dev["path"], self.dev["abs"], self.dev.get("slot"),
                 self.dev.get("tracking_id"), self.gw, self.gh)

    def refresh_guest_size(self):
        if self.guest_size:                    # explicit override wins
            return
        try:
            size = parse_wm_size(self.adb.shell("wm size"))
            if size:
                self.gw, self.gh = size
        except Exception as e:  # noqa: BLE001
            log.debug("wm size failed: %s", e)

    # -- input plane interface ----------------------------------------------
    def touch(self, pointers):
        """pointers: [{'id':N,'x':0..1,'y':0..1,'phase':'down|move|up|cancel'}]"""
        if self._closed or not (self.gw and self.gh):
            return
        events = []
        active_before = len(self._slots)
        for p in pointers:
            pid = p.get("id", 0)
            phase = p.get("phase", "move")
            gx, gy = guest_xy(p.get("x", 0), p.get("y", 0), self.gw, self.gh)
            if phase == "down":
                first = not self._slots          # computed BEFORE inserting
                ptr = self._slots.get(pid)
                if ptr is None:
                    ptr = _Ptr(slot=len(self._slots), tracking=self._next_tracking)
                    self._next_tracking += 1
                    self._slots[pid] = ptr
                events += self._ptr_events(ptr, gx, gy, new=True,
                                           touch_down=first)
            elif phase == "move":
                ptr = self._slots.get(pid)
                if ptr is not None:
                    events += self._ptr_events(ptr, gx, gy)
            elif phase in ("up", "cancel"):
                ptr = self._slots.pop(pid, None)
                if ptr is not None:
                    events += self._up_events(ptr)
        if not events:
            return
        active_after = len(self._slots)
        if active_before and not active_after:
            events += [(EV_KEY, BTN_TOUCH, 0), (EV_SYN, SYN_REPORT, 0)]
        self._send(build_sendevent_line(self.dev["path"], events))

    def _ptr_events(self, ptr: _Ptr, gx, gy, new=False, touch_down=False):
        ax = to_abs_units(gx, self.gw, *self.dev["abs"]["x"])
        ay = to_abs_units(gy, self.gh, *self.dev["abs"]["y"])
        ev = []
        if self.dev.get("slot"):
            ev.append((EV_ABS, ABS_MT_SLOT, ptr.slot))
        if new:
            ev.append((EV_ABS, ABS_MT_TRACKING_ID, ptr.tracking))
        if touch_down and self.dev.get("btn_touch"):
            ev.append((EV_KEY, BTN_TOUCH, 1))
        ev += [(EV_ABS, ABS_MT_POSITION_X, ax), (EV_ABS, ABS_MT_POSITION_Y, ay)]
        if new and "p" in self.dev.get("abs", {}):
            lo, hi = self.dev["abs"]["p"]
            ev.append((EV_ABS, ABS_MT_PRESSURE, (lo + hi) // 2 or 1))
        ev.append((EV_SYN, SYN_REPORT, 0))
        ptr.gx, ptr.gy = gx, gy
        return ev

    def _up_events(self, ptr: _Ptr):
        ev = []
        if self.dev.get("slot"):
            ev.append((EV_ABS, ABS_MT_SLOT, ptr.slot))
        if self.dev.get("tracking_id") or True:
            ev.append((EV_ABS, ABS_MT_TRACKING_ID, -1))
        ev.append((EV_SYN, SYN_REPORT, 0))
        return ev

    def _send(self, line: str):
        try:
            self.adb.persistent_send(line)
        except Exception as e:  # noqa: BLE001
            log.debug("sendevent failed: %s", e)

    def scroll(self, nx, ny, dy):
        if not (self.gw and self.gh):
            return
        x, y = guest_xy(nx, ny, self.gw, self.gh)
        dist = min(300, max(40, 80 * abs(int(dy or 1))))
        y2 = y - dist if (dy or 0) > 0 else y + dist
        self._send(f"input swipe {x} {y} {x} {y2} 120")

    def key(self, vk, down):
        if not down:
            return
        code = VK_TO_KEYCODE.get(int(vk or 0))
        if code:
            self._send(f"input keyevent {code}")

    def text(self, s):
        if s:
            self._send("input text " + shell_quote_text(str(s)))

    def close(self):
        self._closed = True
        try:
            if self._slots:
                events = []
                for ptr in list(self._slots.values()):
                    events += self._up_events(ptr)
                events += [(EV_KEY, BTN_TOUCH, 0), (EV_SYN, SYN_REPORT, 0)]
                self._slots.clear()
                self._send(build_sendevent_line(self.dev["path"], events))
        except Exception:  # noqa: BLE001
            pass
        self.adb.close()


def active_touch(slots) -> bool:
    return bool(slots)


class AdbInputTouch:
    """`input tap` / `input swipe` fallback — single pointer, works anywhere."""

    CLICK_TOL = 12          # guest px; below this a press-release = tap
    CLICK_MS = 600

    def __init__(self, adb_addr: str = "127.0.0.1:5555", guest_size=None,
                 adb_bin: str = None):
        self.adb = Adb(adb_addr, adb_bin)
        if not self.adb.connect():
            raise RuntimeError(
                f"cannot reach adb device {adb_addr} — is the emulator "
                "booted and its ADB debugging enabled (LDPlayer settings)? "
                "Override with --adb host:port (e.g. 127.0.0.1:5555)")
        self.guest_size = guest_size
        self.gw = self.gh = 0
        if guest_size:
            self.gw, self.gh = guest_size
        else:
            self.refresh_guest_size()
        self._press = None    # (gx, gy, t0) while pointer 0 is down
        self._last = None
        self._multi_warned = False
        self._closed = False

    def refresh_guest_size(self):
        if self.guest_size:
            return
        try:
            size = parse_wm_size(self.adb.shell("wm size"))
            if size:
                self.gw, self.gh = size
        except Exception as e:  # noqa: BLE001
            log.debug("wm size failed: %s", e)

    def touch(self, pointers):
        if self._closed or not (self.gw and self.gh):
            return
        if len(pointers) > 1 and not self._multi_warned:
            self._multi_warned = True
            log.warning("multi-touch requested but --input adb only supports "
                        "one pointer; use --input adb-evdev for real MT")
        p = pointers[0]
        gx, gy = guest_xy(p.get("x", 0), p.get("y", 0), self.gw, self.gh)
        phase = p.get("phase", "move")
        if phase == "down":
            self._press = (gx, gy, time.monotonic())
            self._last = (gx, gy)
        elif phase == "move":
            self._last = (gx, gy)
        elif phase in ("up", "cancel") and self._press:
            self._last = (gx, gy)      # pointer-up carries the final position
            x0, y0, t0 = self._press
            dur = int((time.monotonic() - t0) * 1000)
            x1, y1 = self._last or (x0, y0)
            self._press = None
            if abs(x1 - x0) <= self.CLICK_TOL and abs(y1 - y0) <= self.CLICK_TOL:
                self._send(f"input tap {x1} {y1}")
            else:
                self._send(f"input swipe {x0} {y0} {x1} {y1} "
                           f"{max(80, min(1000, dur or 200))}")

    def scroll(self, nx, ny, dy):
        if not (self.gw and self.gh):
            return
        x, y = guest_xy(nx, ny, self.gw, self.gh)
        dist = min(300, max(40, 80 * abs(int(dy or 1))))
        y2 = y - dist if (dy or 0) > 0 else y + dist
        self._send(f"input swipe {x} {y} {x} {y2} 120")

    def key(self, vk, down):
        if not down:
            return
        code = VK_TO_KEYCODE.get(int(vk or 0))
        if code:
            self._send(f"input keyevent {code}")

    def text(self, s):
        if s:
            self._send("input text " + shell_quote_text(str(s)))

    def _send(self, line):
        try:
            self.adb.persistent_send(line)
        except Exception as e:  # noqa: BLE001
            log.debug("input cmd failed: %s", e)

    def close(self):
        self._closed = True
        self.adb.close()


# ───────────────────────── ldconsole autodetect ────────────────────────

@dataclass
class LDInfo:
    adb: str
    window: str
    index: int = 0
    title: str = ""
    running: bool = True
    extra: dict = field(default_factory=dict)


def find_ldconsole(ld_dir: str = None):
    """Locate ldconsole.exe (LDPlayer's management CLI)."""
    cands = []
    if ld_dir:
        cands.append(os.path.join(ld_dir, "ldconsole.exe"))
    if shutil.which("ldconsole"):
        cands.append(shutil.which("ldconsole"))
    for env in ("LDPLAYER_HOME", "LDPLAYER_DIR"):
        if os.environ.get(env):
            cands.append(os.path.join(os.environ[env], "ldconsole.exe"))
    cands += [r"C:\LDPlayer\LDPlayer9\ldconsole.exe",
              r"C:\LDPlayer\ldconsole.exe",
              r"D:\LDPlayer\LDPlayer9\ldconsole.exe",
              r"D:\Program Files\LDPlayer\LDPlayer9\ldconsole.exe"]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


def parse_ldconsole_list2(out: str):
    """Parse `ldconsole list2` lines.

    Format: index,title,top_hwnd,bind_hwnd,android_started,pid,vbox_pid,adb_port
    (fields can be quoted; titles may contain GBK/UTF-8 Chinese).

    NOTE: the column layout has drifted across ldconsole builds — some
    report a number that is NOT a listening adb port (e.g. the guest
    width) in that slot. Callers must treat adb_port as a CANDIDATE and
    verify reachability (see probe_adb / detect_ldplayer).
    """
    infos = []
    for line in out.splitlines():
        parts = [p.strip().strip('"') for p in line.strip().strip('"').split(",")]
        if len(parts) < 8 or not parts[0].isdigit():
            continue
        try:
            infos.append({
                "index": int(parts[0]), "title": parts[1],
                "running": parts[4] not in ("0", "-1", ""),
                "pid": parts[5], "adb_port": parts[7],
            })
        except (ValueError, IndexError):
            continue
    return infos


def probe_adb(addr: str, adb_bin: str = None) -> bool:
    """True if `addr` is an adb endpoint that answers a shell command."""
    try:
        a = Adb(addr, adb_bin)
        if not a.connect():
            return False
        out = a.shell("echo ok", timeout=4)
        return out.strip().endswith("ok")
    except Exception:  # noqa: BLE001
        return False


def detect_ldplayer(ld_dir: str = None, adb_bin: str = None) -> "LDInfo | None":
    """Best-effort: find a running LDPlayer instance and its adb endpoint.

    ldconsole's reported adb port is only a candidate (see the parsing
    note above), so we probe it plus the classic emulator ports
    (5555/5557/5556) and return the first endpoint that actually answers
    an adb shell. If none do, we return the default 5555 endpoint anyway
    (the caller's AdbEvdevTouch init will surface the actionable error).
    """
    console = find_ldconsole(ld_dir)
    if not console:
        log.info("ldconsole.exe not found — using default adb 127.0.0.1:5555")
        return None
    try:
        r = subprocess.run([console, "list2"], capture_output=True,
                           text=True, timeout=10)
        infos = parse_ldconsole_list2(r.stdout or "")
    except Exception as e:  # noqa: BLE001
        log.warning("ldconsole list2 failed: %s", e)
        return None
    running = [i for i in infos if i["running"]]
    if not running:
        log.warning("LDPlayer installed but no running instance — start one")
        return None
    inst = running[0]
    reported = inst.get("adb_port") or ""
    candidates = []
    if reported.isdigit() and 1024 <= int(reported) <= 65535:
        candidates.append(reported)
    for p in ("5555", "5557", "5556"):
        if p not in candidates:
            candidates.append(p)
    for port in candidates:
        addr = f"127.0.0.1:{port}"
        if probe_adb(addr, adb_bin):
            if port != reported:
                log.info("adb: ldconsole-reported port %r is not listening "
                         "— using probed endpoint %s", reported, addr)
            return LDInfo(adb=addr, window=inst["title"] or "LDPlayer",
                          index=inst["index"], title=inst["title"], extra=inst)
    log.warning("adb: no reachable endpoint among [%s] — is the instance "
                "booted and ADB debugging enabled? Using default 5555; "
                "override with --adb host:port", ", ".join(candidates))
    return LDInfo(adb="127.0.0.1:5555", window=inst["title"] or "LDPlayer",
                  index=inst["index"], title=inst["title"], extra=inst)


def build_touch(adb_addr: str = "127.0.0.1:5555", guest_size=None,
                adb_bin: str = None, prefer_evdev: bool = True,
                allow_fallback: bool = False):
    """Construct the guest touch injector, degrading gracefully.

    Returns (injector, plane_name) where plane_name is "adb-evdev" or
    "adb (input tap fallback)". With prefer_evdev the accurate raw-evdev
    plane is tried first; if its startup fails (guest reports no ABS_MT
    device, getevent format drift, …) and allow_fallback is set — which
    the agent enables when --ldplayer auto-selected the input backend —
    we log the reason and fall back to the universal `input tap` plane
    (single pointer, ~100 ms/event) instead of dying. An EXPLICIT
    --input adb-evdev keeps allow_fallback=False so failures are loud
    (the diagnostics in the log are what we need in a bug report).
    """
    if prefer_evdev:
        try:
            return AdbEvdevTouch(adb_addr, guest_size, adb_bin), "adb-evdev"
        except Exception as e:  # noqa: BLE001 — degrade or re-raise
            if not allow_fallback:
                raise
            log.warning("evdev touch plane unavailable (%s)\n"
                        "falling back to 'input tap' — single pointer, "
                        "taps/drags/keys still work; pinch does not", e)
    return AdbInputTouch(adb_addr, guest_size, adb_bin), "adb (input tap)"
