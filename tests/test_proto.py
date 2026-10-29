#!/usr/bin/env python3
"""Tests for the protobuf control channel (task #14).

Run:  python3 test_proto.py
Covers controlled/rcpb.py (rc.Msg wire codec) and its byte-for-byte JS
mirror in web/index.html:
  * varint primitives + golden hand-derived frames
  * roundtrip of every message type, proto3 default-omission canonicality
  * Key.down=false survives (always-written rule — releases must not
    become presses through InputHandler's JSON default of true)
  * packed AND unpacked repeated fields decode (proto3 requirement)
  * unknown fields / unknown types skipped (forward compatibility)
  * malformed frames -> decode_msg returns None (never crash the agent)
  * InputHandler consumes decoded protobuf dicts (agent path unchanged)
  * JS interop: the shipped web/index.html codec produces identical bytes
    and identical decode results (via node; skipped when node is absent)
"""
import base64
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONTROLLED = ROOT / "controlled"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


rcpb = load("rcpb", CONTROLLED / "rcpb.py")
agent = load("agent_mod", CONTROLLED / "agent.py")   # InputHandler lives there

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  [{extra}]"))


FIXTURES = [
    {"type": "touch", "seq": 42, "pointers": [
        {"id": 0, "x": 0.5, "y": 0.25, "phase": "down", "button": "left"},
        {"id": 1, "x": 0.75, "y": 0.9, "phase": "move", "button": "none",
         "pressure": 0.8},
        {"id": 2, "x": 0.1, "y": 0.2, "phase": "up", "button": "right"},
        {"id": 5, "x": 1.0, "y": 0.0, "phase": "cancel", "button": "middle",
         "pressure": 1.0},
    ]},
    {"type": "touch", "seq": 1, "pointers": []},
    {"type": "wheel", "seq": 9, "x": 0.1, "y": 0.2, "dy": -3, "dx": 0.5},
    {"type": "wheel", "seq": 2, "dy": 0.0, "dx": 0.0},
    {"type": "key", "seq": 7, "vk": 13, "down": False, "unicode": False},
    {"type": "key", "seq": 8, "vk": 65, "down": True, "unicode": False},
    {"type": "key", "vk": 8364, "down": True, "unicode": True},
    {"type": "key", "vk": 0, "down": False},
    {"type": "text", "seq": 10, "text": "héllo 世界 🖱"},
    {"type": "screen_meta", "w": 1920, "h": 1080, "fps": 30},
    {"type": "screen_meta", "w": 2560, "h": 1440, "fps": 60, "dpi": 96},
    {"type": "hello", "seq": 0, "mw": 1280, "fps": 30, "bw": 2500000},
    {"type": "hello", "deviceId": "dev-1", "deviceName": "Windows PC",
     "screenW": 1920, "screenH": 1080},
    {"type": "hello"},
    {"type": "input_ack", "appliedSeq": 199, "missing": [3, 4, 5, 120]},
    {"type": "input_ack", "appliedSeq": 100},
    {"type": "input_ack", "appliedSeq": 5, "missing": [1, 2],
     "inputLagMs": 1.5},
    {"type": "cursor", "x": 0.33, "y": 0.66, "visible": True},
    {"type": "cursor"},
    {"type": "clipboard_set", "text": "clipboard push"},
    {"type": "clipboard", "text": "copied"},
    {"type": "clipboard_req"},
    {"type": "hello_ack"},
    {"type": "heartbeat", "seq": 3},
    {"type": "heartbeat_ack"},
    {"type": "bye", "seq": 99},
    {"type": "touch", "seq": 2, "timeUs": 1730000000000000, "pointers": [
        {"id": 3, "x": 0.5, "y": 0.5, "phase": "move", "button": "left"}]},
    {"type": "pad", "seq": 11, "buttons": 36864, "lt": 10, "rt": 255,
     "lx": -32768, "ly": 16384, "rx": 0, "ry": -1, "device": 2},
    {"type": "pad", "seq": 12, "buttons": 0},
]


