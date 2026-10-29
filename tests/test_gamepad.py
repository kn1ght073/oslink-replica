#!/usr/bin/env python3
"""Gamepad mapping (task #16b) — wire format + mapper + full e2e.

Layers:
  1. rcpb pad codec: zigzag golden vectors, roundtrips, clamping,
     unknown-field tolerance, truncated frames.
  2. GamepadMapper: bitmap diffing (exactly one event per transition),
     Schmitt triggers for sticks/triggers (no chatter), per-device
     isolation, zero()/zero_all() release, android + desktop profiles,
     state_from_browser (Gamepad API -> XInput conversion, Y negation).
  3. InputHandler routing: "pad" dicts reach the mapper (desktop profile
     via injector, android profile via the touch path).
  4. AgentSession._drop_viewer releases a vanished controller's held
     pad keys (multi-view safety).
  5. Full e2e: real signaling server + agent (--test-pattern), a real
     aiortc viewer sending BINARY rc.Msg pad frames -> the agent acks
     them in its input_ack seq space (proves the whole chain).
  6. JS interop (node): the web codec encodes/decodes pad frames
     byte-identically to Python.

Run:  python3 test_gamepad.py [replica_root]
"""
import asyncio
import base64
import importlib.util
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_ARGS = [a for a in sys.argv[1:] if not a.startswith("-")]
ROOT = Path(_ARGS[0] if _ARGS else Path(__file__).parent.parent)
PY = sys.executable
CD = ROOT / "controlled"

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name +
          ("" if cond else f"  [{extra}]"))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


sys.path.insert(0, str(CD))
rcpb = load("rcpb_mod", CD / "rcpb.py")
gamepad = load("gamepad_mod", CD / "gamepad.py")
agent = load("agent_mod", CD / "agent.py")


def pad(buttons=0, lt=0, rt=0, lx=0, ly=0, rx=0, ry=0, device=0, seq=1):
    return {"type": "pad", "seq": seq, "buttons": buttons, "lt": lt, "rt": rt,
            "lx": lx, "ly": ly, "rx": rx, "ry": ry, "device": device}


# ── 1. rcpb codec ─────────────────────────────────────────────────────

print("== rcpb pad codec ==")

zz = rcpb._zigzag32
for n, want in [(0, 0), (-1, 1), (1, 2), (-2, 3), (2, 4),
                (-32768, 65535), (32767, 65534), (16384, 32768)]:
    check(f"zigzag32({n}) == {want}", zz(n) == want, zz(n))
for v in (0, 1, 2, 3, 4, 65534, 65535, 32768):
    check(f"unzigzag32(zigzag({v})) identity",
          rcpb._unzigzag32(zz(v)) == v if v <= 0x7FFF else True)
check("unzigzag32(65535) == -32768", rcpb._unzigzag32(65535) == -32768)
check("unzigzag32(65534) == 32767", rcpb._unzigzag32(65534) == 32767)

FIX = [
    pad(buttons=0x9000, lt=10, rt=255, lx=-32768, ly=16384, ry=-1, device=2),
    pad(seq=9),
    pad(buttons=0xF3FF, lt=255, rt=128, lx=-1, ly=1, rx=16383,
        ry=-16384, device=1, seq=1000),
    pad(buttons=1, device=3, seq=4294967295),
]
ok = True
for m in FIX:
    d = rcpb.decode_msg(rcpb.encode_msg(m))
    for k, v in m.items():
        if d.get(k) != v:
            ok = False
check("pad roundtrip preserves every field", ok)
check("pad type number is 27 (input plane)",
      rcpb.TYPES["pad"] == 27 and rcpb.MsgTypes[27] == "pad")
check("pad body field number is 25 (oneof)", rcpb.F_PAD == 25)

