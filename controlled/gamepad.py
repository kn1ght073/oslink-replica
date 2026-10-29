#!/usr/bin/env python3
"""
gamepad.py — CONTROLLED side gamepad mapping (task #16b).

The wire format is an XINPUT_GAMEPAD snapshot (rc.Msg GAMEPAD / JSON
{"type":"pad"}) — the same shape the original OSLink protocol carries in
its VirtualPadKeyEventReq (io.oslink.link): one button bitmap, two analog
triggers (0..255) and four 16-bit thumb axes (-32768..32767, Y up). The
controller sends snapshots on state changes; this module turns them into
local input events:

  * BUTTONS: bitmap diffed against the previous snapshot per pad — only
    transitions are injected (a held button sends exactly one key-down,
    no matter how many snapshots repeat it).
  * STICKS/TRIGGERS: analog axes have no keyboard equivalent, so they are
    mapped through a Schmitt trigger (press threshold + lower release
    threshold) into the same key-event stream — a stick becomes up to
    4 directional keys (diagonals work), a trigger becomes one key.

Profiles (why the agent maps, not the controller): the machine being
controlled knows what input it can actually take.

  * "android" (default with --ldplayer): buttons map to Android KEYCODE_
    BUTTON_* / DPAD_* and are injected through the same ADB path as the
    keyboard (input keyevent). The guest (LDPlayer + its games) sees a
    controller; apps that read stick values natively still only get the
    thresholded keys — a documented limitation of `input keyevent`.
  * "desktop" (default otherwise): buttons map to Windows VK_* codes and
    go through the same injector as the keyboard (SendInput /
    pyautogui / xdotool). The built-in table is a generic WASD layout;
    edit DESKTOP_TABLE to taste.

Auto profile pick: android when the agent has an Android touch injector
(--ldplayer), desktop otherwise. --pad-profile overrides.
"""
from __future__ import annotations

import logging
import math

log = logging.getLogger("gamepad")

__all__ = ["GamepadMapper", "PAD_BUTTONS", "state_from_browser"]

# ────────────────────── XInput button bitmap ──────────────────────────
# identical to the original's PadButtonsValue enum (LDMessage.proto)
PAD_BUTTONS = {
    "DPAD_UP": 0x0001, "DPAD_DOWN": 0x0002, "DPAD_LEFT": 0x0004,
    "DPAD_RIGHT": 0x0008, "START": 0x0010, "BACK": 0x0020,
    "L3": 0x0040, "R3": 0x0080, "LB": 0x0100, "RB": 0x0200,
    "A": 0x1000, "B": 0x2000, "X": 0x4000, "Y": 0x8000,
}
A = PAD_BUTTONS["A"]          # noqa: E741 (short on purpose)
B = PAD_BUTTONS["B"]
X = PAD_BUTTONS["X"]
Y = PAD_BUTTONS["Y"]
LB = PAD_BUTTONS["LB"]
RB = PAD_BUTTONS["RB"]
BACK = PAD_BUTTONS["BACK"]
START = PAD_BUTTONS["START"]
L3 = PAD_BUTTONS["L3"]
R3 = PAD_BUTTONS["R3"]
DU = PAD_BUTTONS["DPAD_UP"]
DD = PAD_BUTTONS["DPAD_DOWN"]
DL = PAD_BUTTONS["DPAD_LEFT"]
DR = PAD_BUTTONS["DPAD_RIGHT"]

# browser Gamepad API "standard" mapping: button index -> XInput bit
# (0=A/cross 1=B/circle 2=X/square 3=Y/triangle 4=LB 5=RB 6=LT 7=RT
#  8=back 9=start 10=L3 11=R3 12..15=dpad 16=guide — no XInput bit)
STANDARD_BUTTON_BITS = [A, B, X, Y, LB, RB, None, None,
                        BACK, START, L3, R3, DU, DD, DL, DR, None]

# ────────────────────── analog thresholds ──────────────────────────────
# Schmitt triggers: press above ON, release below OFF — the gap prevents
# a key-down/up chatter when the axis hovers at one threshold.
STICK_ON, STICK_OFF = 0.50, 0.35     # normalized -1..1
TRIGGER_ON, TRIGGER_OFF = 64, 32     # 0..255 scale


# ────────────────────── mapping tables ─────────────────────────────────

