#!/usr/bin/env python3
"""Unit tests for signaling_server.py (aiohttp edition).

Run:  python3 test_signaling.py [path-to-server-dir]
Covers: HTTP page serving, health, auth, join/welcome/peer events,
pid-based unicast routing, broadcast, agent uniqueness, room cleanup.
"""
import asyncio
import importlib.util
import json
import sys
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

SERVER = Path(sys.argv[1] if len(sys.argv) > 1 else
              Path(__file__).parent.parent / "server") / "signaling_server.py"

spec = importlib.util.spec_from_file_location("sig", SERVER)
sig = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sig)

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  [{extra}]"))


async def recv(ws):
    msg = await ws.receive()
    assert msg.type == msg.type.TEXT, f"unexpected ws frame {msg}"
    return json.loads(msg.data)


async def main():
    client = TestClient(TestServer(sig.build_app()))
    await client.start_server()
    try:
        # 1. the controller page is served on the same port as signaling
        r = await client.get("/")
        body = await r.text()
        check("GET / serves the web controller",
              r.status == 200 and "OSLink" in body
              and r.headers.get("Content-Type", "").startswith("text/html"),
              f"status={r.status}")

        # 2. health endpoint
        r = await client.get("/api/health")
        j = await r.json()
        check("GET /api/health", r.status == 200 and j.get("ok") is True)

        # 3. bad token rejected
        ws = await client.ws_connect("/")
        await ws.send_json({"op": "join", "role": "viewer",
                            "room": "t1", "token": "WRONG"})
        m = await recv(ws)
        check("join with bad token rejected",
              m.get("op") == "error" and m.get("why") == "bad token", str(m))

        # 4. good join -> welcome with own pid
        await ws.send_json({"op": "join", "role": "viewer",
                            "room": "t1", "token": sig.AUTH_TOKEN})
        m = await recv(ws)
        check("viewer welcome carries pid",
              m.get("op") == "welcome" and m.get("pid", "").startswith("viewer"),
              str(m))
        check("welcome peers list is structured",
              m.get("peers") == [{"pid": m["pid"], "role": "viewer"}], str(m))

        # 5. agent joins; viewer is notified with the agent's pid
        ws2 = await client.ws_connect("/")
        await ws2.send_json({"op": "join", "role": "agent",
                             "room": "t1", "token": sig.AUTH_TOKEN})
        m2 = await recv(ws2)
        check("agent welcome lists the viewer",
              any(p["role"] == "viewer" for p in m2.get("peers", [])), str(m2))
        m = await recv(ws)
        check("viewer notified of agent + pid",
              m.get("op") == "peer_joined" and m.get("role") == "agent"
              and m.get("pid", "").startswith("agent"), str(m))
        agent_pid = m["pid"]

        # 6. unicast sdp: viewer -> agent, stamped with sender pid
        await ws.send_json({"op": "sdp", "to": agent_pid,
                            "sdp": {"type": "offer", "sdp": "v=0 fake"}})
        m = await recv(ws2)
        check("unicast sdp reaches agent, stamped with sender pid/role",
              m.get("op") == "sdp" and m.get("pid", "").startswith("viewer")
              and m.get("from") == "viewer"
              and m["sdp"] == {"type": "offer", "sdp": "v=0 fake"}, str(m))
        viewer_pid = m["pid"]

        # 7. unicast answer back
        await ws2.send_json({"op": "sdp", "to": viewer_pid,
                             "sdp": {"type": "answer", "sdp": "v=0 fake"}})
        m = await recv(ws)
        check("unicast answer reaches viewer",
              m.get("op") == "sdp" and m.get("sdp", {}).get("type") == "answer",
              str(m))

        # 8. third viewer joins; sees neither the unicast traffic above...
        ws3 = await client.ws_connect("/")
        await ws3.send_json({"op": "join", "role": "viewer",
                             "room": "t1", "token": sig.AUTH_TOKEN})
        await recv(ws3)                      # its own welcome
        # drain the peer_joined(viewer3) broadcasts queued for ws/ws2
        await recv(ws); await recv(ws2)

        await ws.send_json({"op": "ice", "to": agent_pid,
                            "candidate": {"candidate": "x"}})
        m = await recv(ws2)
        check("unicast ice reaches agent", m.get("op") == "ice", str(m))
        got_extra = False
        try:
            await asyncio.wait_for(ws3.receive(), 0.5)
            got_extra = True
        except asyncio.TimeoutError:
            pass
        check("unicast invisible to third viewer", not got_extra)

        # 9. broadcast (no "to") reaches everyone
        await ws2.send_json({"op": "ice", "candidate": {"candidate": "b"}})
        m = json.loads((await asyncio.wait_for(ws.receive(), 1)).data)
        m3 = json.loads((await asyncio.wait_for(ws3.receive(), 1)).data)
        check("broadcast ice reaches all viewers",
              m.get("op") == "ice" and m3.get("op") == "ice")

        # 10. agent leaves -> peer_left
        await ws2.close()
        m = await recv(ws)
        check("peer_left on agent close",
              m.get("op") == "peer_left" and m.get("role") == "agent", str(m))

        # 11. a new agent may join after the old one left
        ws4 = await client.ws_connect("/")
        await ws4.send_json({"op": "join", "role": "agent",
                             "room": "t1", "token": sig.AUTH_TOKEN})
        m4 = await recv(ws4)
        check("new agent can join after old left", m4.get("op") == "welcome")

        # 12. duplicate agent rejected
        ws5 = await client.ws_connect("/")
        await ws5.send_json({"op": "join", "role": "agent",
                             "room": "t1", "token": sig.AUTH_TOKEN})
        m5 = await recv(ws5)
        check("duplicate agent rejected",
              m5.get("op") == "error" and m5.get("why") == "agent already present")

        for w in (ws, ws3, ws4, ws5):
            await w.close()
    finally:
        await client.close()

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    sys.exit(1 if FAIL else 0)


asyncio.run(main())