def norm(d):
    """Normalize a decoded dict for comparison (fill wire defaults)."""
    d = dict(d)
    if d["type"] == "touch":
        out = []
        for p in d.get("pointers", []):
            q = {"id": 0, "x": 0.0, "y": 0.0, "phase": "down",
                 "pressure": 0.0, "button": "left"}
            q.update(p)
            out.append(q)
        d["pointers"] = out
    elif d["type"] == "input_ack":          # _dec_ack always fills missing
        d["missing"] = d.get("missing", [])
    elif d["type"] == "wheel":              # proto3 scalar defaults
        for k, v in (("x", 0.0), ("y", 0.0), ("dy", 0.0), ("dx", 0.0)):
            d.setdefault(k, v)
        d.setdefault("inverted", False)
    elif d["type"] == "key":
        d.setdefault("vk", 0)
        d.setdefault("unicode", False)      # down is always on the wire
    elif d["type"] == "cursor":
        d.setdefault("x", 0.0)
        d.setdefault("y", 0.0)
        d.setdefault("visible", False)
    elif d["type"] == "pad":               # _dec_pad fills neutral defaults
        for k, v in (("buttons", 0), ("lt", 0), ("rt", 0), ("lx", 0),
                     ("ly", 0), ("rx", 0), ("ry", 0), ("device", 0)):
            d.setdefault(k, v)
    if d.get("seq") == 0:                   # proto3 omits seq 0
        d.pop("seq", None)
    return d


# ── 1. primitives ────────────────────────────────────────────────────────
print("varint primitives:")
for n, want in [(0, "00"), (1, "01"), (127, "7f"), (128, "8001"),
                (300, "ac02"), (16384, "808001"), (2 ** 32, "8080808010"),
                (2 ** 53 - 1, "ffffffffffffff0f")]:
    got = rcpb._varint(n).hex()
    check(f"varint({n})", got == want, f"{got} != {want}")

# ── 2. roundtrips (proto3 defaults filled back in) ───────────────────────
print("message roundtrips:")
for i, m in enumerate(FIXTURES):
    try:
        frame = rcpb.encode_msg(m)
        d = rcpb.decode_msg(frame)
        ok = d is not None and norm(d) == norm(dict(m, type=m["type"]))
        # expected: the fixture minus keys rcpb does not wire ("pb", etc.)
        expect = {k: v for k, v in m.items()
                  if k in ("type", "seq", "timeUs", "pointers", "x", "y",
                           "dy", "dx", "inverted", "vk", "down", "unicode",
                           "text", "w", "h", "fps", "dpi", "rotation",
                           "deviceId", "deviceName", "screenW", "screenH",
                           "mw", "bw", "appliedSeq", "missing",
                           "inputLagMs", "visible",
                           "buttons", "lt", "rt", "lx", "ly", "rx", "ry",
                           "device")}
        ok = d is not None and norm(d) == norm(expect)
        stable = rcpb.decode_msg(rcpb.encode_msg(d)) == d
        check(f"roundtrip[{i}] {m['type']}", ok and stable,
              f"{m} -> {d} stable={stable}")
    except Exception as e:  # noqa: BLE001
        check(f"roundtrip[{i}] {m['type']}", False, repr(e))

# ── 3. the Key.down release trap ─────────────────────────────────────────
print("Key.down always on the wire (release must not become press):")
frame = rcpb.encode_msg({"type": "key", "seq": 7, "vk": 13, "down": False})
d = rcpb.decode_msg(frame)
check("down=false survives decode", d is not None and d.get("down") is False,
      repr(d))
inj = agent.Injector.__new__(agent.Injector)
inj.w, inj.h = 2560, 1440
inj.calls = []
inj.key = lambda vk, down, uni=False: inj.calls.append(("key", vk, down, uni))
inj.move_abs = lambda x, y: inj.calls.append(("move", x, y))
inj.button = lambda b, dn: None
inj.wheel = lambda dy, dx: None
inj.text = lambda s: None
inj.resize = lambda w, h: None
h = agent.InputHandler(inj)
h.handle_dict(d)
check("key-up injected as release", ("key", 13, False, False) in inj.calls,
      str(inj.calls))
check("down tag present in frame bytes",
      frame.hex().endswith("1000"), frame.hex())
d2 = rcpb.decode_msg(rcpb.encode_msg({"type": "key", "vk": 65, "down": True}))
check("down=true still fine", d2.get("down") is True, repr(d2))

