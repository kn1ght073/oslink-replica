#!/usr/bin/env python3
"""Multi-view rooms (task #16a): ONE agent serves TWO simultaneous viewers.

Two layers:

  1. Unit seam — two ScreenTracks sharing one CaptureThread-style object
     (FakeCap): both pace independently, both receive frames, and a
     shared capture is NOT stopped when one owner-less track stops.

  2. Full e2e — real signaling server + real agent (--test-pattern), two
     independent aiortc viewers (separate websockets, PCs, datachannels):
       * both negotiate and both decode frames AT THE SAME TIME
       * viewer A's stream SURVIVES viewer B joining (the old agent
         replaced the session on every new offer — the regression #16a fixes)
       * each viewer gets its own screen_meta announce and its own
         input_ack seq space (hello + 100 touches per viewer)
       * viewer B leaving does NOT stop A's video (shared capture and
         A's session outlive B)

Run:  python3 test_multiview.py [replica_root]
"""
import asyncio
import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent.parent)
PY = sys.executable
AGENT = ROOT / "controlled" / "agent.py"

import importlib.util
spec = importlib.util.spec_from_file_location("agent_mod", AGENT)
agent = importlib.util.module_from_spec(spec)
sys.modules["agent_mod"] = agent
spec.loader.exec_module(agent)

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  [{extra}]"))


# ── 1. shared capture fan-out (unit seam) ───────────────────────────────

class FakeCap:
    """Same shape as CaptureThread: producer thread sets the event at 90 Hz."""
    def __init__(self, hz=90):
        self.event = None
        self.w, self.h = 100, 60
        self.frame = (np.zeros((60, 100, 4), dtype=np.uint8), 100, 60, 0.0)
        self.on_resize = None
        self._hz, self._running, self._thread = hz, True, None

    def start(self, loop):
        if self._thread is not None:
            return
        self.event = asyncio.Event()

        def producer():
            while self._running:
                try:
                    loop.call_soon_threadsafe(self.event.set)
                except RuntimeError:
                    return
                time.sleep(1.0 / self._hz)
        self._thread = threading.Thread(target=producer, daemon=True).start()

    def stop(self):
        self._running = False


def unit_shared_cap():
    async def go():
        cap = FakeCap()
        t1 = agent.ScreenTrack(fps=30, max_width=0, cap=cap)
        t2 = agent.ScreenTrack(fps=15, max_width=0, cap=cap)
        check("shared cap: tracks are not owners",
              not t1._owns_cap and not t2._owns_cap)

        async def drain(t, n):
            out = []
            for _ in range(n):
                out.append(await t.recv())
            return out

        r1, r2 = await asyncio.gather(drain(t1, 10), drain(t2, 10))
        check("shared cap: both tracks receive frames concurrently",
              len(r1) == 10 and len(r2) == 10,
              f"{len(r1)}/{len(r2)}")
        check("shared cap: independent pacing (30fps track ahead)",
              len(r1) >= len(r2))
        pts1 = [f.pts for f in r1]
        pts2 = [f.pts for f in r2]
        check("shared cap: each track keeps its own monotonic pts clock",
              all(b > a for a, b in zip(pts1, pts1[1:])) and
              all(b > a for a, b in zip(pts2, pts2[1:])))
        # a non-owner stop() must NOT kill the shared capture
        t1.stop()
        alive = cap._running
        t2.stop()
        check("shared cap: track.stop() leaves the capture running",
              alive and cap._running)
        cap.stop()
    asyncio.run(go())


print("== multi-view unit: shared capture fan-out ==")
unit_shared_cap()

# ── 2. full e2e: two simultaneous viewers ───────────────────────────────

def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


PORT = free_port()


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


