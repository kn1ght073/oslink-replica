#!/usr/bin/env python3
"""Unit tests for the LDPlayer input plane (controlled/ldplayer.py).

Run:  python3 test_ldplayer.py [path-to-controlled-dir]
All helpers here are pure/parse-only, so this runs with no device and no
adb installed. The injectors are exercised against a FakeAdb that records
the shell lines it would have sent.
"""
import importlib.util
import sys
from pathlib import Path

SRC = Path(sys.argv[1] if len(sys.argv) > 1 else
           Path(__file__).parent.parent / "controlled") / "ldplayer.py"

spec = importlib.util.spec_from_file_location("ldplayer_mod", SRC)
ld = importlib.util.module_from_spec(spec)
sys.modules["ldplayer_mod"] = ld
spec.loader.exec_module(ld)

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  [{extra}]"))


# ── 1. parse_wm_size ────────────────────────────────────────────────────
check("wm size: physical only",
      ld.parse_wm_size("Physical size: 1280x720\n") == (1280, 720))
check("wm size: override wins",
      ld.parse_wm_size("Physical size: 1280x720\nOverride size: 960x540\n")
      == (960, 540))
check("wm size: garbage tolerated", ld.parse_wm_size("") is None)

# ── 2. parse_getevent_pl ────────────────────────────────────────────────
GETEVENT_SAMPLE = """
add device: /dev/input/event3
  name:     "VirtualKbd"
  events:
    KEY (0001): KEY_HOME  KEY_BACK

add device: /dev/input/event5
  name:     "apsoc virtual touch"
  events:
    KEY (0001): BTN_TOUCH
    ABS (0003): ABS_MT_SLOT  : value 0, min 0, max 9, fuzz 0, flat 0, resolution 0
                 ABS_MT_POSITION_X  : value 0, min 0, max 32767, fuzz 0, flat 0, resolution 0
                 ABS_MT_POSITION_Y  : value 0, min 0, max 32767, fuzz 0, flat 0, resolution 0
                 ABS_MT_TRACKING_ID : value 0, min 0, max 65535, fuzz 0, flat 0, resolution 0
    SYN (0000): SYN_REPORT
"""
devs = ld.parse_getevent_pl(GETEVENT_SAMPLE)
check("getevent: keyboard device filtered out", len(devs) == 1)
d = devs[0] if devs else {}
check("getevent: touch device found", d.get("path") == "/dev/input/event5")
check("getevent: abs ranges parsed", d.get("abs", {}).get("x") == (0, 32767)
      and d.get("abs", {}).get("y") == (0, 32767))
check("getevent: btn_touch seen", d.get("btn_touch") is True)
check("getevent: tracking_id seen", d.get("tracking_id") is True)
check("pick_touch_device prefers mt device",
      (ld.pick_touch_device(devs) or {}).get("path") == "/dev/input/event5")
check("pick_touch_device on empty list", ld.pick_touch_device([]) is None)

# Regression (real device, 2026-10-30): AOSP getevent.c prints an INDEX —
# "add device 1: /dev/input/event4" — and the old regex ("add device:")
# matched nothing on real hardware while the (wrong-format) fixtures here
# stayed green. Accept BOTH spellings.
GETEVENT_REAL = """add device 1: /dev/input/event4
  name:     "mouse"
  events:
    KEY (0001): BTN_MOUSE             BTN_RIGHT             BTN_MIDDLE
    REL (0002): REL_X                 REL_Y                 REL_WHEEL
  input props:
    INPUT_PROP_DIRECT

add device 2: /dev/input/event3
  name:     "gpio"
  events:
    KEY (0001): KEY_VOLUMEDOWN        KEY_VOLUMEUP
    SW  (0005): SW_LID

add device 3: /dev/input/event2
  name:     "input"
  events:
    KEY (0001): KEY_ESC               KEY_1                 KEY_Q

add device 4: /dev/input/event1
  name:     "vbox touchscreen"
  events:
    KEY (0001): BTN_TOUCH
    ABS (0003): ABS_MT_SLOT           : value 0, min 0, max 9
                 ABS_MT_POSITION_X    : value 0, min 0, max 1280
                 ABS_MT_POSITION_Y    : value 0, min 0, max 720
                 ABS_MT_TRACKING_ID   : value 0, min 0, max 65535
"""
devs_real = ld.parse_getevent_pl(GETEVENT_REAL)
check("getevent real format: parses 'add device N:'",
      [d["path"] for d in devs_real] == ["/dev/input/event1"],
      str([d["path"] for d in devs_real]))
check("getevent real format: abs ranges parsed",
      bool(devs_real) and devs_real[0]["abs"].get("x") == (0, 1280)
      and devs_real[0]["abs"].get("y") == (0, 720))
