#!/usr/bin/env python3
"""End-to-end TLS test: https/wss signaling with a pinned self-signed cert.

Run:  python3 test_tls.py [replica_root]

Generates a throwaway self-signed certificate (openssl), then runs the real
stack with encryption on the signaling port:
  * server : signaling_server.py --tls-cert cert.pem --tls-key key.pem
  * agent  : agent.py --server wss://... --tls-ca cert.pem (self-signed pinning)
  * viewer : this script, aiohttp wss + aiortc viewer (browser-equivalent)

Checks the security properties too: the default (unpinned) client must be
REFUSED. Media itself is DTLS-encrypted by WebRTC regardless of the
signaling scheme — this test proves the *signaling* plane is properly on TLS.
"""
import asyncio
import json
import socket
import ssl
import subprocess
import sys
import tempfile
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


def wait_port_open(port, timeout=15):
    t0 = time.time()
    while time.time() - t0 < timeout:
        s = socket.socket()
        s.settimeout(0.3)
        try:
            s.connect(("127.0.0.1", port))
            s.close()
            return True
        except OSError:
            pass
        finally:
            s.close()
        time.sleep(0.2)
    return False


async def main():
    global aiohttp
    import aiohttp
    from aiortc import (RTCConfiguration, RTCPeerConnection,
                        RTCSessionDescription)

    # ── 0. throwaway self-signed cert (SAN: localhost + 127.0.0.1) ─────
    tmp = Path(tempfile.mkdtemp(prefix="oslink-tls-"))
    cert, key = tmp / "cert.pem", tmp / "key.pem"
    gen = subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-days", "2", "-subj", "/CN=localhost",
         "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
         "-keyout", str(key), "-out", str(cert)],
        capture_output=True, text=True)
    check("self-signed cert generated (openssl)", gen.returncode == 0
          and cert.exists() and key.exists(), gen.stderr[-200:])

    pinned = ssl.create_default_context(cafile=str(cert))  # trust exactly it

    server = subprocess.Popen(
        [PY, "-u", str(ROOT / "server" / "signaling_server.py"), str(PORT),
         "--host", "127.0.0.1", "--tls-cert", str(cert), "--tls-key", str(key)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    agent = subprocess.Popen(
        [PY, "-u", str(ROOT / "controlled" / "agent.py"),
         "--server", f"wss://127.0.0.1:{PORT}", "--room", "tls",
         "--token", "changeme-dev-token", "--test-pattern", "--fps", "10",
         "--stun", "none", "--tls-ca", str(cert)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    ok = False
    try:
        assert wait_port_open(PORT), "TLS server did not come up"

        # ── 1. control plane over https ───────────────────────────────
        async with aiohttp.ClientSession() as session:
            async with session.get(f"https://127.0.0.1:{PORT}/api/health",
                                  ssl=pinned,
                                  timeout=aiohttp.ClientTimeout(total=5)) as r:
                j = await r.json()
            check("https /api/health with pinned cert",
                  r.status == 200 and j.get("ok") is True)

            refused = False
            try:
                async with session.get(
                        f"https://127.0.0.1:{PORT}/api/health",
                        timeout=aiohttp.ClientTimeout(total=5)) as r:
                    await r.read()          # default ctx: untrusted -> fail
            except Exception:  # noqa: BLE001
                refused = True
            check("unpinned (default) client refused — TLS actually enforced",
                  refused)

            async with session.get(f"https://127.0.0.1:{PORT}/", ssl=pinned,
                                  timeout=aiohttp.ClientTimeout(total=5)) as r:
                html = await r.text()
            check("web controller served over https",
                  r.status == 200 and "OSLink" in html)

        # ── 2. signaling over wss (agent already joined with --tls-ca) ─
        connector = aiohttp.TCPConnector(ssl=pinned)
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.ws_connect(f"wss://127.0.0.1:{PORT}/") as ws:
                await ws.send_json({"op": "join", "role": "viewer",
                                    "room": "tls",
                                    "token": "changeme-dev-token"})
                agent_pid = None
                while agent_pid is None:
                    msg = await asyncio.wait_for(ws.receive_json(), 30)
                    if msg.get("op") == "welcome":
                        agent_pid = next(
                            (p["pid"] for p in msg.get("peers", [])
                             if p["role"] == "agent"), None)
                    elif msg.get("op") == "peer_joined" and \
                            msg.get("role") == "agent":
                        agent_pid = msg["pid"]
                check("agent joined over wss with --tls-ca pinning",
                      agent_pid and agent_pid.startswith("agent"))

                # bad token still rejected over TLS
                async with session.ws_connect(
                        f"wss://127.0.0.1:{PORT}/") as ws2:
                    await ws2.send_json({"op": "join", "role": "viewer",
                                         "room": "tls", "token": "WRONG"})
                    m = await asyncio.wait_for(ws2.receive_json(), 5)
                    check("bad token rejected over wss",
                          m.get("op") == "error" and
                          m.get("why") == "bad token", str(m))

                # ── 3. full WebRTC flow, browser-equivalent ────────────
                pc = RTCPeerConnection(
                    configuration=RTCConfiguration(iceServers=[]))
                pc.addTransceiver("video", direction="recvonly")
                dc = pc.createDataChannel("control", ordered=True)
                frames, metas = [], []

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

                offer = await pc.createOffer()
                await pc.setLocalDescription(offer)
                await ws.send_json({"op": "sdp", "to": agent_pid,
                                    "sdp": {"type": offer.type,
                                            "sdp": pc.localDescription.sdp}})
                answer = None
                for _ in range(200):
                    msg = await asyncio.wait_for(ws.receive_json(), 5)
                    if msg.get("op") == "sdp" and \
                            msg.get("sdp", {}).get("type") == "answer":
                        answer = msg["sdp"]
                        break
                assert answer, "no answer from agent over wss"
                await pc.setRemoteDescription(
                    RTCSessionDescription(answer["sdp"], answer["type"]))
                check("offer answered over wss signaling", True)

                t0 = time.time()
                while len(frames) < 10 and time.time() - t0 < 40:
                    await asyncio.sleep(0.5)
                check(f"video frames decoded via wss-signaled session "
                      f"({len(frames)} >= 10)", len(frames) >= 10)
                t0 = time.time()
                while not metas and time.time() - t0 < 5:
                    await asyncio.sleep(0.1)
                check("screen_meta over the datachannel (DTLS media plane)",
                      bool(metas) and metas[0].get("w") == 1280,
                      str(metas[:1]))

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
        if not ok:
            print("---- agent log tail ----")
            print("\n".join(alog.splitlines()[-15:]))
        slog = server.stdout.read() if server.stdout else ""
        if not ok and slog.strip():
            print("---- server log tail ----")
            print("\n".join(slog.splitlines()[-10:]))

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    sys.exit(0 if ok else 1)


asyncio.run(main())