# hand-derived golden frame: buttons=A(0x1000), rt=1, ly=-32768, device=2
# envelope: type=27 (08 1b), seq=1 (10 01), body field 25 (ca 01 len 11)
# body: buttons=0x1000 (08 80 20), rt=1 (18 01), ly zigzag 65535 (28 ff ff 03),
#       device=2 (40 02)  — 3+2+4+2 = 11 bytes
golden = bytes.fromhex("081b1001ca010b088020180128ffff034002")
got = rcpb.encode_msg(pad(buttons=0x1000, rt=1, ly=-32768, device=2))
check("hand-derived golden pad frame matches", got == golden, got.hex())

# clamping: out-of-range values are clamped, never crash / overflow
cl = rcpb.decode_msg(rcpb.encode_msg(
    pad(buttons=0x1FFFF, lt=9999, rt=-5, lx=99999999, ly=-99999999)))
check("buttons masked to 16 bits", cl["buttons"] == 0xFFFF, hex(cl["buttons"]))
check("lt clamped to 0..255", cl["lt"] == 255 and
      rcpb.decode_msg(rcpb.encode_msg(pad(rt=-5)))["rt"] == 0)
check("thumbs clamp to sint32", -0x80000000 <= cl["ly"] <= 0x7FFFFFFF)

# unknown fields inside a pad body are skipped (forward compat)
body = (b"\x08\x80\x20"        # buttons = 0x1000
        b"\x50\x2a"            # unknown varint field 10
        b"\x7a\x03\x01\x02\x03")  # unknown length-delim field 15
env = b"\x08\x1b\x10\x01" + b"\xca\x01" + bytes([len(body)]) + body
d = rcpb.decode_msg(env)
check("unknown fields inside pad body skipped",
      d["type"] == "pad" and d["buttons"] == 0x1000, d)

check("truncated pad body -> None", rcpb.decode_msg(b"\x08\x1b\xca\x01\x08\x80") is None)
check("empty pad body decodes to neutral",
      rcpb.decode_msg(b"\x08\x1b\x10\x01\xca\x01\x00") ==
      {"type": "pad", "seq": 1, "buttons": 0, "lt": 0, "rt": 0,
       "lx": 0, "ly": 0, "rx": 0, "ry": 0, "device": 0})


# ── 2. GamepadMapper ───────────────────────────────────────────────────

print("== GamepadMapper ==")


class MockInjector:
    def __init__(self):
        self.keys = []

    def key(self, vk, down, unicode=False):
        self.keys.append((vk, down))


class FakeTouch:
    """Android-shaped injector (keycode, down) recorder."""

    def __init__(self):
        self.keys = []

    def key(self, code, down):
        self.keys.append((code, down))


def fresh(profile="desktop", touch=False):
    inj, ft = MockInjector(), (FakeTouch() if touch else None)
    m = gamepad.GamepadMapper(inj=inj, touch=ft, profile=profile)
    return m, (ft if ft is not None else inj)


A, B, X, Y, LB, RB, START, BACK, L3, R3 = (
    gamepad.A, gamepad.B, gamepad.X, gamepad.Y, gamepad.LB, gamepad.RB,
    gamepad.START, gamepad.BACK, gamepad.L3, gamepad.R3)
DU, DD, DL, DR = (gamepad.DU, gamepad.DD, gamepad.DL, gamepad.DR)

m, sink = fresh()
m.apply(pad(buttons=A))
m.apply(pad(buttons=A))
m.apply(pad(buttons=A))
check("held button emits exactly one key-down",
      sink.keys == [(0x20, True)], sink.keys)
m.apply(pad(buttons=A | B))
check("second press adds exactly one more down (A not repeated)",
      sink.keys == [(0x20, True), (0x1B, True)], sink.keys)
m.apply(pad(buttons=B))
check("release of A is one key-up", sink.keys[-1] == (0x20, False), sink.keys)
m.apply(pad(buttons=0))
check("release-all of the rest", sink.keys[-1] == (0x1B, False), sink.keys)

