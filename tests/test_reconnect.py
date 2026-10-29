#!/usr/bin/env python3
"""Reconnect backoff (task #18 polish): the agent is a service, not a script.

  1. Unit — the backoff ladder: exact exponential sequence, cap, custom
     parameters, determinism (jitter is applied by the caller, not here).
  2. Live e2e — server + agent + viewer streaming; the server is KILLED;
     a new server is started on the SAME port; the agent (mid-session
     loss -> close viewers -> backoff -> rejoin) rejoins the room on its
     own and a SECOND viewer negotiates and streams. The old behavior
     was: any signaling drop ends the agent process.

Run:  python3 test_reconnect.py [replica_root]
"""
import asyncio
import itertools
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent.parent)
PY = sys.executable

import importlib.util
spec = importlib.util.spec_from_file_location(
    "agent_mod", ROOT / "controlled" / "agent.py")
agent = importlib.util.module_from_spec(spec)
sys.modules["agent_mod"] = agent
spec.loader.exec_module(agent)

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  [{extra}]"))


# ── 1. the ladder (pure, deterministic) ────────────────────────────────

print("== reconnect: backoff ladder unit ==")

d = list(itertools.islice(agent.backoff_delays(), 12))
check("default ladder: 1s base, x1.7 growth",
      d[0] == 1.0 and abs(d[1] - 1.7) < 1e-9 and abs(d[2] - 2.89) < 1e-9,
      str(d[:3]))
check("ladder caps at 30s", d[-1] == 30.0 and max(d) == 30.0, str(d[-3:]))
first_cap = next(i for i, x in enumerate(d) if x == 30.0)
check("cap is approached exponentially (8th-ish step, not linear)",
      6 <= first_cap <= 10, f"first cap at step {first_cap}")
d2 = list(itertools.islice(agent.backoff_delays(base=0.5, factor=2.0, cap=5.0), 20))
check("custom base/factor/cap honored",
      d2[0] == 0.5 and d2[1] == 1.0 and max(d2) == 5.0 and d2[-1] == 5.0)
d3 = list(itertools.islice(agent.backoff_delays(), 6))
d4 = list(itertools.islice(agent.backoff_delays(), 6))
check("ladder is deterministic (jitter lives in the caller)", d3 == d4)


# ── 2. live e2e: kill the server, bring it back, agent rejoins ──────────

def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


PORT = free_port()


async def wait_health(session, tries=80):
    for _ in range(tries):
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
    from aiortc import (RTCConfiguration, RTCPeerConnection,
                        RTCSessionDescription)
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
    frames, metas = [], []

    @pc.on("track")
    async def on_track(track):
        async def consume():
            while True:
                try:
                    await track.recv()
                except Exception:  # noqa: BLE001
                    return
                frames.append(1)
        asyncio.ensure_future(consume())

    @dc.on("message")
    def on_msg(raw):
        m = json.loads(raw if isinstance(raw, str) else raw.decode())
        if m.get("type") == "screen_meta":
            metas.append(m)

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
    return ws, pc, dc, frames


async def e2e():
    global aiohttp
    import aiohttp

    def spawn_server():
        return subprocess.Popen(
            [PY, "-u", str(ROOT / "server" / "signaling_server.py"), str(PORT),
             "--host", "127.0.0.1"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    server = spawn_server()
    ag = subprocess.Popen(
        [PY, "-u", str(ROOT / "controlled" / "agent.py"),
         "--server", f"ws://127.0.0.1:{PORT}", "--room", "recon",
         "--token", "changeme-dev-token", "--test-pattern", "--fps", "10",
         "--stun", "none"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    try:
        async with aiohttp.ClientSession() as session:
            assert await wait_health(session), "server did not come up"
            ws1, pc1, dc1, f1 = await be_viewer(session, "recon")
            t0 = time.time()
            while len(f1) < 5 and time.time() - t0 < 20:
                await asyncio.sleep(0.2)
            check("pre-kill: viewer streaming", len(f1) >= 5, f"{len(f1)}")

            # ── kill the signaling server mid-session ──
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
            print("       (signaling server killed — agent should back off, "
                  "not exit)")
            await asyncio.sleep(1.0)
            check("agent process survived the signaling loss",
                  ag.poll() is None, f"rc={ag.poll()}")

            # ── restart the server on the SAME port ──
            server2 = spawn_server()
            assert await wait_health(session), "restarted server did not come up"
            print("       (server restarted — waiting for the agent to rejoin)")

            # new viewer joins the room; the agent must be back for the
            # answer to arrive. Backoff after the drop: ~1s x jitter.
            ws2 = pc2 = dc2 = None
            f2 = []
            t0 = time.time()
            while time.time() - t0 < 30:
                try:
                    ws2, pc2, dc2, f2 = await be_viewer(session, "recon")
                    break
                except Exception:  # noqa: BLE001 — agent not back yet
                    await asyncio.sleep(1.0)
            check("agent rejoined the room after the restart",
                  ws2 is not None)
            t0 = time.time()
            while len(f2) < 5 and time.time() - t0 < 20:
                await asyncio.sleep(0.2)
            check("second viewer streams from the rejoined agent",
                  len(f2) >= 5, f"{len(f2)}")

            alog_tail = None
            if pc2:
                await pc2.close()
                await ws2.close()
            if pc1:
                await pc1.close()
                await ws1.close()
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
            print("\n".join(alog.splitlines()[-12:]))


print("== reconnect e2e: signaling loss -> backoff -> rejoin ==")
asyncio.run(e2e())

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(0 if not FAIL else 1)