check("getevent real format: slot+tracking seen",
      bool(devs_real) and devs_real[0]["slot"] and devs_real[0]["tracking_id"])

# LDPlayer-realistic: some guests expose NO ABS_MT device at all (mouse
# with INPUT_PROP_DIRECT only). The parser must report zero usable
# devices (evdev plane then degrades to `input tap` / win32).
LD_NO_MT = """add device 1: /dev/input/event4
  name:     "mouse"
  events:
    KEY (0001): BTN_MOUSE
    REL (0002): REL_X                 REL_Y

add device 2: /dev/input/event2
  name:     "input"
  events:
    KEY (0001): KEY_ESC               KEY_1
"""
check("getevent: LDPlayer no-MT guest -> zero touch devices",
      ld.parse_getevent_pl(LD_NO_MT) == [])

# ── 3. coordinate math ─────────────────────────────────────────────────
check("guest_xy maps normalized to pixels",
      ld.guest_xy(0.5, 0.5, 1280, 720) == (640, 359)
      or ld.guest_xy(0.5, 0.5, 1280, 720) == (640, 360))
check("guest_xy clamps", ld.guest_xy(-1, 2, 1280, 720) == (0, 719))
check("to_abs_units scales guest px -> evdev units",
      ld.to_abs_units(0, 1280, 0, 32767) == 0
      and ld.to_abs_units(1279, 1280, 0, 32767) == 32767)
check("to_abs_units honors nonzero min",
      ld.to_abs_units(500, 1000, 100, 200) == 150)

# ── 4. fit_rect_to_aspect (guest-aspect crop) ──────────────────────────
check("fit: exact aspect untouched", ld.fit_rect_to_aspect(10, 20, 1600, 900, 16 / 9)
      == (10, 20, 1600, 900))
x, y, w, h = ld.fit_rect_to_aspect(0, 0, 1600, 1000, 16 / 9)
check("fit: too-wide rect trimmed sides, centered",
      w == 1600 and h == 900 and y == 50 and x == 0, f"{x},{y},{w},{h}")
x, y, w, h = ld.fit_rect_to_aspect(0, 0, 1600, 1000, 9 / 16)   # portrait game
check("fit: portrait aspect trims sides",
      w == 562 or w == 564, f"w={w}")   # 1000*9/16 = 562.5 -> even
check("fit: degenerate input tolerated",
      ld.fit_rect_to_aspect(0, 0, 0, 0, 16 / 9) == (0, 0, 0, 0))

# ── 5. build_sendevent_line ────────────────────────────────────────────
line = ld.build_sendevent_line("/dev/input/event5",
                               [(3, 47, 0), (3, 57, 9000), (0, 0, 0)])
check("sendevent line format",
      line == "sendevent /dev/input/event5 3 47 0; "
              "sendevent /dev/input/event5 3 57 9000; "
              "sendevent /dev/input/event5 0 0 0", line)

# ── 6. VK -> Android keycode map ────────────────────────────────────────
check("keymap: enter->66", ld.VK_TO_KEYCODE[0x0D] == 66)
check("keymap: esc->BACK(4)", ld.VK_TO_KEYCODE[0x1B] == 4)
check("keymap: win->HOME(3)", ld.VK_TO_KEYCODE[0x5B] == 3)
check("keymap: arrows", ld.VK_TO_KEYCODE[0x25] == 21)

# ── 7. shell quoting for input text ─────────────────────────────────────
check("text quoting survives spaces",
      ld.shell_quote_text("hello world") == "'hello world'")
q = ld.shell_quote_text("it's")
check("text quoting escapes single quotes", "'" not in q[1:-1] or q == "'it'\\''s'", q)

# ── 8. AdbInputTouch gesture coalescing (fake adb) ──────────────────────
class FakeAdb:
    # signature mirrors the real Adb(addr, adb_bin=None)
    def __init__(self, addr=None, adb_bin=None,
                 wm="Physical size: 1280x720\n", gev=GETEVENT_SAMPLE):
        self.addr = addr
        self.lines, self.wm, self.gev = [], wm, gev
    def connect(self):
        return True
    def shell(self, cmd, timeout=8.0):
        if cmd == "wm size":
            return self.wm
        if cmd == "getevent -pl":
            return self.gev
        return ""
    def persistent_send(self, line):
        self.lines.append(line)
    def close(self):
        pass

