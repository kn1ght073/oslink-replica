#!/usr/bin/env python3
"""TURN plumbing tests: server-side credential generation + client-side
ICE-server merge logic. No real coturn needed — the crypto and merge
rules are pure functions, verified against the coturn REST-auth spec.

Run:  python3 test_turn.py [replica_root]
"""
import asyncio
import base64
import hashlib
import hmac as hmac_mod
import importlib.util
import json
import sys
import time
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent.parent)

from aiohttp.test_utils import TestClient, TestServer

# ── load the signaling server module ────────────────────────────────────
spec = importlib.util.spec_from_file_location(
    "sig", ROOT / "server" / "signaling_server.py")
sig = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sig)

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  [{extra}]"))


async def recv(ws):
    msg = await ws.receive()
    return json.loads(msg.data)


def coturn_expected(secret: str, username: str) -> str:
    return base64.b64encode(
        hmac_mod.new(secret.encode(), username.encode(),
                     hashlib.sha1).digest()).decode()


async def main():
    # ── 1. credential generation (pure function) ────────────────────────
    sig.TURN_URLS = ["turn:turn.example.com:3478?transport=udp",
                     "turn:turn.example.com:3478?transport=tcp"]
    sig.TURN_SECRET = "top-secret-coturn"
    sig.TURN_TTL = 1800

    fixed_now = 1_700_000_000.0
    ice = sig.turn_ice_servers("viewer-abc123", now=fixed_now)
    check("turn urls announced", len(ice) == 1 and
          ice[0]["urls"][0].startswith("turn:") and len(ice[0]["urls"]) == 2,
          str(ice))
    expected_user = f"{int(fixed_now) + 1800}:viewer-abc123"
    check("coturn REST username = expiry:pid",
          ice[0]["username"] == expected_user, ice[0].get("username", ""))
    check("coturn REST credential = base64(hmac-sha1(secret, username))",
          ice[0]["credential"] == coturn_expected("top-secret-coturn",
                                                  expected_user))
    check("ttl surfaced", ice[0].get("ttl") == 1800)

    # expiry moves with `now`
    later = sig.turn_ice_servers("viewer-abc123", now=fixed_now + 100)
    check("credentials are per-session (expiry-derived)",
          later[0]["username"] != ice[0]["username"])

    # stun-only: no secret -> urls announced without credentials
    sig.TURN_SECRET = ""
    ice2 = sig.turn_ice_servers("viewer-x", now=fixed_now)
    check("no secret -> credential-free announcement",
          "username" not in ice2[0] and "credential" not in ice2[0])

    sig.TURN_URLS = []
    check("no TURN configured -> empty list",
          sig.turn_ice_servers("viewer-x") == [])

    # ── 2. welcome carries ice_servers over a real websocket ────────────
    sig.TURN_URLS = ["turn:turn.example.com:3478?transport=udp"]
    sig.TURN_SECRET = "top-secret-coturn"
    client = TestClient(TestServer(sig.build_app()))
    await client.start_server()
    try:
        ws = await client.ws_connect("/")
        await ws.send_json({"op": "join", "role": "viewer",
                            "room": "tt", "token": sig.AUTH_TOKEN})
        m = await recv(ws)
        e = (m.get("ice_servers") or [{}])[0]
        ok = (m.get("op") == "welcome" and
              e.get("urls") == ["turn:turn.example.com:3478?transport=udp"] and
              e.get("credential") ==
              coturn_expected("top-secret-coturn", e.get("username", "")) and
              int(e.get("username", "0").split(":")[0]) > time.time())
        check("welcome.ice_servers present + valid coturn cred", ok, str(m))
        await ws.close()

        # server without TURN -> welcome has no ice_servers key
        sig.TURN_URLS = []
        ws = await client.ws_connect("/")
        await ws.send_json({"op": "join", "role": "viewer",
                            "room": "tt2", "token": sig.AUTH_TOKEN})
        m = await recv(ws)
        check("welcome omits ice_servers when TURN not configured",
              m.get("op") == "welcome" and "ice_servers" not in m)
        await ws.close()
    finally:
        await client.close()

    # ── 3. agent-side: parse + merge (import agent module) ──────────────
    sys.path.insert(0, str(ROOT / "controlled"))
    import agent as ag

    e = ag.parse_ice_server("turn:user:pw@turn.example.com:3478")
    check("inline turn credentials parsed",
          e["urls"] == ["turn:turn.example.com:3478"] and
          e["username"] == "user" and e["credential"] == "pw", str(e))
    e = ag.parse_ice_server("turn:turn.example.com:3478",
                            user="u2", pwd="p2")
    check("separate turn user/pass parsed",
          e["username"] == "u2" and e["credential"] == "p2", str(e))
    e = ag.parse_ice_server("stun:stun.example.com:19302")
    check("stun entry has no creds",
          e["urls"] == ["stun:stun.example.com:19302"] and
          "username" not in e, str(e))
    try:
        ag.parse_ice_server("http://nope")
        check("bogus scheme rejected", False)
    except ValueError:
        check("bogus scheme rejected", True)

    class A:  # minimal args namespace
        ice_server = ["turn:local:lp@turn.local:3478"]
        stun = ["stun:stun.local:19302"]
        turn_user = None
        turn_pass = None

    remote = [{"urls": ["turn:turn.local:3478"], "username": "ignored"},  # dup of local
              {"urls": ["turn:server.example.com:3478?transport=udp"],
               "username": "1700000000:v-1", "credential": "hmacb64"}]
    servers = ag.ice_servers_ice(A, remote=remote)
    urls = [s.urls for s in servers]
    check("agent merges: local first, remote fills gaps, dedup by urls",
          urls == [["turn:turn.local:3478"], ["stun:stun.local:19302"],
                   ["turn:server.example.com:3478?transport=udp"]], str(urls))
    local_srv = servers[0]
    check("local inline TURN creds kept in the merge",
          local_srv.username == "local" and local_srv.credential == "lp",
          f"{local_srv.username}/{local_srv.credential}")
    turn_srv = next(s for s in servers
                    if s.urls == ["turn:server.example.com:3478?transport=udp"])
    check("remote TURN credentials survive the merge",
          turn_srv.username == "1700000000:v-1" and
          turn_srv.credential == "hmacb64")

    class B:
        ice_server = None
        stun = None
        turn_user = None
        turn_pass = None

    servers = ag.ice_servers_ice(B, remote=None)
    check("fallback: public STUN when nothing configured",
          len(servers) == 1 and
          servers[0].urls == ["stun:stun.l.google.com:19302"], str(servers))

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    sys.exit(1 if FAIL else 0)


asyncio.run(main())
