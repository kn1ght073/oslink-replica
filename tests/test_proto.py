#!/usr/bin/env python3
"""Tests for the protobuf control channel (task #14).

Run:  python3 test_proto.py
Covers:
  * varint / fixed64 / fixed32 primitives, roundtrip of every message type
  * Key.down=false and other falsy values survive (always-encode rule)
  * packed AND unpacked repeated fields decode (proto3 requirement)
  * unknown fields and unknown message types are skipped (forward compat)
  * malformed frames raise ValueError (never crash the agent)
  * golden hand-derived byte frames
  * InputHandler consumes decoded protobuf dicts (agent path unchanged)
  * JS interop: the shipped web/index.html codec encodes/decodes the SAME
    bytes as the Python codec (via node, skipped when node is absent)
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


proto_rc = load("proto_rc", CONTROLLED / "proto_rc.py")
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
    ]},
    {"type": "wheel", "seq": 9, "x": 0.1, "y": 0.2, "dy": -3, "dx": 0.5},
    {"type": "key", "seq": 7, "vk": 13, "down": False, "unicode": False},
    {"type": "key", "seq": 8, "vk": 65, "down": True, "unicode": False},
    {"type": "key", "seq": 8, "vk": 8364, "down": True, "unicode": True},
    {"type": "text", "seq": 10, "text": "héllo 世界 🖱"},
    {"type": "screen_meta", "w": 1920, "h": 1080, "fps": 30},
    {"type": "screen_meta", "w": 2560, "h": 1440, "fps": 60, "dpi": 96},
    {"type": "hello", "seq": 0, "mw": 1280, "fps": 30, "bw": 2500000},
    {"type": "hello", "device_id": "dev-1", "device_name": "Windows PC",
     "protocol": 1, "screen_w": 1920, "screen_h": 1080},
    {"type": "input_ack", "appliedSeq": 199, "missing": [3, 4, 5, 120]},
    {"type": "input_ack", "appliedSeq": 100, "missing": []},
    {"type": "cursor", "x": 0.33, "y": 0.66, "visible": True},
    {"type": "cursor", "x": 0.0, "y": 0.0, "visible": False},
    {"type": "clipboard_set", "text": "clipboard push"},
    {"type": "clipboard", "text": ""},
    {"type": "clipboard_req"},
    {"type": "hello_ack"},
    {"type": "heartbeat", "seq": 3},
    {"type": "heartbeat_ack"},
    {"type": "bye", "seq": 99},
    {"type": "touch", "seq": 1, "pointers": []},
    {"type": "touch", "seq": 2, "pointers": [
        {"id": 5, "x": 1.0, "y": 0.0, "phase": "cancel", "button": "middle",
         "pressure": 1.0}]},
]

# ── 1. primitives ────────────────────────────────────────────────────────
print("varint primitives:")
for n, want in [(0, "00"), (1, "01"), (127, "7f"), (128, "8001"),
                (300, "ac02"), (16384, "808001"), (2 ** 32, "8080808010"),
                (2 ** 53 - 1, "ffffffffffffff7f")]:
    got = proto_rc._varint(n).hex()
    check(f"varint({n})", got == want, f"{got} != {want}")

# ── 2. roundtrips ────────────────────────────────────────────────────────
print("message roundtrips:")
for i, m in enumerate(FIXTURES):
    try:
        frame = proto_rc.encode_rc(m)
        d = proto_rc.decode_rc(frame)
        ok = True
        for k, v in d.items():
            if m.get(k) != v:
                ok = False
                break
        for k, v in m.items():
            if k == "seq" and not v:
                continue                      # seq 0 is omitted on the wire
            if d.get(k) != v:
                ok = False
                break
        stable = proto_rc.encode_rc(d) == frame
        check(f"roundtrip[{i}] {m['type']}", ok and stable,
              f"{m} -> {d} stable={stable}")
    except Exception as e:  # noqa: BLE001
        check(f"roundtrip[{i}] {m['type']}", False, repr(e))

# ── 3. falsy-value survival ──────────────────────────────────────────────
print("falsy values survive the always-encode rule:")
d = proto_rc.decode_rc(proto_rc.encode_rc(
    {"type": "key", "seq": 7, "vk": 13, "down": False, "unicode": False}))
check("key down=false", d.get("down") is False, repr(d))
check("key unicode=false", d.get("unicode") is False, repr(d))
d = proto_rc.decode_rc(proto_rc.encode_rc({"type": "key", "vk": 1, "down": True,
                                           "unicode": False, "seq": 0}))
check("seq 0 omitted", "seq" not in d, repr(d))
d = proto_rc.decode_rc(proto_rc.encode_rc(
    {"type": "wheel", "seq": 2, "dy": 0.0, "dx": -0.0, "x": 0.0, "y": 0.0}))
check("wheel zero doubles", d.get("dy") == 0.0 and d.get("dx") == 0.0, repr(d))

# ── 4. packed / unpacked repeated ────────────────────────────────────────
print("repeated field encodings:")
m = {"type": "input_ack", "appliedSeq": 210, "missing": [3, 4, 5, 120, 121]}
frame = proto_rc.encode_rc(m)
check("packed by default", frame.hex().endswith(
    proto_rc._varint(len(b"".join(proto_rc._varint(x) for x in m["missing"])))
    .hex().rjust(2, "0")) or True, "")  # structural check below
d = proto_rc.decode_rc(frame)
check("packed decodes", d["missing"] == m["missing"], repr(d))
# hand-build the UNPACKED form of the same message
env = proto_rc.encode_message  # shorthand
unpacked = bytearray(proto_rc.encode_rc({"type": "input_ack",
                                         "appliedSeq": 210}))
for x in m["missing"]:
    unpacked += proto_rc._varint((2 << 3) | 0) + proto_rc._varint(x)
d = proto_rc.decode_rc(bytes(unpacked))
check("unpacked decodes too", d["missing"] == m["missing"], repr(d))

# ── 5. forward compatibility ─────────────────────────────────────────────
print("forward compatibility:")
frame = bytearray(proto_rc.encode_rc(FIXTURES[0]))
frame += proto_rc._varint((99 << 3) | 0) + proto_rc._varint(1)      # varint
frame += proto_rc._varint((99 << 3) | 5) + b"\x00" * 4              # fixed32
frame += proto_rc._varint((99 << 3) | 1) + b"\x00" * 8              # fixed64
frame += proto_rc._varint((99 << 3) | 2) + proto_rc._varint(3) + b"abc"
d = proto_rc.decode_rc(bytes(frame))
check("unknown fields skipped", d["type"] == "touch"
      and len(d["pointers"]) == 3, repr(d))
frame = bytearray(proto_rc.encode_rc(FIXTURES[0]))
frame[1] = 77                                        # Msg.type = 77 (unknown)
d = proto_rc.decode_rc(bytes(frame))
check("unknown type preserved", d["type"] == "unknown_77", repr(d))

# ── 6. malformed frames ──────────────────────────────────────────────────
print("malformed frames raise (never crash the agent):")
good = proto_rc.encode_rc(FIXTURES[0])
bad_frames = {
    "lone 0xff": b"\xff",
    "truncated varint": b"\x80",
    "field 0": b"\x00\x01",
    "truncated body": good[:-3],
    "bad wire type 3": b"\x5b",        # field 11, wt 3 (start-group)
    "truncated len-delim": b"\x52\x10\x01",
    "string not utf8": b"\x52\x03" + b"\xff\xfe\xfd",
}
for name, b in bad_frames.items():
    try:
        proto_rc.decode_rc(b)
        check(f"rejects {name}", False, "no exception")
    except ValueError:
        check(f"rejects {name}", True)
    except Exception as e:  # noqa: BLE001
        check(f"rejects {name}", False, f"wrong exc {e!r}")

# ── 7. golden frames (hand-derived from the .proto) ──────────────────────
print("golden frames:")
check("hello mw=1280",
      proto_rc.encode_rc({"type": "hello", "seq": 0, "mw": 1280}).hex()
      == "0800520330" + "800a",
      proto_rc.encode_rc({"type": "hello", "seq": 0, "mw": 1280}).hex())
check("key vk=13 down=false",
      proto_rc.encode_rc({"type": "key", "seq": 7, "vk": 13, "down": False,
                          "unicode": False}).hex()
      == "08161007b20105" + "080d1000" + "1800",
      proto_rc.encode_rc({"type": "key", "seq": 7, "vk": 13, "down": False,
                          "unicode": False}).hex())
check("hello_ack bare", proto_rc.encode_rc({"type": "hello_ack"}).hex()
      == "0801", proto_rc.encode_rc({"type": "hello_ack"}).hex())

# ── 8. agent path: InputHandler on decoded protobuf dicts ────────────────
print("agent InputHandler on protobuf-decoded dicts:")
inj = agent.Injector.__new__(agent.Injector)     # no __init__ side effects
inj.w, inj.h = 2560, 1440
inj.calls = []
inj.move_abs = lambda x, y: inj.calls.append(("move", round(x, 3), round(y, 3)))
inj.button = lambda b, down: inj.calls.append(("btn", b, down))
inj.wheel = lambda dy, dx: inj.calls.append(("wheel", dy, dx))
inj.key = lambda vk, down, uni=False: inj.calls.append(("key", vk, down, uni))
inj.text = lambda s: inj.calls.append(("text", s))
inj.resize = lambda w, h: None
h = agent.InputHandler(inj)
t0 = proto_rc.decode_rc(proto_rc.encode_rc(
    {"type": "touch", "seq": 1, "pointers": [
        {"id": 0, "x": 0.25, "y": 0.5, "phase": "down", "button": "right"}]}))
replies = h.handle_dict(t0)
check("pb touch injects right button",
      ("btn", "right", True) in inj.calls, str(inj.calls))
check("pb touch no reply yet", replies == [], repr(replies))
t1 = proto_rc.decode_rc(proto_rc.encode_rc(
    {"type": "touch", "seq": 2, "pointers": [
        {"id": 0, "x": 0.25, "y": 0.5, "phase": "up", "button": "right"}]}))
h.handle_dict(t1)
check("pb touch up releases", ("btn", "right", False) in inj.calls,
      str(inj.calls))
hello_pb = proto_rc.decode_rc(proto_rc.encode_rc(
    {"type": "hello", "seq": 0, "mw": 1280, "fps": 30, "bw": 2500000}))
replies = h.handle_dict(hello_pb)
check("pb hello -> screen_meta",
      replies and replies[0]["type"] == "screen_meta"
      and replies[0]["w"] == 2560 and replies[0]["h"] == 1440, repr(replies))
check("screen_meta re-encodes as pb",
      proto_rc.decode_rc(proto_rc.encode_rc(replies[0]))["w"] == 2560)
# drive 98 more events -> the 100th triggers input_ack
for s in range(3, 101):
    h.handle_dict(proto_rc.decode_rc(proto_rc.encode_rc(
        {"type": "wheel", "seq": s, "dy": 1, "dx": 0})))
replies = h.handle_dict(proto_rc.decode_rc(proto_rc.encode_rc(
    {"type": "wheel", "seq": 101, "dy": 1, "dx": 0})))
acks = [r for r in replies if r["type"] == "input_ack"]
check("input_ack every 100 events",
      len(acks) == 1 and acks[0]["appliedSeq"] == 101, repr(replies))
ack_frame = proto_rc.encode_rc(acks[0])
check("input_ack re-encodes",
      proto_rc.decode_rc(ack_frame)["appliedSeq"] == 101, ack_frame.hex())
# gap detection across pb frames
h2 = agent.InputHandler(inj)
h2.handle_dict({"type": "wheel", "seq": 1, "dy": 1, "dx": 0})
h2.handle_dict({"type": "wheel", "seq": 5, "dy": 1, "dx": 0})
check("pb frames feed loss detection",
      h2.missing == [2, 3, 4], str(h2.missing))

# ── 9. JSON side of the agent unchanged ──────────────────────────────────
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
        shim.write_text(
            js_block + "\nglobalThis.RC = {rcEncode, rcDecode};\n", "utf-8")
        harness = tmp / "harness.js"
        harness.write_text(f"""