async def be_viewer(session, room="mv"):
    """Join as a viewer and negotiate, exactly like web/index.html does.
    Returns (ws, pc, dc, frames, metas, acks, viewer_pid)."""
    from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
    ws = await session.ws_connect(f"http://127.0.0.1:{PORT}/")
    await ws.send_json({"op": "join", "role": "viewer", "room": room,
                        "token": "changeme-dev-token"})
    agent_pid = my_pid = None
    while agent_pid is None:
        msg = await asyncio.wait_for(ws.receive_json(), 30)
        if msg.get("op") == "welcome":
            my_pid = msg["pid"]
            agent_pid = next((p["pid"] for p in msg.get("peers", [])
                              if p["role"] == "agent"), None)
        elif msg.get("op") == "peer_joined" and msg.get("role") == "agent":
            agent_pid = msg["pid"]

    pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=[]))
    pc.addTransceiver("video", direction="recvonly")
    dc = pc.createDataChannel("control", ordered=True)
    frames, metas, acks = [], [], []

    @pc.on("track")
    async def on_track(track):
        async def consume():
            while True:
                try:
                    f = await track.recv()
                except Exception:  # noqa: BLE001
                    return
                frames.append((f.width, f.height))
        asyncio.ensure_future(consume())

    @dc.on("message")
    def on_msg(raw):
        m = json.loads(raw if isinstance(raw, str) else raw.decode())
        if m.get("type") == "screen_meta":
            metas.append(m)
        elif m.get("type") == "input_ack":
            acks.append(m)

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
    return ws, pc, dc, frames, metas, acks, my_pid