# ── 4. packed / unpacked repeated ────────────────────────────────────────
print("repeated field encodings:")
m = {"type": "input_ack", "appliedSeq": 210, "missing": [3, 4, 5, 120, 121]}
d = rcpb.decode_msg(rcpb.encode_msg(m))
check("packed decodes", d["missing"] == m["missing"], repr(d))
unpacked_body = bytearray(rcpb._tag(1, 0) + rcpb._varint(210))
for x in m["missing"]:
    unpacked_body += rcpb._tag(2, 0) + rcpb._varint(x)   # inside InputAck
unpacked = (rcpb._tag(1, 0) + rcpb._varint(30)            # Msg.type=INPUT_ACK
            + rcpb._tag(30, 2) + rcpb._varint(len(unpacked_body))
            + bytes(unpacked_body))
d = rcpb.decode_msg(bytes(unpacked))
check("unpacked decodes too", d is not None and d["missing"] == m["missing"],
      repr(d))

# ── 5. forward compatibility ─────────────────────────────────────────────
print("forward compatibility:")
frame = bytearray(rcpb.encode_msg(FIXTURES[0]))
frame += rcpb._tag(99, 0) + rcpb._varint(1)                    # varint
frame += rcpb._tag(99, 5) + b"\x00" * 4                        # fixed32
frame += rcpb._tag(99, 1) + b"\x00" * 8                        # fixed64
frame += rcpb._tag(99, 2) + rcpb._varint(3) + b"abc"           # bytes
d = rcpb.decode_msg(bytes(frame))
check("unknown fields skipped", d is not None and d["type"] == "touch"
      and len(d["pointers"]) == 4, repr(d))
frame = bytearray(rcpb.encode_msg(FIXTURES[0]))
frame[0] = rcpb._tag(1, 0)[0]                                   # keep tag
frame[1] = 77                                                   # type = 77
d = rcpb.decode_msg(bytes(frame))
check("unknown type preserved with number",
      d is not None and d["type"] == "unknown_77", repr(d))

# ── 6. malformed frames -> None ──────────────────────────────────────────
print("malformed frames return None (never crash the agent):")
good = rcpb.encode_msg(FIXTURES[0])
bad_frames = {
    "empty": b"",
    "lone 0xff": b"\xff",
    "truncated varint": b"\x80",
    "field 0": b"\x00\x01",
    "truncated body": good[:-3],
    "bad wire type 3": b"\x5b",
    "truncated len-delim": b"\x52\x10\x01",
    "not bytes": "hello",
}
for name, b in bad_frames.items():
    check(f"rejects {name}", rcpb.decode_msg(b) is None, repr(rcpb.decode_msg(b)))

# ── 7. golden frames (hand-derived from the .proto) ──────────────────────
print("golden frames:")
got = rcpb.encode_msg({"type": "hello_ack"}).hex()
check("hello_ack = 0801 (type 1)", got == "0801", got)
got = rcpb.encode_msg({"type": "hello", "seq": 0, "mw": 1280}).hex()
# hello body: field 6 varint 1280 -> 30 80 0a; envelope: field 10 -> 52 03
check("hello mw=1280", got == "520330" + "800a", got)
got = rcpb.encode_msg({"type": "key", "seq": 7, "vk": 13,
                       "down": False}).hex()
# type=22 (08 16) seq=7 (10 07) body@22 (b2 01 04): vk13 (08 0d) down=0 (10 00)
check("key vk=13 down=false", got == "08161007" + "b20104" + "080d1000", got)
got = rcpb.encode_msg({"type": "touch", "seq": 1, "pointers": [
    {"id": 0, "x": 0.5, "y": 0.0, "phase": "down", "button": "left"}]}).hex()
# type=20 (08 14) seq=1 (10 01) body@20 len 11 (a2 01 0b):
#   pointer field (0a 09): id/button/phase omitted (defaults), x=0.5 (11+f64)
check("touch minimal pointer",
      got == "0814" + "1001" + "a2010b" + "0a09" + "11" + "000000000000e03f",
      got)

