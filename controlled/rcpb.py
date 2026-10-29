#!/usr/bin/env python3
"""
rcpb.py — protocol v2: `rc.Msg` protobuf wire codec for the control channel.

Implements `proto/remotecontrol.proto` (the clean-room replica schema) with
zero third-party dependencies — stdlib `struct` only. The agent's control
plane therefore stays pip-free beyond aiortc itself, and the matching
hand-rolled JS codec in `web/index.html` is byte-for-byte compatible (proved
by tests/test_proto.py, which cross-checks Python <-> JS <-> hand-computed
golden vectors).

Wire format (protocol buffers, proto3 encoding rules):
    tag = (field_number << 3) | wire_type
    wire types: 0=varint  1=fixed64(double)  2=length-delimited  5=fixed32(float)
    proto3 omits fields at their default value (0, 0.0, "", false, empty list);
    the decoder fills defaults back in. Unknown fields are skipped, unknown
    message types decode to {"type": "unknown_<n>"} — forward compatible.
    ONE exception to default-omission: Key.down is ALWAYS written, because
    the JSON plane defaults it to true (InputHandler) — an omitted false
    would silently turn every key release into a press.

Session negotiation (see controlled/agent.py): both sides always accept
both formats per message (string = JSON v1, binary = rc.Msg). The JSON
`hello` may carry "pb": true to OFFER v2; the agent then answers in binary
and keeps binary for the rest of the session. Old controllers never set
the flag and stay on JSON; old agents ignore the unknown key. The JSON
`screen_meta` announce sent on channel open simply precedes the switch.

The dict shapes are deliberately identical to the JSON v1 messages
({"type": "touch", "seq": N, "pointers": [...]}) so InputHandler handles
both planes through one code path.
"""
from __future__ import annotations

import struct

__all__ = ["encode_msg", "decode_msg", "MsgTypes", "TYPES"]

# ───────────────────────── schema constants ───────────────────────────

# Msg.Type <-> JSON "type" tag (same names as the v1 plane, snake_case)
TYPES = {
    "hello": 0, "hello_ack": 1, "heartbeat": 2, "heartbeat_ack": 3, "bye": 4,
    "screen_meta": 10, "cursor": 11,
    "touch": 20, "wheel": 21, "key": 22, "text": 23,
    "clipboard_set": 24, "clipboard_req": 25, "clipboard": 26,
    "pad": 27, "roi_patch": 28,
    "input_ack": 30,
}
MsgTypes = {v: k for k, v in TYPES.items()}

PHASES = {"down": 0, "move": 1, "up": 2, "cancel": 3}
PhaseNames = {v: k for k, v in PHASES.items()}

BUTTONS = {"left": 0, "middle": 1, "right": 2, "none": 3}
ButtonNames = {v: k for k, v in BUTTONS.items()}

# envelope field numbers (proto.Msg)
F_TYPE, F_SEQ, F_TIMEUS = 1, 2, 3
F_HELLO, F_SMETA, F_CURSOR, F_TOUCH, F_WHEEL, F_KEY, F_TEXT, F_CLIP, \
    F_PAD, F_ROI, F_ACK = 10, 11, 12, 20, 21, 22, 23, 24, 25, 26, 30


# ───────────────────────── encode primitives ──────────────────────────

def _varint(n: int) -> bytes:
    if n < 0:
        raise ValueError("varint must be >= 0")
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _tag(field: int, wire: int) -> bytes:
    return _varint((field << 3) | wire)


def _w_vint(buf: bytearray, field: int, val: int):
    if val:                                   # proto3: skip default
        buf += _tag(field, 0) + _varint(val)


def _w_vint_always(buf: bytearray, field: int, val: int):
    """Write even when 0 — reserved for fields whose JSON consumer has a
    DIFFERENT default than proto3 (Key.down: JSON default true, proto3
    false). Without this, an omitted down=false would decode as 'missing'
    and InputHandler's m.get("down", True) would turn key releases into
    presses."""
    buf += _tag(field, 0) + _varint(val)


def _zigzag32(n: int) -> int:
    """sint32 wire encoding: 0->0, -1->1, 1->2, -32768->65535."""
    n = int(n)
    if not -0x80000000 <= n <= 0x7FFFFFFF:
        n = max(-0x80000000, min(0x7FFFFFFF, n))  # clamp like XInput SHORTs
    return ((n << 1) ^ (n >> 31)) & 0xFFFFFFFF