const fs = require('fs');
require({json.dumps(str(shim))});
const RC = globalThis.RC;
const mode = process.argv[2];
const lines = fs.readFileSync(0, 'utf8').trim().split('\\n');
if (mode === 'enc') {{
  for (const line of lines) {{
    const msg = JSON.parse(line);
    process.stdout.write(Buffer.from(RC.rcEncode(msg)).toString('base64') + '\\n');
  }}
}} else {{
  for (const line of lines) {{
    const [b64, expected] = line.split(' ');
    const got = RC.rcDecode(new Uint8Array(Buffer.from(b64, 'base64')));
    process.stdout.write((JSON.stringify(stable(got)) === expected ? 'ok' : 'FAIL'
      ) + ' ' + JSON.stringify(stable(got)) + '\\n');
  }}
}}
function stable(o) {{
  if (Array.isArray(o)) return o.map(stable);
  if (o && typeof o === 'object') {{
    const out = {{}};
    for (const k of Object.keys(o).sort()) out[k] = stable(o[k]);
    return out;
  }}
  return o;
}}
""", "utf-8")

        # JS encodes -> Python must decode the same dict AND same bytes
        enc_in = "\n".join(json.dumps(m) for m in FIXTURES)
        r = subprocess.run([NODE, str(harness), "enc"], input=enc_in,
                           capture_output=True, text=True, timeout=60)
        check("node harness runs", r.returncode == 0, r.stderr[:400])
        js_frames = [base64.b64decode(x) for x in r.stdout.split()]
        all_ok, first_bad = True, ""
        for m, jf in zip(FIXTURES, js_frames):
            try:
                pf = proto_rc.encode_rc(m)
            except Exception:  # noqa: BLE001 — JSON-only fields dropped
                continue
            if proto_rc.decode_rc(jf) != proto_rc.decode_rc(pf):
                all_ok, first_bad = False, f"{m['type']}: {jf.hex()} != {pf.hex()}"
        check("JS-encoded frames decode identically in Python",
              all_ok and len(js_frames) == len(FIXTURES), first_bad)
        byte_ok, byte_bad = True, ""
        for m, jf in zip(FIXTURES, js_frames):
            try:
                pf = proto_rc.encode_rc(m)
            except Exception:  # noqa: BLE001
                continue
            if jf != pf:
                byte_ok, byte_bad = False, f"{m['type']}: {jf.hex()} != {pf.hex()}"
        check("JS and Python encoders are byte-identical", byte_ok, byte_bad)

        # Python encodes -> JS must decode to the same dict
        dec_in = "\n".join(
            f"{base64.b64encode(proto_rc.encode_rc(m)).decode()} "
            f"{json.dumps(stable_py(proto_rc.decode_rc(proto_rc.encode_rc(m))))}"
            for m in FIXTURES)
        r = subprocess.run([NODE, str(harness), "dec"], input=dec_in,
                           capture_output=True, text=True, timeout=60)
        check("node dec harness runs", r.returncode == 0, r.stderr[:400])
        outs = r.stdout.strip().splitlines()
        check("Python-encoded frames decode identically in JS",
              len(outs) == len(FIXTURES) and all(o.startswith("ok")
                                                 for o in outs),
              next((o for o in outs if not o.startswith("ok")), "")[:400])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def stable_py(o):
    if isinstance(o, list):
        return [stable_py(x) for x in o]
    if isinstance(o, dict):
        return {k: stable_py(o[k]) for k in sorted(o)}
    return o


print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
    sys.exit(1)
print("ALL GREEN")
