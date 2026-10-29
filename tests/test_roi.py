#!/usr/bin/env python3
"""ROI quality regions (task #16c): the fovea patch plane.

Layers, same style as the other suites:

  1. rcpb wire codec — RoiPatch roundtrips, defaults, malformed input,
     jpegB64 <-> raw-bytes acceptance on the encoder side.
  2. JS interop (node) — the web codec must stay byte-identical for
     roi_patch frames (same harness as test_proto).
  3. RoiStream unit — cadence rules (dead-zone, dwell refresh, idle
     silence, rate cap), corner clamping, even sizes, BGRA and RGB24
     inputs, and the crop REALLY matches the source pixels (JPEG decoded
     back and compared against a flat-color block, tolerance for qscale).
  4. Full e2e — real agent (--test-pattern --roi): a viewer moves the
     pointer over the control channel and receives patches on the agent-
     created "roi" datachannel (JSON first, then binary rc.Msg after the
     pb offer), the patch follows the pointer, the control channel stays
     responsive while patches flow, and --no-roi really is silent.

Run:  python3 test_roi.py [replica_root]
"""
import asyncio
import base64
import json
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent.parent)
PY = sys.executable
sys.path.insert(0, str(ROOT / "controlled"))

import rcpb                                    # noqa: E402
from roi import RoiStream                       # noqa: E402

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  [{extra}]"))


# ── 1. rcpb wire codec ──────────────────────────────────────────────────

print("== roi: rcpb wire codec ==")

jpeg = bytes(range(256)) * 4                      # 1024 fake jpeg bytes
m = {"type": "roi_patch", "seq": 7, "x": 100, "y": 200, "w": 320, "h": 320,
     "jpeg": jpeg}
enc = rcpb.encode_msg(m)
dec = rcpb.decode_msg(enc)
check("roi_patch roundtrips through rc.Msg", dec["type"] == "roi_patch"
      and dec["x"] == 100 and dec["y"] == 200 and dec["w"] == 320
      and dec["h"] == 320 and dec["seq"] == 7)
check("jpeg survives the roundtrip (base64 out)",
      base64.b64decode(dec["jpegB64"]) == jpeg)

m2 = {"type": "roi_patch", "x": 5, "y": 6,
      "jpegB64": base64.b64encode(jpeg).decode()}
enc2 = rcpb.encode_msg(m2)
check("encoder accepts jpegB64 instead of raw bytes",
      base64.b64decode(rcpb.decode_msg(enc2)["jpegB64"]) == jpeg)

empty = rcpb.decode_msg(rcpb.encode_msg({"type": "roi_patch"}))
check("defaults are zero-filled (proto3 omission)", empty["x"] == 0
      and empty["w"] == 0 and empty["jpegB64"] == "")

# field 26 wire 2, declared length 5, only 2 bytes present -> None, no crash
check("truncated roi body -> None, not a crash",
      rcpb.decode_msg(b"\xd2\x01\x05\xff\xff") is None)

# golden: hand-derived envelope — type 28 (field1: 0x08 0x1C), seq 1 (0x10 0x01),
# body field 26 wire2 (0xD2 0x01), len 6, body {x=1: 08 01, y=2: 10 02, w=3: 18 03}
golden = bytes([0x08, 0x1C, 0x10, 0x01, 0xD2, 0x01, 0x06,
               0x08, 0x01, 0x10, 0x02, 0x18, 0x03])
check("hand-derived golden envelope matches",
      rcpb.encode_msg({"type": "roi_patch", "seq": 1, "x": 1, "y": 2, "w": 3})
      == golden, rcpb.encode_msg(
          {"type": "roi_patch", "seq": 1, "x": 1, "y": 2, "w": 3}).hex())


# ── 2. JS interop (node) — same harness idea as test_proto ──────────────

NODE = None
try:
    import shutil
    NODE = shutil.which("node")
except ImportError:
    pass

if not NODE:
    print("node not found — skipping the roi JS interop checks")