def _unzigzag32(v: int) -> int:
    return (int(v) >> 1) ^ -(int(v) & 1)


def _w_zint(buf: bytearray, field: int, val: int):
    """sint32 field (zigzag varint); proto3: skip 0 (neutral stick)."""
    z = _zigzag32(val)
    if z:
        buf += _tag(field, 0) + _varint(z)


def _w_f64(buf: bytearray, field: int, val: float):
    if val:                                   # proto3: skip 0.0
        buf += _tag(field, 1) + struct.pack("<d", val)


def _w_f32(buf: bytearray, field: int, val: float):
    if val:                                   # proto3: skip 0.0
        buf += _tag(field, 5) + struct.pack("<f", val)


def _w_ld(buf: bytearray, field: int, data: bytes):
    buf += _tag(field, 2) + _varint(len(data)) + data


def _w_str(buf: bytearray, field: int, val: str):
    if val:                                   # proto3: skip ""
        _w_ld(buf, field, val.encode("utf-8"))


# ───────────────────────── body encoders ─────────────────────────────

def _enc_hello(m: dict) -> bytes:
    b = bytearray()
    _w_str(b, 1, str(m.get("deviceId", "") or ""))
    _w_str(b, 2, str(m.get("deviceName", "") or ""))
    _w_vint(b, 3, int(m.get("protocol", 0) or 0))
    _w_vint(b, 4, int(m.get("screenW", m.get("w", 0)) or 0))
    _w_vint(b, 5, int(m.get("screenH", m.get("h", 0)) or 0))
    _w_vint(b, 6, int(m.get("mw", m.get("maxW", 0)) or 0))
    _w_vint(b, 7, int(m.get("fps", m.get("fpsHint", 0)) or 0))
    _w_vint(b, 8, int(m.get("bw", m.get("bwBps", 0)) or 0))
    return bytes(b)


def _enc_smeta(m: dict) -> bytes:
    b = bytearray()
    _w_vint(b, 1, int(m.get("w", m.get("widthPx", 0)) or 0))
    _w_vint(b, 2, int(m.get("h", m.get("heightPx", 0)) or 0))
    _w_vint(b, 3, int(m.get("fps", 0) or 0))
    _w_vint(b, 4, int(m.get("dpi", 0) or 0))
    _w_str(b, 5, str(m.get("rotation", "") or ""))
    return bytes(b)


def _enc_touch(m: dict) -> bytes:
    b = bytearray()
    for p in m.get("pointers", []):
        pb = bytearray()
        _w_vint(pb, 1, int(p.get("id", 0)))
        _w_f64(pb, 2, float(p.get("x", 0.0)))
        _w_f64(pb, 3, float(p.get("y", 0.0)))
        _w_vint(pb, 4, PHASES.get(str(p.get("phase", "move")), 1))
        _w_f32(pb, 5, float(p.get("pressure", 0.0)))
        btn = str(p.get("button", "left"))
        _w_vint(pb, 6, BUTTONS.get(btn, 0))
        _w_ld(b, 1, bytes(pb))
    return bytes(b)


def _enc_wheel(m: dict) -> bytes:
    b = bytearray()
    _w_f64(b, 1, float(m.get("x", 0.0)))
    _w_f64(b, 2, float(m.get("y", 0.0)))
    _w_f64(b, 3, float(m.get("dy", 0.0)))
    _w_f64(b, 4, float(m.get("dx", 0.0)))
    if m.get("inverted"):
        _w_vint(b, 5, 1)
    return bytes(b)


def _enc_key(m: dict) -> bytes:
    b = bytearray()
    _w_vint(b, 1, int(m.get("vk", 0)))
    # ALWAYS on the wire: see _w_vint_always (down=false must survive)
    _w_vint_always(b, 2, 1 if m.get("down") else 0)
    if m.get("unicode"):
        _w_vint(b, 3, 1)
    return bytes(b)


def _enc_cursor(m: dict) -> bytes:
    b = bytearray()
    _w_f64(b, 1, float(m.get("x", 0.0)))
    _w_f64(b, 2, float(m.get("y", 0.0)))
    if m.get("visible"):
        _w_vint(b, 3, 1)
    return bytes(b)


def _enc_text(m: dict) -> bytes:
    b = bytearray()
    _w_str(b, 1, str(m.get("text", "") or ""))
    return bytes(b)