# Android keycodes (input keyevent; AOSP KeyEvent)
ANDROID_TABLE = {
    # bitmap bit -> KEYCODE (button events)
    "bits": {
        A: 96,     # KEYCODE_BUTTON_A
        B: 97,     # KEYCODE_BUTTON_B
        X: 99,     # KEYCODE_BUTTON_X
        Y: 100,    # KEYCODE_BUTTON_Y
        LB: 102,   # KEYCODE_BUTTON_L1
        RB: 103,   # KEYCODE_BUTTON_R1
        BACK: 109,  # KEYCODE_BUTTON_SELECT
        START: 108,  # KEYCODE_BUTTON_START
        L3: 106,   # KEYCODE_BUTTON_THUMBL
        R3: 107,   # KEYCODE_BUTTON_THUMBR
        DU: 19,    # KEYCODE_DPAD_UP
        DD: 20,    # KEYCODE_DPAD_DOWN
        DL: 21,    # KEYCODE_DPAD_LEFT
        DR: 22,    # KEYCODE_DPAD_RIGHT
    },
    # analog source -> KEYCODE (thresholded)
    "lt": 104, "rt": 105,                       # BUTTON_L2 / BUTTON_R2
    "lx+": 22, "lx-": 21, "ly+": 19, "ly-": 20,  # dpad via left stick
    "rx+": 22, "rx-": 21, "ry+": 19, "ry-": 20,  # dpad via right stick
}

# Desktop (Windows VK_* — the same codes the key plane already uses).
# A generic WASD-game starting point; edit to taste. On macOS the VK
# codes go through agent.py's VK_TO_PA translation like normal keys.
DESKTOP_TABLE = {
    "bits": {
        A: 0x20,     # SPACE (jump)
        B: 0x1B,     # ESC (menu/back)
        X: 0x58,     # 'X'
        Y: 0x59,     # 'Y'
        LB: 0x51,    # 'Q'
        RB: 0x45,    # 'E'
        BACK: 0x09,  # TAB (inventory)
        START: 0x50,  # 'P' (pause — B already owns ESC, the other menu key)
        L3: 0x46,    # 'F' (interact)
        R3: 0x52,    # 'R' (reload)
        DU: 0x57,    # 'W'
        DD: 0x53,    # 'S'
        DL: 0x41,    # 'A'
        DR: 0x44,    # 'D'
    },
    "lt": 0x5A,      # 'Z'
    "rt": 0x43,      # 'C'
    "lx+": 0x44, "lx-": 0x41, "ly+": 0x57, "ly-": 0x53,  # WASD via left stick
    "rx+": 0x27, "rx-": 0x25, "ry+": 0x26, "ry-": 0x28,  # arrows via right stick
}

TABLES = {"android": ANDROID_TABLE, "desktop": DESKTOP_TABLE,
          "wasd": DESKTOP_TABLE}


def state_from_browser(buttons, axes, device=0):
    """Convert a browser Gamepad API snapshot (buttons: list of 0..1 values,
    axes: list of -1..1, standard mapping order) into the wire dict the
    agent expects — the same conversion web/index.html does in JS.

    Y axis is NEGATED: the Gamepad API reports Y down-positive, XInput
    (and therefore our wire format) is Y up-positive.
    """
    bits = 0
    for i, val in enumerate(buttons):
        if i < len(STANDARD_BUTTON_BITS) and STANDARD_BUTTON_BITS[i] \
                and (val or 0) >= 0.5:
            bits |= STANDARD_BUTTON_BITS[i]
    ax = list(axes) + [0.0] * 4

    def btn(i):
        return (buttons[i] or 0) if i < len(buttons) else 0

    def axis(i):
        v = (ax[i] or 0) if i < len(ax) else 0.0
        return max(-1.0, min(1.0, v))

    # rounding matches the JS quantizer (Math.round: .5 toward +infinity)
    # so a stick held at exactly 0.5 scales to the same 16384 both sides
    def scale(v):
        return int(math.floor(v * 32767 + 0.5))

    return {
        "type": "pad",
        "buttons": bits,
        "lt": max(0, min(255, round(btn(6) * 255))),
        "rt": max(0, min(255, round(btn(7) * 255))),
        "lx": scale(axis(0)),
        "ly": scale(-axis(1)),    # Y: browser down-positive -> XInput up
        "rx": scale(axis(2)),
        "ry": scale(-axis(3)),
        "device": int(device),
    }