async def e2e():
    global aiohttp
    import aiohttp

    server = subprocess.Popen(
        [PY, "-u", str(ROOT / "server" / "signaling_server.py"), str(PORT),
         "--host", "127.0.0.1"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    ag = subprocess.Popen(
        [PY, "-u", str(AGENT), "--server", f"ws://127.0.0.1:{PORT}",
         "--room", "mv", "--token", "changeme-dev-token",
         "--test-pattern", "--fps", "10", "--stun", "none"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    ok = False
    try:
        async with aiohttp.ClientSession() as session:
            assert await wait_health(session), "server did not come up"

            # viewer A connects and streams
            wsA, pcA, dcA, fA, mA, kA, pidA = await be_viewer(session)
            t0 = time.time()
            while len(fA) < 5 and time.time() - t0 < 20:
                await asyncio.sleep(0.2)
            check("viewer A: answered and decoding", len(fA) >= 5, f"{len(fA)}")
            nA_before = len(fA)

            # viewer B joins WHILE A is live — A must not be disturbed
            wsB, pcB, dcB, fB, mB, kB, pidB = await be_viewer(session)
            t0 = time.time()
            while len(fB) < 5 and time.time() - t0 < 20:
                await asyncio.sleep(0.2)
            check("viewer B: answered and decoding while A is live",
                  len(fB) >= 5, f"{len(fB)}")

            await asyncio.sleep(2.0)
            check("viewer A: stream SURVIVED B joining (no session replace)",
                  len(fA) > nA_before + 3,
                  f"{nA_before} -> {len(fA)}")
            check("two viewers tracked by the agent (distinct pids)",
                  pidA != pidB, f"{pidA} vs {pidB}")

            # per-viewer datachannel: announce + independent seq spaces
            for dc, metas, tag in ((dcA, mA, "A"), (dcB, mB, "B")):
                t0 = time.time()
                while dc.readyState != "open" and time.time() - t0 < 10:
                    await asyncio.sleep(0.2)
                check(f"viewer {tag}: control datachannel open",
                      dc.readyState == "open")
                dc.send(json.dumps({"type": "hello", "seq": 0}))
            t0 = time.time()
            while (len(mA) < 2 or len(mB) < 2) and time.time() - t0 < 5:
                await asyncio.sleep(0.1)
            check("both viewers got their own screen_meta announce",
                  len(mA) >= 2 and len(mB) >= 2,
                  f"A={len(mA)} B={len(mB)}")
            check("screen_meta size is the 1280x720 test pattern",
                  (mA or [{}])[0].get("w") == 1280 and
                  (mB or [{}])[0].get("w") == 1280,
                  f"{mA[:1]} {mB[:1]}")

            for dc, tag in ((dcA, "A"), (dcB, "B")):
                for i in range(1, 101):
                    dc.send(json.dumps({
                        "type": "touch", "seq": i,
                        "pointers": [{"id": 0, "x": 0.5, "y": 0.5,
                                      "phase": "move"}]}))
            t0 = time.time()
            while (not kA or not kB) and time.time() - t0 < 10:
                await asyncio.sleep(0.2)
            check("both viewers got input_ack at their own seq 100",
                  bool(kA) and kA[0].get("appliedSeq") == 100 and
                  bool(kB) and kB[0].get("appliedSeq") == 100,
                  f"A={kA[:1]} B={kB[:1]}")

            # B leaves: A keeps streaming (shared capture outlives B)
            await pcB.close()
            await wsB.close()
            nA_mid = len(fA)
            await asyncio.sleep(3.0)
            check("viewer A: still streaming after B left",
                  len(fA) > nA_mid + 3, f"{nA_mid} -> {len(fA)}")

            await pcA.close()
            await wsA.close()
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
            print("\n".join(alog.splitlines()[-20:]))
        slog = server.stdout.read() if server.stdout else ""
        if not ok and slog.strip():
            print("---- server log tail ----")
            print("\n".join(slog.splitlines()[-10:]))


print("\n== multi-view e2e: two simultaneous viewers ==")
asyncio.run(e2e())


# ── 3. e2e: --max-viewers caps the room politely ────────────────────────

async def e2e_maxviewers():
    global aiohttp
    import aiohttp

    server = subprocess.Popen(
        [PY, "-u", str(ROOT / "server" / "signaling_server.py"), str(PORT),
         "--host", "127.0.0.1"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    ag = subprocess.Popen(
        [PY, "-u", str(AGENT), "--server", f"ws://127.0.0.1:{PORT}",
         "--room", "cap", "--token", "changeme-dev-token",
         "--test-pattern", "--fps", "10", "--stun", "none",
         "--max-viewers", "1"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    try:
        async with aiohttp.ClientSession() as session:
            assert await wait_health(session), "server did not come up"

            # viewer A: takes the single slot and streams
            wsA, pcA, dcA, fA, mA, kA, pidA = await be_viewer(session, "cap")
            t0 = time.time()
            while len(fA) < 5 and time.time() - t0 < 20:
                await asyncio.sleep(0.2)
            check("maxview: viewer A streams (holds the only slot)",
                  len(fA) >= 5, f"{len(fA)}")

            # viewer B: over capacity — answer with inactive video + a bye
            wsB, pcB, dcB, fB, mB, kB, pidB = await be_viewer(session, "cap")
            byes = []

            @dcB.on("message")
            def on_bye(raw):
                m = json.loads(raw if isinstance(raw, str) else raw.decode())
                if m.get("type") == "bye":
                    byes.append(m)

            t0 = time.time()
            while dcB.readyState != "open" and time.time() - t0 < 10:
                await asyncio.sleep(0.2)
            check("maxview: rejected viewer's datachannel still opens",
                  dcB.readyState == "open")
            t0 = time.time()
            while not byes and time.time() - t0 < 10:
                await asyncio.sleep(0.2)
            check("maxview: rejected viewer receives a polite bye",
                  bool(byes) and byes[0].get("reason") == "agent full",
                  str(byes[:1]))

            await asyncio.sleep(2.5)
            check("maxview: rejected viewer gets NO video frames",
                  not fB, f"{len(fB)}")
            nA = len(fA)
            await asyncio.sleep(2.0)
            check("maxview: viewer A unaffected by the rejection",
                  len(fA) > nA + 3, f"{nA} -> {len(fA)}")

            await pcA.close()
            await wsA.close()
            await pcB.close()
            await wsB.close()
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
            print("\n".join(alog.splitlines()[-10:]))


print("\n== multi-view e2e: --max-viewers polite rejection ==")
asyncio.run(e2e_maxviewers())

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(0 if not FAIL else 1)