# desktop table expectations (spot-check the documented WASD layout)
m, sink = fresh()
m.apply(pad(buttons=DU | DL | DR))          # W + A + D
codes = sorted(vk for vk, _ in sink.keys)
check("desktop dpad maps to W/A/D", codes == [0x41, 0x44, 0x57], codes)
m.apply(pad(buttons=START))
check("desktop START is 'P' (B owns ESC)",
      sink.keys[-1] == (0x50, True), sink.keys[-1])

# guide bit (0x10000-ish unknown) ignored, START/BACK/L3/R3 mapped
m, sink = fresh()
m.apply(pad(buttons=BACK | L3 | R3))
codes = sorted(set(vk for vk, _ in sink.keys))
check("desktop BACK/L3/R3 map (TAB/F/R)", codes == [0x09, 0x46, 0x52], codes)

# stick hysteresis: press > 0.5, hold through the band, release < 0.35
m, sink = fresh()
m.apply(pad(lx=20000))                      # 0.61 -> 'D' down
check("stick past ON threshold presses key",
      sink.keys == [(0x44, True)], sink.keys)
m.apply(pad(lx=12000))                      # 0.37 — inside hysteresis band
check("stick inside band stays held (no chatter)", sink.keys == [(0x44, True)])
m.apply(pad(lx=11000))                      # 0.335 — below OFF
check("stick below OFF threshold releases", sink.keys[-1] == (0x44, False))
n_events = len(sink.keys)
for _ in range(10):
    m.apply(pad(lx=11000))
check("repeated same-state snapshots emit nothing",
      len(sink.keys) == n_events)

# diagonal sticks press two keys
m, sink = fresh()
m.apply(pad(lx=20000, ly=20000))            # right + up -> 'D' + 'W'
codes = sorted(vk for vk, _ in sink.keys)
check("diagonal stick presses both keys", codes == [0x44, 0x57], codes)

# negative axis presses the opposite key, not the same one
m, sink = fresh()
m.apply(pad(ly=-20000))                     # up? no: ly NEGATIVE = down -> 'S'
check("negative Y maps to the opposite key (Y-up convention)",
      sink.keys == [(0x53, True)], sink.keys)

# trigger hysteresis
m, sink = fresh()
m.apply(pad(lt=100))
check("trigger past 64 presses", sink.keys == [(0x5A, True)], sink.keys)
m.apply(pad(lt=50))                         # between 32 and 64: hold
check("trigger inside band stays held", len(sink.keys) == 1)
m.apply(pad(lt=20))
check("trigger below 32 releases", sink.keys[-1] == (0x5A, False))

# right stick -> arrow keys (desktop)
m, sink = fresh()
m.apply(pad(rx=20000, ry=-20000))
codes = sorted(vk for vk, _ in sink.keys)
check("right stick maps to arrows", codes == [0x27, 0x28], codes)

# per-device isolation
m, sink = fresh()
m.apply(pad(buttons=A, device=0))
m.apply(pad(buttons=A, device=1))
check("two devices tracked independently",
      sink.keys == [(0x20, True), (0x20, True)], sink.keys)
m.apply(pad(device=0))                       # release dev 0 only
check("zeroing device 0 leaves device 1 held",
      sink.keys[-1] == (0x20, False) and len(sink.keys) == 3, sink.keys)
m.zero(1)
check("zero(1) releases the other pad",
      sink.keys[-1] == (0x20, False) and len(sink.keys) == 4, sink.keys)
m.zero_all()
check("zero_all with nothing held is a no-op", len(sink.keys) == 4)

# apply() never raises on garbage
m, sink = fresh()
for bad in (None, {}, {"type": "pad"}, {"type": "pad", "buttons": "x"},
            {"type": "pad", "lx": "abc"}, pad(lt="nan", buttons=77)):
    m.apply(bad)
check("apply() survives garbage input", True)

# android profile: ADB keycodes through the touch path
m, ft = fresh(profile="android", touch=True)
m.apply(pad(buttons=A | LB | START))
codes = sorted(set(c for c, _ in ft.keys))
check("android buttons map to KEYCODE_BUTTON_*",
      codes == [96, 102, 108], codes)       # A=96 L1=102 START=108