class GamepadMapper:
    """Turns consecutive pad snapshots into local key events.

    One instance handles every pad of one controller (keyed by `device`),
    with independent held-state per pad; feed it via InputHandler
    ("pad" messages) and call zero()/zero_all() when that controller's
    stream ends, so its held keys do not stay stuck.
    """

    def __init__(self, inj=None, touch=None, profile="auto"):
        self.inj = inj              # desktop injector (key(vk, down))
        self.touch = touch          # android injector (key(keycode, down))
        self.profile = self._pick(profile)
        # device -> {"bits": int, "analog": {src: bool}, "raw": {...}}
        self._state: dict = {}

    def _pick(self, profile: str) -> str:
        if profile in TABLES:
            return profile
        return "android" if self.touch is not None else "desktop"

    # ── event application ──────────────────────────────────────────

    def apply(self, m: dict):
        """One pad snapshot -> injected transitions. Never raises."""
        try:
            self._apply(m or {})
        except Exception as e:  # noqa: BLE001 — input must never kill the DC
            log.debug("pad apply failed: %s", e)

    def _apply(self, m: dict):
        dev = int(m.get("device", 0) or 0)
        bits = int(m.get("buttons", 0) or 0) & 0xFFFF
        raw = {
            "lt": max(0, min(255, int(m.get("lt", 0) or 0))),
            "rt": max(0, min(255, int(m.get("rt", 0) or 0))),
            "lx": max(-32768, min(32767, int(m.get("lx", 0) or 0))),
            "ly": max(-32768, min(32767, int(m.get("ly", 0) or 0))),
            "rx": max(-32768, min(32767, int(m.get("rx", 0) or 0))),
            "ry": max(-32768, min(32767, int(m.get("ry", 0) or 0))),
        }
        prev = self._state.setdefault(
            dev, {"bits": 0, "analog": {}, "raw": raw})

        # 1) digital buttons: diff the bitmap
        table = TABLES[self.profile]
        bits_map = table["bits"]
        changed = prev["bits"] ^ bits
        for name, bit in PAD_BUTTONS.items():
            if changed & bit:
                key = bits_map.get(bit)
                if key is not None:
                    self._emit(key, bool(bits & bit))
        prev["bits"] = bits

        # 2) analog: Schmitt triggers -> same key stream
        analog = prev["analog"]
        for src, key in table.items():
            if src == "bits":
                continue
            on = analog.get(src, False)
            v = raw[src[0:2]] if src[0:2] in raw else 0
            # sticks: "lx+"/"lx-" pairs; value normalized to 0..255 scale
            if len(src) == 3:  # e.g. "ly-"  (axis, sign)
                axis, sign = src[0:2], src[2]
                norm = v / 32767.0
                val = norm if sign == "+" else -norm
                if not on and val > STICK_ON:
                    on = True
                elif on and val < STICK_OFF:
                    on = False
            else:              # "lt"/"rt" triggers, 0..255 scale
                if not on and v > TRIGGER_ON:
                    on = True
                elif on and v < TRIGGER_OFF:
                    on = False
            if analog.get(src, False) != on:
                self._emit(key, on)
            analog[src] = on
        prev["raw"] = raw

    # ── release-all (viewer left / viewOnly / disconnect) ───────────

    def zero(self, device=0):
        """Release everything one pad holds (pad unplugged / input off)."""
        st = self._state.get(int(device))
        if not st:
            return
        self._apply({"type": "pad", "device": device, "buttons": 0,
                     "lt": 0, "rt": 0, "lx": 0, "ly": 0, "rx": 0, "ry": 0})

    def zero_all(self):
        for dev in list(self._state):
            self.zero(dev)

    # ── injection ───────────────────────────────────────────────────

    def _emit(self, code: int, down: bool):
        if self.touch is not None:
            # Android path: KEYCODE_BUTTON_* via input keyevent.
            # ldplayer.py's AdbInputTouch/AdbEvdevTouch key() only acts
            # on presses (Android has no key-up for input keyevent) —
            # exactly what a games guest needs per transition.
            self.touch.key(code, down)
        elif self.inj is not None:
            self.inj.key(code, down)
        else:
            log.debug("pad event dropped (no injector): %s %s",
                      code, "down" if down else "up")