orig_adb = ld.Adb
ld.Adb = FakeAdb
try:
    t = ld.AdbInputTouch(adb_addr="fake:1")
    # small movement -> tap
    t.touch([{"id": 0, "x": 0.5, "y": 0.5, "phase": "down"}])
    t.touch([{"id": 0, "x": 0.501, "y": 0.5, "phase": "move"}])
    t.touch([{"id": 0, "x": 0.501, "y": 0.501, "phase": "up"}])
    check("input mode: small gesture -> input tap",
          any(l.startswith("input tap ") for l in t.adb.lines), t.adb.lines)
    # big movement -> swipe
    t.adb.lines.clear()
    t.touch([{"id": 0, "x": 0.2, "y": 0.8, "phase": "down"}])
    for i in range(10):
        t.touch([{"id": 0, "x": 0.2 + 0.05 * i, "y": 0.8 - 0.03 * i, "phase": "move"}])
    t.touch([{"id": 0, "x": 0.7, "y": 0.5, "phase": "up"}])
    swipes = [l for l in t.adb.lines if l.startswith("input swipe ")]
    check("input mode: drag -> one input swipe", len(swipes) == 1, t.adb.lines)
    check("input mode: swipe endpoints normalized correctly",
          swipes and swipes[0].startswith("input swipe 256 575 895 360"), swipes)
    # key + text
    t.adb.lines.clear()
    t.key(0x0D, True)
    t.key(0x0D, False)     # up is ignored
    t.text("hi there")
    check("input mode: keyevent once per press",
          t.adb.lines.count("input keyevent 66") == 1, t.adb.lines)
    check("input mode: text quoted", any("input text " in l for l in t.adb.lines))

    # ── 9. AdbEvdevTouch multi-touch stream (fake adb) ───────────────────
    e = ld.AdbEvdevTouch(adb_addr="fake:1", guest_size=(1280, 720))
    e.adb.lines.clear()
    e.touch([{"id": 100, "x": 0.25, "y": 0.75, "phase": "down"}])
    down_line = e.adb.lines[-1] if e.adb.lines else ""
    check("evdev: down has slot+tracking+btn",
          "3 47 0" in down_line and "3 57 9000" in down_line
          and "1 330 1" in down_line and "0 0 0" in down_line, down_line)
    # guest(0.25,0.75) on 1280x720 -> px(320,539) -> abs units
    ax = ld.to_abs_units(ld.guest_xy(0.25, 0.75, 1280, 720)[0], 1280, 0, 32767)
    check("evdev: coordinates scaled to abs range",
          f"3 53 {ax}" in down_line, down_line)
    e.touch([{"id": 100, "x": 0.3, "y": 0.75, "phase": "move"}])
    move_line = e.adb.lines[-1]
    check("evdev: move has no new tracking id",
          "3 57" not in move_line and "1 330" not in move_line, move_line)
    axm = ld.to_abs_units(ld.guest_xy(0.3, 0.75, 1280, 720)[0], 1280, 0, 32767)
    check("evdev: move updates position", f"3 53 {axm}" in move_line, move_line)
    # second finger while first still down
    e.touch([{"id": 200, "x": 0.5, "y": 0.5, "phase": "down"}])
    check("evdev: second pointer gets slot 1",
          "3 47 1" in e.adb.lines[-1], e.adb.lines[-1])
    e.touch([{"id": 100, "x": 0.25, "y": 0.75, "phase": "up"}])
    up_line = [l for l in e.adb.lines if "3 57 -1" in l]
    check("evdev: up releases with tracking -1", len(up_line) == 1, e.adb.lines)
    check("evdev: BTN_TOUCH still held (finger 2 alive)",
          "1 330 0" not in e.adb.lines[-1], e.adb.lines[-1])
    e.touch([{"id": 200, "x": 0.5, "y": 0.5, "phase": "up"}])
    last = e.adb.lines[-1]
    check("evdev: BTN_TOUCH released after last finger",
          "1 330 0" in last, last)
    e.close()
    check("evdev: close releases everything", "3 57 -1" in e.adb.lines[-1])
finally:
    ld.Adb = orig_adb

# ── 10. ldconsole list2 parsing ─────────────────────────────────────────
LIST2 = ('0,LDPlayer,0,0,0,0,0,5555,0\n'
         '1,"LDPlayer-2",0,0,0,0,0,5557,0\n'
         'garbage line\n')
infos = ld.parse_ldconsole_list2(LIST2)
check("ldconsole: 2 instances parsed", len(infos) == 2, infos)
check("ldconsole: fields mapped",
      infos and infos[1]["title"] == "LDPlayer-2"
      and infos[1]["adb_port"] == "5557", infos)

# ── 11. detect_ldplayer port probing (column-drift regression) ──────────
# Regression: some ldconsole builds report the guest WIDTH where the adb
# port belongs (e.g. "1280"), and the agent used to trust it blindly ->
# "cannot reach adb device 127.0.0.1:1280". detect_ldplayer now probes
# the reported port plus 5555/5557/5556 and returns the one that answers.
import types