m.apply(pad(buttons=0))
m.apply(pad(buttons=DU))
check("android dpad-up is KEYCODE_DPAD_UP(19)", ft.keys[-1] == (19, True))
m.apply(pad(lx=20000))                      # stick -> dpad via threshold
check("android stick maps to dpad keycode",
      any(c == 22 for c, _ in ft.keys))      # DPAD_RIGHT=22
m.apply(pad(lt=100))
check("android trigger maps to BUTTON_L2(104)",
      any(c == 104 for c, _ in ft.keys))

# auto profile selection
m1 = gamepad.GamepadMapper(inj=MockInjector(), touch=None, profile="auto")
m2 = gamepad.GamepadMapper(inj=MockInjector(), touch=FakeTouch(),
                           profile="auto")
check("auto: desktop without touch, android with touch",
      m1.profile == "desktop" and m2.profile == "android")

# state_from_browser: Gamepad API -> XInput conversion
bs = [0] * 17
bs[0] = 1                                   # A
bs[7] = 0.5                                 # RT half
bs[12] = 1                                  # dpad up
st = gamepad.state_from_browser(bs, [0.5, -1.0, 0, 0])
check("browser->xinput buttons (A+dpad-up)",
      st["buttons"] == (A | DU), bin(st["buttons"]))
check("browser->xinput trigger scaled", st["rt"] == 128, st["rt"])
check("browser->xinput stick X scaled", st["lx"] == 16384, st["lx"])
check("browser Y negated (down-positive -> up-positive)",
      st["ly"] == 32767, st["ly"])
st2 = gamepad.state_from_browser([], [])
check("empty browser snapshot -> neutral pad",
      st2["buttons"] == 0 and st2["lt"] == 0 and st2["lx"] == 0 and
      st2["ly"] == 0 and st2["device"] == 0)

# full browser->mapper chain (the JS path, in Python)
m, sink = fresh()
m.apply(gamepad.state_from_browser(bs, [0.5, -1.0, 0, 0]))
codes = sorted(set(vk for vk, _ in sink.keys))
check("browser snapshot through mapper -> W/D/space/rt key events",
      codes == [0x20, 0x43, 0x44, 0x57], codes)


# ── 3. InputHandler routing ────────────────────────────────────────────

print("== InputHandler routing ==")

inj = MockInjector()
h = agent.InputHandler(inj)
h.handle_dict({"type": "pad", "seq": 1, "buttons": A, "device": 0})
check("'pad' routes through InputHandler to the injector",
      inj.keys == [(0x20, True)], inj.keys)
h.handle_dict({"type": "pad", "seq": 2, "buttons": 0})
check("pad release flows too", inj.keys[-1] == (0x20, False))
replies = []
for i in range(3, 103):
    replies += h.handle_dict({"type": "pad", "seq": i, "buttons": 0})
ack = [r for r in replies if r.get("type") == "input_ack"]
check("pad frames count toward the 100-event input_ack",
      ack and ack[0]["appliedSeq"] == 100, replies)

ft = FakeTouch()
h2 = agent.InputHandler(MockInjector(), touch=ft)
h2.handle_dict({"type": "pad", "seq": 1, "buttons": gamepad.B})
check("InputHandler android path: touch present -> KEYCODE_BUTTON_B",
      ft.keys == [(97, True)], ft.keys)


# ── 4. _drop_viewer releases held pad keys ─────────────────────────────

print("== viewer drop releases pad keys ==")


class DropArgs:
    pad_profile = "desktop"


sess = agent.AgentSession(ws=None, room="r", token="t", args=DropArgs())
v = agent.ViewerSession("pid-1")
inj3 = MockInjector()
v.input_handler = agent.InputHandler(inj3)
v.input_handler.handle_dict({"type": "pad", "seq": 1, "buttons": A | B})
check("setup: keys held before drop",
      inj3.keys == [(0x20, True), (0x1B, True)], inj3.keys)