# ── 8. agent path: InputHandler on decoded protobuf dicts ────────────────
print("agent InputHandler on protobuf-decoded dicts:")
inj2 = agent.Injector.__new__(agent.Injector)
inj2.w, inj2.h = 2560, 1440
inj2.calls = []
inj2.move_abs = lambda x, y: inj2.calls.append(("move", round(x, 3), round(y, 3)))
inj2.button = lambda b, down: inj2.calls.append(("btn", b, down))
inj2.wheel = lambda dy, dx: inj2.calls.append(("wheel", dy, dx))
inj2.key = lambda vk, down, uni=False: inj2.calls.append(("key", vk, down, uni))
inj2.text = lambda s: inj2.calls.append(("text", s))
inj2.resize = lambda w, h: None
h = agent.InputHandler(inj2)
t0 = rcpb.decode_msg(rcpb.encode_msg(
    {"type": "touch", "seq": 1, "pointers": [
        {"id": 0, "x": 0.25, "y": 0.5, "phase": "down", "button": "right"}]}))
replies = h.handle_dict(t0)
check("pb touch injects right button",
      ("btn", "right", True) in inj2.calls, str(inj2.calls))
check("pb touch no reply yet", replies == [], repr(replies))
t1 = rcpb.decode_msg(rcpb.encode_msg(
    {"type": "touch", "seq": 2, "pointers": [
        {"id": 0, "x": 0.25, "y": 0.5, "phase": "up", "button": "right"}]}))
h.handle_dict(t1)
check("pb touch up releases", ("btn", "right", False) in inj2.calls,
      str(inj2.calls))
hello_pb = rcpb.decode_msg(rcpb.encode_msg(
    {"type": "hello", "seq": 0, "mw": 1280, "fps": 30, "bw": 2500000}))
replies = h.handle_dict(hello_pb)
check("pb hello -> screen_meta",
      replies and replies[0]["type"] == "screen_meta"
      and replies[0]["w"] == 2560 and replies[0]["h"] == 1440, repr(replies))
check("screen_meta re-encodes as pb",
      rcpb.decode_msg(rcpb.encode_msg(replies[0]))["w"] == 2560)
h3 = agent.InputHandler(inj2)
for s in range(1, 100):
    h3.handle_dict(rcpb.decode_msg(rcpb.encode_msg(
        {"type": "wheel", "seq": s, "dy": 1, "dx": 0})))
replies = h3.handle_dict(rcpb.decode_msg(rcpb.encode_msg(
    {"type": "wheel", "seq": 100, "dy": 1, "dx": 0})))
acks = [r for r in replies if r["type"] == "input_ack"]
check("input_ack every 100 events",
      len(acks) == 1 and acks[0]["appliedSeq"] == 100, repr(replies))
check("input_ack re-encodes",
      rcpb.decode_msg(rcpb.encode_msg(acks[0]))["appliedSeq"] == 100)
h2 = agent.InputHandler(inj2)
h2.handle_dict({"type": "wheel", "seq": 1, "dy": 1, "dx": 0})
h2.handle_dict({"type": "wheel", "seq": 5, "dy": 1, "dx": 0})
check("pb frames feed loss detection",
      h2.missing == [2, 3, 4], str(h2.missing))

# ── 9. JSON v1 still works side by side ──────────────────────────────────
print("JSON v1 still works side by side:")
replies = h.handle('{"type":"hello","seq":0}')
check("json hello -> json screen_meta",
      replies and replies[0]["type"] == "screen_meta", repr(replies))
check("json hello parse error tolerated", h.handle("{oops") == [])

# ── 10. JS interop (node) ────────────────────────────────────────────────
NODE = shutil.which("node")
if not NODE:
    print("node not found — skipping the web codec interop checks")