def _enc_ack(m: dict) -> bytes:
    b = bytearray()
    _w_vint(b, 1, int(m.get("appliedSeq", 0)))
    missing = [int(x) for x in m.get("missing", [])]
    if missing:                               # packed repeated uint32
        _w_ld(b, 2, b"".join(_varint(x) for x in missing))
    lag = m.get("inputLagMs")
    if lag is not None:
        _w_f64(b, 3, float(lag))
    return bytes(b)


def _enc_pad(m: dict) -> bytes:
    # XINPUT_GAMEPAD snapshot (see Gamepad in remotecontrol.proto)
    b = bytearray()
    _w_vint(b, 1, int(m.get("buttons", 0) or 0) & 0xFFFF)
    _w_vint(b, 2, max(0, min(255, int(m.get("lt", 0) or 0))))
    _w_vint(b, 3, max(0, min(255, int(m.get("rt", 0) or 0))))
    _w_zint(b, 4, int(m.get("lx", 0) or 0))
    _w_zint(b, 5, int(m.get("ly", 0) or 0))
    _w_zint(b, 6, int(m.get("rx", 0) or 0))
    _w_zint(b, 7, int(m.get("ry", 0) or 0))
    _w_vint(b, 8, int(m.get("device", 0) or 0))
    return bytes(b)


def _roi_jpeg_bytes(m: dict) -> bytes:
    """RoiPatch accepts raw jpeg bytes or a base64 jpegB64 string (the JSON
    v1 plane carries base64 — datachannels are not binary-safe in old JSON
    controllers)."""
    j = m.get("jpeg")
    if isinstance(j, (bytes, bytearray, memoryview)):
        return bytes(j)
    b64 = m.get("jpegB64")
    if b64:
        import base64
        return base64.b64decode(b64)
    return b""


def _enc_roi(m: dict) -> bytes:
    # high-quality region patch (see RoiPatch in remotecontrol.proto)
    b = bytearray()
    _w_vint(b, 1, int(m.get("x", 0) or 0))
    _w_vint(b, 2, int(m.get("y", 0) or 0))
    _w_vint(b, 3, int(m.get("w", 0) or 0))
    _w_vint(b, 4, int(m.get("h", 0) or 0))
    jpeg = _roi_jpeg_bytes(m)
    if jpeg:                         # proto3: empty bytes are omitted (JS matches)
        _w_ld(b, 5, jpeg)
    return bytes(b)


_ENCODERS = {
    "hello": (F_HELLO, _enc_hello), "hello_ack": None, "heartbeat": None,
    "heartbeat_ack": None, "bye": None,
    "screen_meta": (F_SMETA, _enc_smeta), "cursor": (F_CURSOR, _enc_cursor),
    "touch": (F_TOUCH, _enc_touch), "wheel": (F_WHEEL, _enc_wheel),
    "key": (F_KEY, _enc_key), "text": (F_TEXT, _enc_text),
    "clipboard_set": (F_CLIP, _enc_text), "clipboard_req": None,
    "clipboard": (F_CLIP, _enc_text),
    "pad": (F_PAD, _enc_pad),
    "roi_patch": (F_ROI, _enc_roi),
    "input_ack": (F_ACK, _enc_ack),
}


def encode_msg(m: dict) -> bytes:
    """JSON-v1-shaped dict -> serialized rc.Msg bytes."""
    t = str(m.get("type", ""))
    entry = _ENCODERS.get(t)
    if entry is None and t not in TYPES:
        raise ValueError(f"unknown message type: {t!r}")
    out = bytearray()
    _w_vint(out, F_TYPE, TYPES.get(t, 0))     # 0 (HELLO) omitted per proto3
    _w_vint(out, F_SEQ, int(m.get("seq", 0) or 0))
    if m.get("timeUs"):
        _w_vint(out, F_TIMEUS, int(m["timeUs"]))
    if entry:                                 # None = no body on the wire
        field, enc = entry
        _w_ld(out, field, enc(m))
    return bytes(out)


# note: message dicts may carry a JSON-only "pb" flag (protobuf offer in the
# hello) and "protocol" metadata — unknown keys are simply not encoded.


# ───────────────────────── decode primitives ─────────────────────────

def _read_varint(buf: memoryview, i: int) -> tuple[int, int]:
    shift = val = 0
    while True:
        if i >= len(buf):
            raise ValueError("truncated varint")
        b = buf[i]
        i += 1
        val |= (b & 0x7F) << shift
        if not b & 0x80:
            return val, i
        shift += 7
        if shift > 63:
            raise ValueError("varint too long")