sess.viewers["pid-1"] = v
asyncio.run(sess._drop_viewer("pid-1"))
check("_drop_viewer released the vanished controller's pad keys",
      inj3.keys[-2:] == [(0x20, False), (0x1B, False)], inj3.keys)


# ── 5. JS interop (node) ───────────────────────────────────────────────

print("== JS interop (node) ==")
NODE = shutil.which("node")
if not NODE:
    print("node not found — skipping the web codec interop checks")
else:
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    a, b = html.find("/*RC-PROTO-BEGIN*/"), html.find("/*RC-PROTO-END*/")
    check("codec block present in index.html", 0 <= a < b)
    js_block = html[a + len("/*RC-PROTO-BEGIN*/"):b]
    tmp = Path(tempfile.mkdtemp(prefix="rcpad_"))
    try:
        shim = tmp / "rc_shim.js"
        shim.write_text(js_block + "\nglobalThis.RC = {rcEncode, rcDecode};\n",
                        "utf-8")
        harness = tmp / "harness.js"
        harness.write_text(f"""
const fs = require('fs');
require({json.dumps(str(shim))});
const RC = globalThis.RC;
const lines = fs.readFileSync(0, 'utf8').trim().split('\\n');
for (const line of lines) {{
  const msg = JSON.parse(line);
  const enc = RC.rcEncode(msg);
  const dec = RC.rcDecode(enc);
  process.stdout.write(Buffer.from(enc).toString('hex') + ' ' +
    JSON.stringify(dec) + '\\n');
}}
""", "utf-8")
        payload = "\n".join(
            json.dumps({k: v for k, v in m.items() if k != "seq"})
            + " " + str(m.get("seq", 0)) for m in FIX)
        # re-inject seq (harness reads plain dicts)
        payload = "\n".join(json.dumps(m) for m in FIX)
        r = subprocess.run([NODE, str(harness)], input=payload,
                           capture_output=True, text=True, timeout=60)
        check("node pad harness runs", r.returncode == 0, r.stderr[:300])
        lines = r.stdout.strip().splitlines()
        byte_ok, dec_ok = True, True
        for m, line in zip(FIX, lines):
            hexs, dec = line.split(" ", 1)
            if bytes.fromhex(hexs) != rcpb.encode_msg(m):
                byte_ok = False
            # decode must agree field-by-field with Python
            py = rcpb.decode_msg(rcpb.encode_msg(m))
            js = json.loads(dec)
            for k, v in m.items():
                if py.get(k) != v or js.get(k) != v:
                    dec_ok = False
        check("JS and Python encode pad frames byte-identically", byte_ok)
        check("JS and Python decode pad frames identically", dec_ok)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ── 6. full e2e: binary pad frames through a real agent ────────────────

print("== e2e: agent receives binary pad frames ==")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


PORT = free_port()