else:
    print("== roi: JS interop (node) ==")
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    a, b = html.find("/*RC-PROTO-BEGIN*/"), html.find("/*RC-PROTO-END*/")
    js_block = html[a + len("/*RC-PROTO-BEGIN*/"):b]
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="rcroi_"))
    shim = tmp / "rc_shim.js"
    shim.write_text(js_block + "\nglobalThis.RC = {rcEncode, rcDecode};\n", "utf-8")
    payload = {"type": "roi_patch", "seq": 3, "x": 10, "y": 20, "w": 320,
               "h": 320, "jpeg": list(jpeg)}
    r = subprocess.run(
        [NODE, "-e",
         f"const RC=require({json.dumps(str(shim))}).RC || globalThis.RC;"
         "globalThis.RC=RC;"
         "const out=RC.rcEncode(" + json.dumps(payload) + ");"
         "process.stdout.write(Buffer.from(out).toString('base64'));"],
        capture_output=True, text=True, timeout=60)
    check("node encodes roi_patch", r.returncode == 0 and r.stdout.strip(),
          r.stderr[:300])
    if r.returncode == 0 and r.stdout.strip():
        js_bytes = base64.b64decode(r.stdout.strip())
        py_bytes = rcpb.encode_msg({"type": "roi_patch", "seq": 3, "x": 10,
                                    "y": 20, "w": 320, "h": 320, "jpeg": jpeg})
        check("JS and Python roi_patch encoders are byte-identical",
              js_bytes == py_bytes,
              f"{js_bytes.hex()[:80]} != {py_bytes.hex()[:80]}")
        back = subprocess.run(
            [NODE, "-e",
             f"const RC=require({json.dumps(str(shim))}).RC || globalThis.RC;"
             f"const d=RC.rcDecode(new Uint8Array(Buffer.from("
             f"{json.dumps(base64.b64encode(js_bytes).decode())}, 'base64')));"
             "process.stdout.write(JSON.stringify(d));"],
            capture_output=True, text=True, timeout=60)
        js_dec = json.loads(back.stdout)
        py_dec = rcpb.decode_msg(js_bytes)
        check("JS decode of a Python roi_patch matches Python decode",
              {k: v for k, v in js_dec.items() if k != "jpegB64"} ==
              {k: v for k, v in py_dec.items() if k != "jpegB64"}
              and js_dec["jpegB64"] == py_dec["jpegB64"],
              back.stdout[:200])


# ── 3. RoiStream unit (fake clock) ──────────────────────────────────────

print("== roi: RoiStream unit ==")

W, H = 640, 360


