#!/usr/bin/env python3
"""End-to-end test: signaling server + agent (test-pattern) + aiortc viewer.

Run:  python3 test_e2e.py [replica_root]

Spawns the real server and agent CLIs as subprocesses, then acts as a
browser-equivalent viewer (same message flow as web/index.html):
join -> offer (recvonly video + control datachannel) -> answer -> frames.
Verifies the FULL three-plane stack: HTTP page, signaling, video plane
(frames decoded at 1280x720), and input plane (hello -> screen_meta,
100 events -> input_ack).
"""
import asyncio
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent.parent)
PY = sys.executable


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


PORT = free_port()
PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  [{extra}]"))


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


async def main():
    global aiohttp
    import aiohttp
    from aiortc import (RTCConfiguration, RTCPeerConnection,
                        RTCSessionDescription)


    server = subprocess.Popen(
        [PY, "-u", str(ROOT / "server" / "signaling_server.py"), str(PORT),
         "--host", "127.0.0.1"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    agent = subprocess.Popen(
        [PY, "-u", str(ROOT / "controlled" / "agent.py"),
         "--server", f"ws://127.0.0.1:{PORT}", "--room", "e2e",
         "--token", "changeme-dev-token", "--test-pattern", "--fps", "10",
         "--stun", "none"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    ok = False
    try:
        async with aiohttp.ClientSession() as session:
            # ── control plane ────────────────────────────────────────
            assert await wait_health(session), "server did not come up"
            async with session.get(f"http://127.0.0.1:{PORT}/") as r:
                html = await r.text()
                check("web controller served on the same port",
                      r.status == 200 and "OSLink" in html)
            print(f"       (server pid {server.pid}, agent pid {agent.pid}, "
                  f"port {PORT})")

            async with session.ws_connect(f"http://127.0.0.1:{PORT}/") as ws:
                await ws.send_json({"op": "join", "role": "viewer",
                                    "room": "e2e",
                                    "token": "changeme-dev-token"})
                agent_pid = None
                while agent_pid is None:
                    msg = await asyncio.wait_for(ws.receive_json(), 30)
                    if msg.get("op") == "welcome":
                        agent_pid = next((p["pid"] for p in msg.get("peers", [])
                                          if p["role"] == "agent"), None)
                    elif msg.get("op") == "peer_joined" and msg.get("role") == "agent":
                        agent_pid = msg["pid"]
                check("agent discovered in room", agent_pid and
                      agent_pid.startswith("agent"))

                # ── video plane offer (browser-equivalent flow) ──────
                pc = RTCPeerConnection(
                    configuration=RTCConfiguration(iceServers=[]))
                pc.addTransceiver("video", direction="recvonly")
                dc = pc.createDataChannel("control", ordered=True)
                frames, meta_reply, acks = [], [], []

                @pc.on("connectionstatechange")
                async def on_cs():
                    print(f"       viewer pc state: {pc.connectionState} "
                          f"ice={pc.iceConnectionState} sctp="
                          f"{getattr(pc.sctp, 'state', None)}")

                @pc.on("track")
                async def on_track(track):
                    print("  ok   video track received")
                    asyncio.ensure_future(consume(track))

                async def consume(track):
                    # aiortc RemoteStreamTrack: frames arrive via recv()
                    # (there is no "frame_received" event in aiortc)
                    while True:
                        try:
                            frame = await track.recv()
                        except Exception:  # noqa: BLE001
                            return
                        if len(frames) == 1:
                            print(f"       frame size: {frame.width}x{frame.height}")
                        frames.append((frame.width, frame.height))

                @dc.on("open")
                def on_dc_open():
                    print("       viewer dc open")

                @dc.on("message")
                def on_msg(raw):
                    m = json.loads(raw if isinstance(raw, str) else raw.decode())
                    if m.get("type") == "screen_meta":
                        meta_reply.append(m)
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
                check("offer answered, remote description applied", True)

                # ── video plane data ──────────────────────────────────
                t0 = time.time()
                while len(frames) < 15 and time.time() - t0 < 40:
                    await asyncio.sleep(0.5)
                check(f"video frames decoded ({len(frames)} >= 15)",
                      len(frames) >= 15)
                if frames:
                    check("frame size is 1280x720 (test pattern)",
                          frames[0] == (1280, 720), str(frames[0]))

                # ── input plane ───────────────────────────────────────
                t0 = time.time()
                while dc.readyState != "open" and time.time() - t0 < 10:
                    await asyncio.sleep(0.2)
                check("control datachannel open", dc.readyState == "open")

                t0 = time.time()
                while not meta_reply and time.time() - t0 < 5:
                    await asyncio.sleep(0.1)
                check("proactive screen_meta on channel open",
                      bool(meta_reply) and meta_reply[0].get("w") == 1280,
                      str(meta_reply[:1]))

                dc.send(json.dumps({"type": "hello", "seq": 0}))
                t0 = time.time()
                while len(meta_reply) < 2 and time.time() - t0 < 5:
                    await asyncio.sleep(0.1)
                check("hello -> screen_meta reply", len(meta_reply) >= 2)

                for i in range(1, 101):
                    dc.send(json.dumps({
                        "type": "touch", "seq": i,
                        "pointers": [{"id": 0, "x": 0.5, "y": 0.5,
                                      "phase": "move"}]}))
                t0 = time.time()
                while not acks and time.time() - t0 < 10:
                    await asyncio.sleep(0.2)
                check("100 input events -> input_ack (MultiTouchRsp style)",
                      bool(acks) and acks[0].get("appliedSeq") == 100
                      and acks[0].get("missing") == [], str(acks[:1]))

                await pc.close()
                ok = not FAIL
    finally:
        agent.terminate()
        server.terminate()
        try:
            agent.wait(timeout=5)
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            agent.kill()
            server.kill()
        alog = agent.stdout.read() if agent.stdout else ""
        if alog.strip():
            print("---- agent log tail ----")
            print("\n".join(alog.splitlines()[-15:]))
        slog = server.stdout.read() if server.stdout else ""
        if not ok and slog.strip():
            print("---- server log tail ----")
            print("\n".join(slog.splitlines()[-10:]))

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    sys.exit(0 if ok else 1)


asyncio.run(main())