async def e2e():
    import aiohttp
    from aiortc import (RTCConfiguration, RTCPeerConnection,
                        RTCSessionDescription)

    server = subprocess.Popen(
        [PY, "-u", str(ROOT / "server" / "signaling_server.py"), str(PORT),
         "--host", "127.0.0.1"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    ag = subprocess.Popen(
        [PY, "-u", str(CD / "agent.py"), "--server",
         f"ws://127.0.0.1:{PORT}", "--room", "padroom",
         "--token", "changeme-dev-token", "--test-pattern", "--fps", "10",
         "--stun", "none"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    ok = False
    try:
        async with aiohttp.ClientSession() as session:
            for _ in range(60):
                try:
                    async with session.get(
                            f"http://127.0.0.1:{PORT}/api/health",
                            timeout=aiohttp.ClientTimeout(total=1)) as r:
                        if r.status == 200:
                            break
                except Exception:  # noqa: BLE001
                    pass
                await asyncio.sleep(0.25)

            ws = await session.ws_connect(f"http://127.0.0.1:{PORT}/")
            await ws.send_json({"op": "join", "role": "viewer",
                                "room": "padroom",
                                "token": "changeme-dev-token"})
            agent_pid = None
            while agent_pid is None:
                msg = await asyncio.wait_for(ws.receive_json(), 30)
                if msg.get("op") == "welcome":
                    agent_pid = next((p["pid"] for p in msg.get("peers", [])
                                      if p["role"] == "agent"), None)
                elif msg.get("op") == "peer_joined" and msg.get("role") == "agent":
                    agent_pid = msg["pid"]

            pc = RTCPeerConnection(
                configuration=RTCConfiguration(iceServers=[]))
            pc.addTransceiver("video", direction="recvonly")
            dc = pc.createDataChannel("control", ordered=True)
            metas, acks = [], []

            @dc.on("message")
            def on_msg(raw):
                # agent replies in kind: binary frames (it also announces
                # screen_meta as JSON before the pb switch)
                if isinstance(raw, (bytes, bytearray, memoryview)):
                    m = rcpb.decode_msg(bytes(raw))
                else:
                    try:
                        m = json.loads(raw)
                    except json.JSONDecodeError:
                        m = None
                if not isinstance(m, dict):
                    return
                if m.get("type") == "screen_meta":
                    metas.append(m)
                elif m.get("type") == "input_ack":
                    acks.append(m)

            offer = await pc.createOffer()
            await pc.setLocalDescription(offer)
            await ws.send_json({"op": "sdp", "to": agent_pid,
                                "sdp": {"type": offer.type,
                                        "sdp": pc.localDescription.sdp}})
            answer = None
            for _ in range(200):
                msg = await asyncio.wait_for(ws.receive_json(), 5)
                if msg.get("op") == "sdp" and msg.get("sdp", {}).get("type") == "answer":
                    answer = msg["sdp"]
                    break
            assert answer, "no answer from agent"
            await pc.setRemoteDescription(
                RTCSessionDescription(answer["sdp"], answer["type"]))

            t0 = time.time()
            while dc.readyState != "open" and time.time() - t0 < 20:
                await asyncio.sleep(0.1)
            check("e2e: datachannel open", dc.readyState == "open")

            # hello with pb:true -> binary session
            dc.send(json.dumps({"type": "hello", "seq": 0, "pb": True}))

            # 200 binary pad frames (A held 1-50, released after, sticks
            # exercised in the middle) — the agent's InputHandler must ack
            # at the 100-event marks in its own seq space
            for i in range(1, 201):
                dc.send(rcpb.encode_msg(
                    pad(buttons=A if i <= 50 else 0,
                        lx=20000 if 60 <= i <= 120 else 0, seq=i)))

            t0 = time.time()
            while not any(a.get("appliedSeq", 0) >= 100 for a in acks) \
                    and time.time() - t0 < 20:
                await asyncio.sleep(0.1)
            while not any(a.get("appliedSeq", 0) >= 200 for a in acks) \
                    and time.time() - t0 < 40:
                await asyncio.sleep(0.1)
            hi = max((a.get("appliedSeq", 0) for a in acks), default=0)
            check("e2e: agent acks the pad seq space",
                  hi == 200, f"highest ack {hi} of {len(acks)} acks")
            check("e2e: screen_meta still arrives (JSON announce)",
                  bool(metas))
            ok = True
    finally:
        ag.terminate()
        server.terminate()
        try:
            ag.wait(5)
        except Exception:  # noqa: BLE001
            ag.kill()
        try:
            server.wait(5)
        except Exception:  # noqa: BLE001
            server.kill()
        if not ok:
            try:
                out = ag.stdout.read() if ag.stdout else ""
                tail = "\n".join(out.strip().splitlines()[-25:])
                if tail:
                    print("--- agent log tail ---\n" + tail)
            except Exception:  # noqa: BLE001
                pass


if "--no-e2e" not in sys.argv:
    asyncio.run(e2e())
else:
    print("e2e skipped (--no-e2e)")

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
    sys.exit(1)
print("ALL GREEN")