def _iter_fields(buf: memoryview):
    """Yields (field, wire, value): int for varint, bytes for the rest."""
    i = 0
    while i < len(buf):
        tag, i = _read_varint(buf, i)
        field, wire = tag >> 3, tag & 7
        if field == 0:
            raise ValueError("field number 0")
        if wire == 0:
            val, i = _read_varint(buf, i)
        elif wire == 1:
            if i + 8 > len(buf):
                raise ValueError("truncated fixed64")
            val, i = bytes(buf[i:i + 8]), i + 8
        elif wire == 2:
            ln, i = _read_varint(buf, i)
            if i + ln > len(buf):
                raise ValueError("truncated length-delimited")
            val, i = bytes(buf[i:i + ln]), i + ln
        elif wire == 5:
            if i + 4 > len(buf):
                raise ValueError("truncated fixed32")
            val, i = bytes(buf[i:i + 4]), i + 4
        else:
            raise ValueError(f"unsupported wire type {wire}")
        yield field, wire, val


# ───────────────────────── body decoders ─────────────────────────────

def _dec_hello(v: bytes) -> dict:
    m: dict = {}
    for f, w, val in _iter_fields(memoryview(v)):
        if f == 1 and w == 2:
            m["deviceId"] = val.decode("utf-8", "replace")
        elif f == 2 and w == 2:
            m["deviceName"] = val.decode("utf-8", "replace")
        elif f == 3 and w == 0:
            m["protocol"] = val
        elif f in (4, 5) and w == 0:
            m["screenW" if f == 4 else "screenH"] = val
        elif f == 6 and w == 0:
            m["mw"] = val
        elif f == 7 and w == 0:
            m["fps"] = val
        elif f == 8 and w == 0:
            m["bw"] = val
    return m


def _dec_smeta(v: bytes) -> dict:
    m: dict = {}
    for f, w, val in _iter_fields(memoryview(v)):
        if w == 0 and f == 1:
            m["w"] = val
        elif w == 0 and f == 2:
            m["h"] = val
        elif w == 0 and f == 3:
            m["fps"] = val
        elif w == 0 and f == 4:
            m["dpi"] = val
        elif w == 2 and f == 5:
            m["rotation"] = val.decode("utf-8", "replace")
    return m


def _dec_touch(v: bytes) -> dict:
    out = []
    for f, w, val in _iter_fields(memoryview(v)):
        if f != 1 or w != 2:
            continue
        p: dict = {"id": 0, "x": 0.0, "y": 0.0, "phase": "down",
                   "pressure": 0.0, "button": "left"}
        for pf, pw, pv in _iter_fields(memoryview(val)):
            if pf == 1 and pw == 0:
                p["id"] = pv
            elif pf == 2 and pw == 1:
                p["x"] = struct.unpack("<d", pv)[0]
            elif pf == 3 and pw == 1:
                p["y"] = struct.unpack("<d", pv)[0]
            elif pf == 4 and pw == 0:
                p["phase"] = PhaseNames.get(pv, "move")
            elif pf == 5 and pw == 5:
                p["pressure"] = round(struct.unpack("<f", pv)[0], 6)
            elif pf == 6 and pw == 0:
                p["button"] = ButtonNames.get(pv, "left")
        out.append(p)
    return {"pointers": out}


def _dec_wheel(v: bytes) -> dict:
    m: dict = {"x": 0.0, "y": 0.0, "dy": 0.0, "dx": 0.0, "inverted": False}
    for f, w, val in _iter_fields(memoryview(v)):
        if f == 1 and w == 1:
            m["x"] = struct.unpack("<d", val)[0]
        elif f == 2 and w == 1:
            m["y"] = struct.unpack("<d", val)[0]
        elif f == 3 and w == 1:
            m["dy"] = struct.unpack("<d", val)[0]
        elif f == 4 and w == 1:
            m["dx"] = struct.unpack("<d", val)[0]
        elif f == 5 and w == 0:
            m["inverted"] = bool(val)
    return m


def _dec_key(v: bytes) -> dict:
    # absent down = proto3 default FALSE = release (the JSON plane's
    # "absent = pressed" rule does NOT apply here; our encoder always
    # writes the field, so absence only happens with foreign senders)
    m: dict = {"vk": 0, "down": False, "unicode": False}
    for f, w, val in _iter_fields(memoryview(v)):
        if f == 1 and w == 0:
            m["vk"] = val
        elif f == 2 and w == 0:
            m["down"] = bool(val)
        elif f == 3 and w == 0:
            m["unicode"] = bool(val)
    return m