else:
    print("web codec interop (node):")
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    a, b = html.find("/*RC-PROTO-BEGIN*/"), html.find("/*RC-PROTO-END*/")
    check("codec block present in index.html", 0 <= a < b)
    js_block = html[a + len("/*RC-PROTO-BEGIN*/"):b]
    tmp = Path(tempfile.mkdtemp(prefix="rcproto_"))
    try:
        shim = tmp / "rc_shim.js"
        shim.write_text(js_block + "\nglobalThis.RC = {rcEncode, rcDecode};\n",
                        "utf-8")
        harness = tmp / "harness.js"
        harness.write_text(f"""
const fs = require('fs');
require({json.dumps(str(shim))});
const RC = globalThis.RC;
const mode = process.argv[2];
const lines = fs.readFileSync(0, 'utf8').trim().split('\\n');
function stable(o) {{
  if (Array.isArray(o)) return o.map(stable);
  if (o && typeof o === 'object') {{
    const out = {{}};
    for (const k of Object.keys(o).sort()) out[k] = stable(o[k]);
    return out;
  }}
  return o;
}}
function deepEq(a, b) {{
  if (Array.isArray(a) && Array.isArray(b))
    return a.length === b.length && a.every((x, i) => deepEq(x, b[i]));
  if (a && b && typeof a === 'object' && typeof b === 'object') {{
    const ka = Object.keys(a), kb = Object.keys(b);
    return ka.length === kb.length && ka.every(k => deepEq(a[k], b[k]));
  }}
  if (typeof a === 'number' && typeof b === 'number') return a === b;
  return a === b;
}}
if (mode === 'enc') {{
  for (const line of lines) {{
    const msg = JSON.parse(line);
    process.stdout.write(Buffer.from(RC.rcEncode(msg)).toString('base64') + '\\n');
  }}
}} else {{
  for (const line of lines) {{
    const [b64, ...rest] = line.split(' ');
    const expected = JSON.parse(rest.join(' '));
    const got = RC.rcDecode(new Uint8Array(Buffer.from(b64, 'base64')));
    process.stdout.write((deepEq(stable(got), expected) ? 'ok'
      : JSON.stringify(stable(got))) + '\\n');
  }}
}}
""", "utf-8")

        # JS encodes -> Python must decode the same dict AND same bytes
        enc_in = "\n".join(json.dumps(m) for m in FIXTURES)
        r = subprocess.run([NODE, str(harness), "enc"], input=enc_in,
                           capture_output=True, text=True, timeout=60)
        check("node enc harness runs", r.returncode == 0, r.stderr[:400])
        js_frames = [base64.b64decode(x) for x in r.stdout.split()]
        byte_ok, byte_bad, dec_ok, dec_bad = True, "", True, ""
        for m, jf in zip(FIXTURES, js_frames):
            try:
                pf = rcpb.encode_msg(m)
            except Exception:  # noqa: BLE001
                continue
            if jf != pf:
                byte_ok, byte_bad = False, f"{m['type']}: {jf.hex()} != {pf.hex()}"
            if rcpb.decode_msg(jf) != rcpb.decode_msg(pf):
                dec_ok, dec_bad = False, f"{m['type']}: decode differs"
        check("JS-encoded frames decode identically in Python",
              dec_ok and len(js_frames) == len(FIXTURES), dec_bad)
        check("JS and Python encoders are byte-identical", byte_ok, byte_bad)

        # Python encodes -> JS must decode to the same dict
        def stable_py(o):
            if isinstance(o, list):
                return [stable_py(x) for x in o]
            if isinstance(o, dict):
                return {k: stable_py(o[k]) for k in sorted(o)}
            return o

        dec_in = "\n".join(
            f"{base64.b64encode(rcpb.encode_msg(m)).decode()} "
            f"{json.dumps(stable_py(rcpb.decode_msg(rcpb.encode_msg(m))))}"
            for m in FIXTURES)
        r = subprocess.run([NODE, str(harness), "dec"], input=dec_in,
                           capture_output=True, text=True, timeout=60)
        check("node dec harness runs", r.returncode == 0, r.stderr[:400])
        outs = r.stdout.strip().splitlines()
        dec_ok, dec_bad = len(outs) == len(FIXTURES), "count mismatch"
        for m, line in zip(FIXTURES, outs):
            # The harness prints "ok" on a deep-equal match (number-tolerant,
            # e.g. 0 vs 0.0) and the decoded JSON otherwise.
            if line == "ok":
                continue
            try:
                json.loads(line)           # mismatch diagnostic path —
                dec_ok = False             # the harness already said differs
                dec_bad = f"{m['type']}: JS decode differs: {line[:160]}"
            except Exception as e:  # noqa: BLE001
                dec_ok, dec_bad = False, f"{m['type']}: {e!r} {line[:120]}"
        check("Python-encoded frames decode identically in JS", dec_ok, dec_bad)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
    sys.exit(1)
print("ALL GREEN")