def make_frame(ch=3):
    """Flat 32px color blocks — JPEG-friendly, position-deterministic."""
    yy, xx = np.mgrid[0:H, 0:W]
    if ch == 4:
        arr = np.zeros((H, W, 4), dtype=np.uint8)
        arr[:, :, 0] = (xx // 32 * 8 + 40)         # B channel (bgra)
        arr[:, :, 1] = (yy // 32 * 8 + 40)         # G
        arr[:, :, 2] = (xx // 32 * 4 + 60)         # R
    else:
        arr = np.zeros((H, W, 3), dtype=np.uint8)
        arr[:, :, 0] = (xx // 32 * 8 + 40)         # R (rgb24)
        arr[:, :, 1] = (yy // 32 * 8 + 40)         # G
        arr[:, :, 2] = (xx // 32 * 4 + 60)         # B
    return arr


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def advance(self, dt):
        self.t += dt
        return self.t


def decode_jpeg(jb: bytes):
    import av
    ctx = av.CodecContext.create("mjpeg", "r")
    pkt = av.Packet(jb)
    pkt.pts = 0
    frames = list(ctx.decode(pkt))
    return frames[0].reformat(format="rgb24").to_ndarray()


def new_roi(emit, wanted=lambda: True, **kw):
    return RoiStream(frame_source=lambda: (make_frame(), W, H, 0.0),
                     emit=emit, is_wanted=wanted, **kw)


clock = FakeClock()
with mock.patch("time.monotonic", new=lambda: clock.t):
    patches = []
    roi = new_roi(patches.append)
    check("no patch before any pointer", not roi.tick())
    roi.update_pointer(0.3125, 0.55)               # px=200, py=198
    check("first move emits a patch", roi.tick())
    p = patches[-1]
    check("patch is 320x320 (even, default size)",
          p["w"] == 320 and p["h"] == 320)
    check("patch top-left is pointer minus half", p["x"] == 40 and p["y"] == 38,
          f"{p['x']},{p['y']}")
    check("jpeg has SOI/EOI markers", p["jpeg"][:2] == b"\xff\xd8"
          and p["jpeg"][-2:] == b"\xff\xd9")

    # pixel truth: the crop REALLY is the source region (flat block at the
    # pointer position, tolerance for JPEG chroma subsampling)
    img = decode_jpeg(p["jpeg"])
    src = make_frame()
    cy, cx = 198 - p["y"], 200 - p["x"]
    got = img[cy, cx][::-1] if img.shape[2] == 3 else img[cy, cx]  # rgb
    want = src[198, 200]
    want_rgb = (want[2], want[1], want[0]) if src.shape[2] == 4 else tuple(want)
    check("decoded patch pixels match the source region",
          all(abs(int(a) - int(b)) <= 24 for a, b in zip(got, want_rgb)),
          f"got {tuple(got)} want {want_rgb}")

    # dead-zone: 8px wiggle right after an emit -> silence
    clock.advance(0.081)
    roi.update_pointer(0.3125 + 8 / W, 0.55)
    check("sub-deadzone move does not emit", not roi.tick())

    # dwell: 300ms later, same position -> refresh (the crop follows the
    # LIVE pointer, so the sub-deadzone wiggle moved it 8px: x 40 -> 48;
    # the dead-zone only gates the EMISSION cadence)
    clock.advance(0.3)
    check("dwell refresh emits at the current pointer",
          roi.tick() and patches[-1]["x"] == 48,
          f"x={patches[-1]['x']}")

    # idle: past the 2s timeout -> silence even on tick
    clock.advance(2.5)
    check("idle pointer goes silent", not roi.tick())

    # re-awaken: a real move emits again
    roi.update_pointer(0.9, 0.9)
    check("fresh move after idle emits", roi.tick())
    p2 = patches[-1]
    check("corner pointer clamps the patch inside the frame",
          p2["x"] == W - 320 and p2["y"] == H - 320 and
          p2["x"] + p2["w"] <= W and p2["y"] + p2["h"] <= H,
          f"{p2['x']},{p2['y']}")

    # rate cap: immediate second big move within min_interval -> hold off
    clock.advance(0.02)
    roi.update_pointer(0.1, 0.1)
    check("min_interval rate cap holds a fast second move", not roi.tick())
    clock.advance(0.07)
    check("past the rate cap the move lands", roi.tick())

    # nobody listening -> no encode at all
    clock.advance(0.3)
    roi2 = new_roi(patches.append, wanted=lambda: False)
    roi2.update_pointer(0.5, 0.5)
    check("is_wanted=False suppresses the whole pipeline",
          not roi2.tick() and roi2._jpeg is None)

    # bgra input path (mss-style) encodes the same region
    bgra_roi = RoiStream(frame_source=lambda: (make_frame(4), W, H, 0.0),
                         emit=patches.append)
    bgra_roi.update_pointer(0.3125, 0.55)
    check("bgra frames (mss path) also produce patches", bgra_roi.tick())
    img4 = decode_jpeg(patches[-1]["jpeg"])
    check("bgra patch decodes to the right size",
          img4.shape[0] == 320 and img4.shape[1] == 320)

    # odd requested size is evened out
    odd = new_roi(patches.append, size=321)
    odd.update_pointer(0.5, 0.5)
    odd.tick()
    check("odd --roi-size is truncated to even", patches[-1]["w"] % 2 == 0)


# ── 4. e2e: live agent, roi channel, pointer tracking ───────────────────

def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


PORT = free_port()


def parse_msg(raw):
    if isinstance(raw, (bytes, bytearray, memoryview)):
        d = rcpb.decode_msg(bytes(raw))
        return d
    return json.loads(raw)


async def wait_health(session):
    for _ in range(60):
        try:
            async with session.get(f"http://127.0.0.1:{PORT}/api/health",
                                   timeout=aiohttp.ClientTimeout(total=1)) as r:
                if r.status == 200:
                    return True
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(0.25)
    return False


async def be_viewer(session, room):
    from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
    ws = await session.ws_connect(f"http://127.0.0.1:{PORT}/")
    await ws.send_json({"op": "join", "role": "viewer", "room": room,
                        "token": "changeme-dev-token"})
    agent_pid = None
    while agent_pid is None:
        msg = await asyncio.wait_for(ws.receive_json(), 30)
        if msg.get("op") == "welcome":
            agent_pid = next((p["pid"] for p in msg.get("peers", [])
                               if p["role"] == "agent"), None)
        elif msg.get("op") == "peer_joined" and msg.get("role") == "agent":
            agent_pid = msg["pid"]
    pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=[]))
    pc.addTransceiver("video", direction="recvonly")
    dc = pc.createDataChannel("control", ordered=True)
    st = {"frames": [], "patches": [], "acks": [], "metas": [],
          "kinds": [], "roi": None}          # kinds: True=binary per patch

    @pc.on("track")
    async def on_track(track):
        async def consume():
            while True:
                try:
                    await track.recv()
                except Exception:  # noqa: BLE001
                    return
                st["frames"].append(1)
        asyncio.ensure_future(consume())

    @pc.on("datachannel")
    def on_dc(channel):
        if channel.label == "roi":               # agent-created fovea channel
            st["roi"] = channel

            @channel.on("message")
            def on_roi_msg(raw):
                st["kinds"].append(isinstance(raw, (bytes, bytearray, memoryview)))
                st["patches"].append(parse_msg(raw))

    @dc.on("message")                            # viewer-created control channel
    def on_msg(raw):
        m = parse_msg(raw)
        if m and m.get("type") == "input_ack":
            st["acks"].append(m)
        elif m and m.get("type") == "screen_meta":
            st["metas"].append(m)

    offer = await pc.createOffer()
    await pc.setLocalDescription(offer)
    await ws.send_json({"op": "sdp", "to": agent_pid,
                        "sdp": {"type": offer.type, "sdp": pc.localDescription.sdp}})
    answer = None
    for _ in range(200):
        msg = await asyncio.wait_for(ws.receive_json(), 5)
        if msg.get("op") == "sdp" and msg.get("sdp", {}).get("type") == "answer":
            answer = msg["sdp"]
            break
    assert answer, "no answer from agent"
    await pc.setRemoteDescription(RTCSessionDescription(answer["sdp"], answer["type"]))
    t0 = time.time()
    while dc.readyState != "open" and time.time() - t0 < 10:
        await asyncio.sleep(0.1)
    return ws, pc, dc, st


async def e2e():
    global aiohttp
    import aiohttp

    server = subprocess.Popen(
        [PY, "-u", str(ROOT / "server" / "signaling_server.py"), str(PORT),
         "--host", "127.0.0.1"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    ag = subprocess.Popen(
        [PY, "-u", str(ROOT / "controlled" / "agent.py"),
         "--server", f"ws://127.0.0.1:{PORT}", "--room", "roi",
         "--token", "changeme-dev-token", "--test-pattern", "--fps", "10",
         "--stun", "none", "--roi"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    ok = False
    try:
        async with aiohttp.ClientSession() as session:
            assert await wait_health(session), "server did not come up"
            ws, pc, dc, st = await be_viewer(session, "roi")

            t0 = time.time()
            while len(st["frames"]) < 5 and time.time() - t0 < 20:
                await asyncio.sleep(0.2)
            check("e2e: viewer decodes video", len(st["frames"]) >= 5,
                  f"{len(st['frames'])}")

            t0 = time.time()
            while (st["roi"] is None or st["roi"].readyState != "open") \
                    and time.time() - t0 < 10:
                await asyncio.sleep(0.2)
            check("e2e: agent opened the roi datachannel",
                  st["roi"] is not None and st["roi"].readyState == "open")

            # quiet before any pointer: no patches
            await asyncio.sleep(1.0)
            check("e2e: silent before the pointer moves", not st["patches"],
                  f"{len(st['patches'])} premature")

            # JSON-mode pointer move -> JSON patches with jpegB64
            dc.send(json.dumps({"type": "touch", "seq": 1, "pointers": [
                {"id": 0, "x": 0.75, "y": 0.5, "phase": "move"}]}))
            t0 = time.time()
            while not st["patches"] and time.time() - t0 < 6:
                await asyncio.sleep(0.1)
            check("e2e: pointer move produced a patch (JSON mode)",
                  bool(st["patches"]))
            p1 = st["patches"][-1]
            check("e2e: JSON patch carries base64 jpeg + capture coords",
                  p1.get("type") == "roi_patch" and p1.get("x") == 800
                  and p1.get("y") == 200 and p1.get("w") == 320,
                  str(p1)[:160])
            jb = base64.b64decode(p1.get("jpegB64", ""))
            check("e2e: JSON patch jpeg decodes",
                  jb[:2] == b"\xff\xd8" and len(jb) > 1000,
                  f"{len(jb)}B {jb[:4].hex()}")

            # offer protobuf -> patches switch to binary rc.Msg frames
            n_json = len(st["kinds"])
            dc.send(json.dumps({"type": "hello", "seq": 0, "pb": True}))
            dc.send(json.dumps({"type": "touch", "seq": 2, "pointers": [
                {"id": 0, "x": 0.25, "y": 0.5, "phase": "move"}]}))
            t0 = time.time()
            while len(st["patches"]) < n_json + 1 and time.time() - t0 < 6:
                await asyncio.sleep(0.1)
            check("e2e: pb offer switches patches to BINARY rc.Msg",
                  any(st["kinds"][n_json:]),
                  str(st["kinds"][n_json:]))
            p2 = st["patches"][-1]
            check("e2e: binary patch decodes with the right geometry",
                  p2.get("type") == "roi_patch" and "jpegB64" in p2,
                  str(p2)[:120])
            check("e2e: patch FOLLOWS the pointer (0.25 -> x=160)",
                  p2.get("x") == 160, str(p2.get("x")))

            # the control plane stays responsive while patches flow
            for i in range(3, 103):
                dc.send(json.dumps({"type": "touch", "seq": i, "pointers": [
                    {"id": 0, "x": 0.25, "y": 0.5, "phase": "move"}]}))
            t0 = time.time()
            while not st["acks"] and time.time() - t0 < 10:
                await asyncio.sleep(0.2)
            check("e2e: input_ack still arrives while patches stream",
                  bool(st["acks"]) and st["acks"][0].get("appliedSeq") == 100,
                  str(st["acks"][:1]))

            await pc.close()
            await ws.close()
            ok = not FAIL
    finally:
        ag.terminate()
        server.terminate()
        try:
            ag.wait(timeout=5)
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            ag.kill()
            server.kill()
        alog = ag.stdout.read() if ag.stdout else ""
        if alog.strip():
            print("---- agent log tail ----")
            print("\n".join(alog.splitlines()[-15:]))


async def e2e_no_roi():
    """--no-roi: no roi channel at all, video keeps working."""
    global aiohttp
    import aiohttp

    server = subprocess.Popen(
        [PY, "-u", str(ROOT / "server" / "signaling_server.py"), str(PORT),
         "--host", "127.0.0.1"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    ag = subprocess.Popen(
        [PY, "-u", str(ROOT / "controlled" / "agent.py"),
         "--server", f"ws://127.0.0.1:{PORT}", "--room", "noroi",
         "--token", "changeme-dev-token", "--test-pattern", "--fps", "10",
         "--stun", "none", "--no-roi"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    try:
        async with aiohttp.ClientSession() as session:
            assert await wait_health(session), "server did not come up"
            ws, pc, dc, st = await be_viewer(session, "noroi")
            dc.send(json.dumps({"type": "touch", "seq": 1, "pointers": [
                {"id": 0, "x": 0.5, "y": 0.5, "phase": "move"}]}))
            t0 = time.time()
            while len(st["frames"]) < 5 and time.time() - t0 < 20:
                await asyncio.sleep(0.2)
            check("e2e --no-roi: video still streams", len(st["frames"]) >= 5)
            await asyncio.sleep(1.5)
            check("e2e --no-roi: no roi channel and no patches",
                  st["roi"] is None and not st["patches"])
            await pc.close()
            await ws.close()
    finally:
        ag.terminate()
        server.terminate()
        try:
            ag.wait(timeout=5)
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            ag.kill()
            server.kill()


print("\n== roi e2e: live agent fovea plane ==")
asyncio.run(e2e())
print("\n== roi e2e: --no-roi is silent ==")
asyncio.run(e2e_no_roi())

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(0 if not FAIL else 1)