def _dec_cursor(v: bytes) -> dict:
    m: dict = {}
    for f, w, val in _iter_fields(memoryview(v)):
        if f == 1 and w == 1:
            m["x"] = struct.unpack("<d", val)[0]
        elif f == 2 and w == 1:
            m["y"] = struct.unpack("<d", val)[0]
        elif f == 3 and w == 0:
            m["visible"] = bool(val)
    return m


def _dec_text(v: bytes) -> dict:
    for f, w, val in _iter_fields(memoryview(v)):
        if f == 1 and w == 2:
            return {"text": val.decode("utf-8", "replace")}
    return {}


def _dec_ack(v: bytes) -> dict:
    m: dict = {}
    missing = []
    for f, w, val in _iter_fields(memoryview(v)):
        if f == 1 and w == 0:
            m["appliedSeq"] = val
        elif f == 2:
            if w == 2:                        # packed repeated uint32
                missing.extend(_unpack_packed(val))
            elif w == 0:                      # unpacked (tolerated)
                missing.append(val)
        elif f == 3 and w == 1:
            m["inputLagMs"] = struct.unpack("<d", val)[0]
    m["missing"] = missing
    return m


def _unpack_packed(v: bytes):
    i, n = 0, len(v)
    while i < n:
        val, i = _read_varint(memoryview(v), i)
        yield val


def _dec_pad(v: bytes) -> dict:
    # defaults = neutral pad (all buttons up, sticks centered)
    m: dict = {"buttons": 0, "lt": 0, "rt": 0,
               "lx": 0, "ly": 0, "rx": 0, "ry": 0, "device": 0}
    for f, w, val in _iter_fields(memoryview(v)):
        if w != 0:
            continue
        if f == 1:
            m["buttons"] = val & 0xFFFF
        elif f == 2:
            m["lt"] = val
        elif f == 3:
            m["rt"] = val
        elif f == 4:
            m["lx"] = _unzigzag32(val)
        elif f == 5:
            m["ly"] = _unzigzag32(val)
        elif f == 6:
            m["rx"] = _unzigzag32(val)
        elif f == 7:
            m["ry"] = _unzigzag32(val)
        elif f == 8:
            m["device"] = val
    return m


def _dec_roi(v: bytes) -> dict:
    # defaults = empty patch; jpeg comes back base64-encoded ("jpegB64") so
    # the decoded dict stays JSON-serializable — the same convention the JS
    # codec in web/index.html produces (proven byte-identical via node).
    import base64
    m: dict = {"x": 0, "y": 0, "w": 0, "h": 0, "jpegB64": ""}
    for f, w, val in _iter_fields(memoryview(v)):
        if f == 1 and w == 0:
            m["x"] = val
        elif f == 2 and w == 0:
            m["y"] = val
        elif f == 3 and w == 0:
            m["w"] = val
        elif f == 4 and w == 0:
            m["h"] = val
        elif f == 5 and w == 2:
            m["jpegB64"] = base64.b64encode(bytes(val)).decode("ascii")
    return m


_DECODERS = {
    F_HELLO: _dec_hello, F_SMETA: _dec_smeta, F_CURSOR: _dec_cursor,
    F_TOUCH: _dec_touch, F_WHEEL: _dec_wheel, F_KEY: _dec_key,
    F_TEXT: _dec_text, F_CLIP: _dec_text, F_PAD: _dec_pad, F_ROI: _dec_roi,
    F_ACK: _dec_ack,
}


def decode_msg(b) -> dict | None:
    """Serialized rc.Msg bytes -> JSON-v1-shaped dict (None if unusable)."""
    if not isinstance(b, (bytes, bytearray, memoryview)) or len(b) == 0:
        return None
    try:
        env = memoryview(bytes(b))
        out: dict = {"type": "hello"}          # Msg.Type default (HELLO=0)
        body = None
        for f, w, val in _iter_fields(env):
            if f == F_TYPE and w == 0:
                out["type"] = MsgTypes.get(val, f"unknown_{val}")
            elif f == F_SEQ and w == 0:
                out["seq"] = val
            elif f == F_TIMEUS and w == 0:
                out["timeUs"] = val
            elif f in _DECODERS and w == 2:
                body = _DECODERS[f](val)
        if str(out["type"]).startswith("unknown"):
            return {"type": out["type"]}
        if body:
            out.update(body)
        return out
    except (ValueError, struct.error):
        return None