RUNNING_LIST2 = "0,LDPlayer,658554,658552,1,18216,23452,1280,1600x900\n"
_probes, _orig_probe, _orig_find = [], ld.probe_adb, ld.find_ldconsole
_orig_run = ld.subprocess.run
try:
    ld.find_ldconsole = lambda d=None: r"C:\LDPlayer\LDPlayer9\ldconsole.exe"
    ld.subprocess.run = lambda *a, **k: types.SimpleNamespace(
        stdout=RUNNING_LIST2)

    def _fake_probe(addr, adb_bin=None):
        _probes.append(addr)
        return addr.endswith(":5555")
    ld.probe_adb = _fake_probe
    _probes.clear()
    info = ld.detect_ldplayer(None)
    check("detect: dead reported port falls back to probed 5555",
          info is not None and info.adb == "127.0.0.1:5555", info)
    check("detect: candidates probed in order (reported first)",
          _probes == ["127.0.0.1:1280", "127.0.0.1:5555"], _probes)
    check("detect: window title carried over",
          info is not None and info.window == "LDPlayer", info)

    ld.probe_adb = lambda addr, adb_bin=None: addr.endswith(":1280")
    info2 = ld.detect_ldplayer(None)
    check("detect: working reported port is kept",
          info2 is not None and info2.adb == "127.0.0.1:1280", info2)

    ld.probe_adb = lambda addr, adb_bin=None: False
    info3 = ld.detect_ldplayer(None)
    check("detect: all probes dead -> default 5555 endpoint",
          info3 is not None and info3.adb == "127.0.0.1:5555", info3)

    ld.find_ldconsole = lambda d=None: None
    check("detect: no ldconsole -> None", ld.detect_ldplayer(None) is None)
finally:
    ld.probe_adb, ld.find_ldconsole = _orig_probe, _orig_find
    ld.subprocess.run = _orig_run

# ── 12. evdev startup self-diagnosis (empty / drifted getevent) ─────────
NO_MT_OUTPUT = ('add device: /dev/input/event2\n'
                '  name:     "VirtualKbd"\n'
                '  events:\n'
                '    KEY (0001): KEY_HOME\n')

class FakeAdbEmpty(FakeAdb):
    def __init__(self, addr=None, adb_bin=None):
        super().__init__(addr, adb_bin, gev="")

class FakeAdbNoMt(FakeAdb):
    def __init__(self, addr=None, adb_bin=None):
        super().__init__(addr, adb_bin, gev=NO_MT_OUTPUT)

ld.Adb = FakeAdbEmpty
try:
    try:
        ld.AdbEvdevTouch(adb_addr="fake:1", guest_size=(1280, 720))
        check("evdev diag: empty getevent raises", False)
    except RuntimeError as e:
        check("evdev diag: empty getevent raises",
              "no device list" in str(e), str(e))

    ld.Adb = FakeAdbNoMt
    try:
        ld.AdbEvdevTouch(adb_addr="fake:1", guest_size=(1280, 720))
        check("evdev diag: devices-but-no-MT raises", False)
    except RuntimeError as e:
        check("evdev diag: devices-but-no-MT raises",
              "1 input device(s)" in str(e), str(e))
finally:
    ld.Adb = orig_adb

# ── 13. build_touch graceful degradation ────────────────────────────────
class _Boom:
    def __init__(self, *a, **k):
        raise RuntimeError("no multi-touch input device found (boom)")

_orig_ev, _orig_in = ld.AdbEvdevTouch, ld.AdbInputTouch
try:
    ld.Adb = FakeAdb                      # evdev + input-tap both work
    t, name = ld.build_touch("fake:1", (1280, 720))
    check("build_touch: evdev preferred when it works",
          name == "adb-evdev" and isinstance(t, _orig_ev), name)
    t.close()

    ld.AdbEvdevTouch = _Boom              # evdev plane dies...
    t, name = ld.build_touch("fake:1", (1280, 720), allow_fallback=True)
    check("build_touch: fallback engages when allowed",
          name == "adb (input tap)" and isinstance(t, _orig_in), name)
    t.close()

    try:
        ld.build_touch("fake:1", (1280, 720), allow_fallback=False)
        check("build_touch: explicit evdev fails loudly", False)
    except RuntimeError:
        check("build_touch: explicit evdev fails loudly", True)

    t, name = ld.build_touch("fake:1", (1280, 720), prefer_evdev=False)
    check("build_touch: prefer_evdev=False -> input tap directly",
          name == "adb (input tap)" and isinstance(t, _orig_in), name)
    t.close()
finally:
    ld.AdbEvdevTouch, ld.AdbInputTouch = _orig_ev, _orig_in
    ld.Adb = orig_adb

print()
print(f"ldplayer: {len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
