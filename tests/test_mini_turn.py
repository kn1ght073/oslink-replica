#!/usr/bin/env python3
"""Mini-TURN data-plane tests (task #13 verification).

The audit's #1 testing trap: "an e2e test might succeed without using
TURN". These tests prove actual relay behaviour at the protocol level —
allocate (401/438 long-term-credential dance), refresh, permissions,
channel-bind, and data flowing BOTH ways through the relayed socket —
using the pure-Python tools/mini_turn.py server (no coturn, no root).

Three layers:
  1. raw STUN frames against the server (RFC 5766 behaviours, error codes)
  2. a real aioice TURN client (what aiortc uses internally) end-to-end
  3. credentials minted by the signaling server (coturn REST scheme)
     authenticating against mini-turn — the full welcome.ice_servers chain

Run:  python3 test_mini_turn.py [replica_root]
"""
import asyncio
import importlib.util
import sys
import time
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent.parent)
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "server"))

import mini_turn as mt                       # noqa: E402  (registers DATA attr)
from aioice import stun                      # noqa: E402

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  [{extra}]"))


class EchoProtocol(asyncio.DatagramProtocol):
    """UDP echo used as the 'peer' behind the relay."""

    def __init__(self):
        self.received = asyncio.Queue()
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.received.put_nowait((data, addr))

    def error_received(self, exc):
        pass


class RawTurnClient:
    """Raw-socket TURN client: demuxes responses / indications / ChannelData."""

    def __init__(self, server_addr):
        self.server_addr = server_addr
        self.responses = {}
        self.indications = asyncio.Queue()
        self.frames = asyncio.Queue()
        self.transport = None

    async def __aenter__(self):
        loop = asyncio.get_event_loop()
        self.transport, _ = await loop.create_datagram_endpoint(
            lambda: self, local_addr=("127.0.0.1", 0), remote_addr=self.server_addr)
        return self

    async def __aexit__(self, *exc):
        if self.transport:
            self.transport.close()

    def connection_made(self, transport):
        self.transport = transport

    def connection_lost(self, exc):
        pass

    def datagram_received(self, data, addr):
        if len(data) >= 4 and (data[0] & 0xC0) == 0x40:
            self.frames.put_nowait((data, addr))
            return
        try:
            msg = stun.parse_message(data)
        except ValueError:
            return
        if msg.message_class in (stun.Class.RESPONSE, stun.Class.ERROR):
            self.responses[msg.transaction_id] = (msg, data, addr)
        elif msg.message_class == stun.Class.INDICATION:
            self.indications.put_nowait((msg, addr))

    def error_received(self, exc):
        pass

    def send(self, data: bytes):
        self.transport.sendto(data)

    async def request(self, msg: stun.Message, key=None, timeout=2.0):
        if key is not None:
            msg.add_message_integrity(key)
        self.send(bytes(msg))
        deadline = time.time() + timeout
        while time.time() < deadline:
            entry = self.responses.get(msg.transaction_id)
            if entry is not None:
                del self.responses[msg.transaction_id]
                return entry
            await asyncio.sleep(0.01)
        raise TimeoutError(f"no response for {msg.message_method.name}")

    # ── high-level helpers ───────────────────────────────────────────────
    def allocate_req(self, username=None, password=None, nonce=None,
                     lifetime=600, transport=17, with_auth=True):
        req = stun.Message(message_method=stun.Method.ALLOCATE,
                           message_class=stun.Class.REQUEST)
        req.attributes["LIFETIME"] = lifetime
        req.attributes["REQUESTED-TRANSPORT"] = transport << 24
        if with_auth and username:
            req.attributes["USERNAME"] = username
            req.attributes["REALM"] = REALM
            req.attributes["NONCE"] = nonce
        return req

    async def allocate_dance(self, username, password, lifetime=600):
        """Full RFC 5389 dance: 401 -> authed retry. Returns (resp, raw, key)."""
        req = self.allocate_req(lifetime=lifetime, with_auth=False)
        resp, raw, _ = await self.request(req)
        if resp.attributes["ERROR-CODE"][0] != 401:
            return resp, raw, None
        nonce = resp.attributes["NONCE"]
        key = mt.integrity_key(username, REALM, password)
        req = self.allocate_req(username=username, nonce=nonce, lifetime=lifetime)
        resp, raw, _ = await self.request(req, key=key)
        return resp, raw, key


def error_code(resp):
    return resp.attributes.get("ERROR-CODE", (0, ""))[0]


# ── shared state ─────────────────────────────────────────────────────────
REALM = "mini-turn.test"
SECRET = "top-secret-coturn"
USER, PASSWD = "alice", "secret123"
SERVER_A_PORT = SERVER_B_PORT = ECHO_PORT = None
ECHO = None


async def start_servers():
    global SERVER_A_PORT, SERVER_B_PORT, ECHO_PORT, ECHO
    loop = asyncio.get_event_loop()
    ECHO = EchoProtocol()
    _, _ = await loop.create_datagram_endpoint(
        lambda: EchoShim(ECHO), local_addr=("127.0.0.1", 0))
    ECHO_PORT = ECHO.transport.get_extra_info("sockname")[1]

    a = mt.MiniTurnServer(listen_ip="127.0.0.1", port=0, realm=REALM,
                          users={USER: PASSWD}, external_ip="127.0.0.1",
                          reap_interval=0.5)
    await a.start()
    SERVER_A_PORT = a.port
    b = mt.MiniTurnServer(listen_ip="127.0.0.1", port=0, realm=REALM,
                          static_auth_secret=SECRET, external_ip="127.0.0.1",
                          relay_port_range=(50000, 50100), reap_interval=0.5)
    await b.start()
    SERVER_B_PORT = b.port
    return a, b


class EchoShim(asyncio.DatagramProtocol):
    """Lets one pre-created protocol serve an endpoint created later."""

    def __init__(self, target):
        self.target = target

    def connection_made(self, transport):
        self.target.transport = transport
        self.target.connection_made(transport)

    def datagram_received(self, data, addr):
        self.target.datagram_received(data, addr)


async def main():
    server_a, server_b = await start_servers()
    print(f"echo :{ECHO_PORT}  server-a :{SERVER_A_PORT} (users)  "
          f"server-b :{SERVER_B_PORT} (rest-secret)")

    try:
        # ══ 1. raw protocol: auth flow ════════════════════════════════════
        async with RawTurnClient(("127.0.0.1", SERVER_A_PORT)) as c:
            req = c.allocate_req(with_auth=False)
            resp, _, _ = await c.request(req)
            check("allocate without auth -> 401", error_code(resp) == 401,
                  str(resp.attributes))
            check("401 carries REALM + NONCE",
                  "REALM" in resp.attributes and "NONCE" in resp.attributes)

            # wrong password -> 401 again (integrity mismatch)
            nonce = resp.attributes["NONCE"]
            bad_key = mt.integrity_key(USER, REALM, "wrong-password")
            resp, _, _ = await c.request(
                c.allocate_req(username=USER, nonce=nonce), key=bad_key)
            check("allocate with wrong password -> 401", error_code(resp) == 401)

            # bogus realm -> 401
            req = c.allocate_req(username=USER, nonce=nonce)
            req.attributes["REALM"] = "wrong-realm"
            resp, _, _ = await c.request(req, key=mt.integrity_key(USER, "wrong-realm", PASSWD))
            check("allocate with wrong realm -> 401", error_code(resp) == 401)

            # stale nonce -> 438 with a fresh one, then success on retry
            resp, _, _ = await c.request(
                c.allocate_req(username=USER, nonce=b"stale-nonce"),
                key=mt.integrity_key(USER, REALM, PASSWD))
            check("stale nonce -> 438", error_code(resp) == 438)
            fresh = resp.attributes.get("NONCE")
            check("438 carries a fresh NONCE", bool(fresh) and fresh != b"stale-nonce")

            # unknown user (classic credential mode) -> 401
            resp, _, _ = await c.request(
                c.allocate_req(username="nobody", nonce=fresh),
                key=mt.integrity_key("nobody", REALM, "whatever"))
            check("unknown user -> 401", error_code(resp) == 401)
            key = mt.integrity_key(USER, REALM, PASSWD)
            resp, raw, _ = await c.request(
                c.allocate_req(username=USER, nonce=fresh), key=key)
            check("retry after 438 -> success", resp.message_class == stun.Class.RESPONSE,
                  str(resp.attributes.get("ERROR-CODE")))

            # success response contents
            relayed = resp.attributes.get("XOR-RELAYED-ADDRESS")
            lifetime = resp.attributes.get("LIFETIME")
            mapped = resp.attributes.get("XOR-MAPPED-ADDRESS")
            check("allocate success: relayed address present",
                  relayed is not None and relayed[1] != SERVER_A_PORT, str(relayed))
            check("allocate success: lifetime echoed", lifetime == 600, str(lifetime))
            check("allocate success: XOR-MAPPED-ADDRESS = client addr",
                  mapped == c.transport.get_extra_info("sockname"), str(mapped))
            try:
                stun.parse_message(raw, key)
                check("response MESSAGE-INTEGRITY verifies with the same key", True)
            except ValueError:
                check("response MESSAGE-INTEGRITY verifies with the same key", False)

            # re-allocate on the same 5-tuple -> 437
            resp, _, _ = await c.request(
                c.allocate_req(username=USER, nonce=fresh),
                key=mt.integrity_key(USER, REALM, PASSWD))
            check("second allocate on same 5-tuple -> 437", error_code(resp) == 437)

            # RFC 5389 retransmission: identical request bytes (same txid)
            # must replay the ORIGINAL response, not reprocess (which would
            # turn a retransmitted successful ALLOCATE into a bogus 437).
            # Client still owns the allocation above -> delete it first so
            # a fresh ALLOCATE can succeed.
            rm = stun.Message(message_method=stun.Method.REFRESH,
                              message_class=stun.Class.REQUEST)
            rm.attributes["LIFETIME"] = 0
            rm.attributes["USERNAME"] = USER
            rm.attributes["REALM"] = REALM
            rm.attributes["NONCE"] = fresh
            await c.request(rm, key=key)
            req1 = c.allocate_req(username=USER, nonce=fresh, lifetime=600)
            resp_ok, _, _ = await c.request(req1, key=key)
            check("re-allocate after delete succeeds",
                  resp_ok.message_class == stun.Class.RESPONSE,
                  str(resp_ok.attributes.get("ERROR-CODE")))
            c.send(bytes(req1))                     # identical bytes again
            deadline = time.time() + 2
            while time.time() < deadline and req1.transaction_id not in c.responses:
                await asyncio.sleep(0.01)
            replay = c.responses.pop(req1.transaction_id, (None, None, None))[0]
            check("retransmitted ALLOCATE replays original success",
                  replay is not None and
                  replay.message_class == stun.Class.RESPONSE and
                  replay.attributes["XOR-RELAYED-ADDRESS"] ==
                  resp_ok.attributes["XOR-RELAYED-ADDRESS"],
                  str(replay.attributes.get("ERROR-CODE") if replay else "no reply"))

            # unsupported transport -> 442  (fresh client, no allocation)
        async with RawTurnClient(("127.0.0.1", SERVER_A_PORT)) as c:
            req = c.allocate_req(with_auth=False)
            resp, _, _ = await c.request(req)
            nonce = resp.attributes["NONCE"]
            key = mt.integrity_key(USER, REALM, PASSWD)
            resp, _, _ = await c.request(
                c.allocate_req(username=USER, nonce=nonce, transport=6), key=key)
            check("allocate TCP transport -> 442", error_code(resp) == 442)

            # ── 2. permissions + Send/Data indications ────────────────────
            resp, _, key = await c.allocate_dance(USER, PASSWD)
            check("allocate dance succeeds", resp.message_class == stun.Class.RESPONSE)
            relayed = resp.attributes["XOR-RELAYED-ADDRESS"]
            nonce = resp.attributes.get("NONCE") or nonce

            peer = ("127.0.0.1", ECHO_PORT)

            def authed(method, attrs):
                m = stun.Message(message_method=method, message_class=stun.Class.REQUEST)
                m.attributes["USERNAME"] = USER
                m.attributes["REALM"] = REALM
                m.attributes["NONCE"] = nonce
                m.attributes.update(attrs)
                return m

            # send BEFORE permission: must be dropped
            ind = stun.Message(message_method=stun.Method.SEND,
                               message_class=stun.Class.INDICATION)
            ind.attributes["XOR-PEER-ADDRESS"] = peer
            ind.attributes["DATA"] = b"too-early"
            c.send(bytes(ind))
            await asyncio.sleep(0.4)
            check("send indication without permission is dropped",
                  ECHO.received.empty())

            # create permission, then send -> echo receives -> Data indication back
            resp, _, _ = await c.request(
                authed(stun.Method.CREATE_PERMISSION,
                       {"XOR-PEER-ADDRESS": peer}), key=key)
            check("create-permission succeeds", resp.message_class == stun.Class.RESPONSE,
                  str(resp.attributes.get("ERROR-CODE")))
            ind = stun.Message(message_method=stun.Method.SEND,
                               message_class=stun.Class.INDICATION)
            ind.attributes["XOR-PEER-ADDRESS"] = peer
            ind.attributes["DATA"] = b"ping-via-data-indication"
            c.send(bytes(ind))
            echoed = await asyncio.wait_for(ECHO.received.get(), 2)
            check("relay forwards permitted send to peer",
                  echoed == (b"ping-via-data-indication",
                             ("127.0.0.1", relayed[1])),
                  str(echoed))
            # echo server replies to the relayed address -> Data indication
            ECHO.transport.sendto(b"pong-via-data-indication", relayed)
            msg, _ = await asyncio.wait_for(c.indications.get(), 2)
            check("peer reply arrives as Data indication",
                  msg.message_method == stun.Method.DATA and
                  msg.attributes.get("DATA") == b"pong-via-data-indication",
                  str(msg.attributes))
            check("Data indication carries XOR-PEER-ADDRESS",
                  msg.attributes.get("XOR-PEER-ADDRESS") == peer,
                  str(msg.attributes.get("XOR-PEER-ADDRESS")))

            # ── 3. channel-bind + ChannelData both ways ───────────────────
            resp, _, _ = await c.request(
                authed(stun.Method.CHANNEL_BIND,
                       {"CHANNEL-NUMBER": 0x4000, "XOR-PEER-ADDRESS": peer}),
                key=key)
            check("channel-bind succeeds", resp.message_class == stun.Class.RESPONSE,
                  str(resp.attributes.get("ERROR-CODE")))
            frame = (0x4000).to_bytes(2, "big") + len(b"chan-ping").to_bytes(2, "big") + b"chan-ping"
            c.send(frame)
            echoed = await asyncio.wait_for(ECHO.received.get(), 2)
            check("ChannelData client->peer forwarded",
                  echoed[0] == b"chan-ping", str(echoed))
            ECHO.transport.sendto(b"chan-pong", relayed)
            fdata, _ = await asyncio.wait_for(c.frames.get(), 2)
            ch, ln = int.from_bytes(fdata[0:2], "big"), int.from_bytes(fdata[2:4], "big")
            check("peer reply arrives as ChannelData frame",
                  ch == 0x4000 and fdata[4:4 + ln] == b"chan-pong",
                  f"ch=0x{ch:04x} payload={fdata[4:4+ln]!r}")

            # out-of-range channel -> 400
            resp, _, _ = await c.request(
                authed(stun.Method.CHANNEL_BIND,
                       {"CHANNEL-NUMBER": 0x3000, "XOR-PEER-ADDRESS": peer}),
                key=key)
            check("channel-bind 0x3000 -> 400", error_code(resp) == 400)

            # RFC 5766 §11.2: rebinding a channel to a DIFFERENT peer -> 400
            other = ("127.0.0.1", ECHO_PORT + 1)
            resp, _, _ = await c.request(
                authed(stun.Method.CHANNEL_BIND,
                       {"CHANNEL-NUMBER": 0x4000, "XOR-PEER-ADDRESS": other}),
                key=key)
            check("channel rebind to different peer -> 400",
                  error_code(resp) == 400, str(resp.attributes.get("ERROR-CODE")))
            # same-peer rebind (refresh) still works
            resp, _, _ = await c.request(
                authed(stun.Method.CHANNEL_BIND,
                       {"CHANNEL-NUMBER": 0x4000, "XOR-PEER-ADDRESS": peer}),
                key=key)
            check("same-peer channel rebind refreshes ok",
                  resp.message_class == stun.Class.RESPONSE)

            # ── 4. refresh / delete ───────────────────────────────────────
            resp, _, _ = await c.request(
                authed(stun.Method.REFRESH, {"LIFETIME": 300}), key=key)
            check("refresh extends lifetime",
                  resp.attributes.get("LIFETIME") == 300,
                  str(resp.attributes.get("LIFETIME")))
            resp, _, _ = await c.request(
                authed(stun.Method.REFRESH, {"LIFETIME": 0}), key=key)
            check("refresh 0 deletes allocation",
                  resp.attributes.get("LIFETIME") == 0)
            resp, _, _ = await c.request(
                authed(stun.Method.CREATE_PERMISSION,
                       {"XOR-PEER-ADDRESS": peer}), key=key)
            check("request after delete -> 437", error_code(resp) == 437)

            # ── 5. BINDING still answers (STUN sanity) ────────────────────
            req = stun.Message(message_method=stun.Method.BINDING,
                               message_class=stun.Class.REQUEST)
            resp, _, _ = await c.request(req)
            check("binding -> XOR-MAPPED-ADDRESS",
                  resp.attributes.get("XOR-MAPPED-ADDRESS") ==
                  c.transport.get_extra_info("sockname"))

            # ── 6. allocation expiry (lifetime=1, reaper 0.5s) ────────────
            resp, _, key = await c.allocate_dance(USER, PASSWD, lifetime=1)
            check("short lifetime granted", resp.attributes.get("LIFETIME") == 1)
            await asyncio.sleep(1.6)
            resp, _, _ = await c.request(
                authed(stun.Method.CREATE_PERMISSION,
                       {"XOR-PEER-ADDRESS": peer}), key=key)
            check("expired allocation is reaped (437 on next request)",
                  error_code(resp) == 437)

        # ══ 7. relay-port-range + concurrent distinct allocations ═════════
        async with RawTurnClient(("127.0.0.1", SERVER_B_PORT)) as c1, \
                RawTurnClient(("127.0.0.1", SERVER_B_PORT)) as c2:
            u1 = f"{int(time.time()) + 600}:c1"
            p1 = mt.rest_password(SECRET, u1)
            resp1, _, k1 = await c1.allocate_dance(u1, p1)
            check("rest-secret server: allocate ok", resp1.message_class == stun.Class.RESPONSE,
                  str(resp1.attributes.get("ERROR-CODE")))
            r1 = resp1.attributes["XOR-RELAYED-ADDRESS"]
            check("relayed port inside configured range", 50000 <= r1[1] <= 50100, str(r1))

            u2 = f"{int(time.time()) + 600}:c2"
            p2 = mt.rest_password(SECRET, u2)
            resp2, _, _ = await c2.allocate_dance(u2, p2)
            r2 = resp2.attributes["XOR-RELAYED-ADDRESS"]
            check("second client gets a distinct relayed port", r1[1] != r2[1],
                  f"{r1} vs {r2}")

            # expired REST username -> 401
            req = c1.allocate_req(with_auth=False)
            resp, _, _ = await c1.request(req)
            nonce = resp.attributes["NONCE"]
            u3 = "1000000000:expired"
            resp, _, _ = await c1.request(
                c1.allocate_req(username=u3, nonce=nonce),
                key=mt.integrity_key(u3, REALM, mt.rest_password(SECRET, u3)))
            check("expired coturn REST username -> 401", error_code(resp) == 401)

        # ══ 8. signaling-server credentials authenticate end-to-end ═══════
        import signaling_server as sig
        sig.TURN_URLS = [f"turn:127.0.0.1:{SERVER_B_PORT}?transport=udp"]
        sig.TURN_SECRET = SECRET
        sig.TURN_TTL = 600
        entry = sig.turn_ice_servers("viewer-glue")[0]
        async with RawTurnClient(("127.0.0.1", SERVER_B_PORT)) as c:
            resp, _, key = await c.allocate_dance(entry["username"],
                                                  entry["credential"])
            check("welcome.ice_servers credentials allocate on mini-turn",
                  resp.message_class == stun.Class.RESPONSE,
                  str(resp.attributes.get("ERROR-CODE")))
            relayed = resp.attributes["XOR-RELAYED-ADDRESS"]

            # aioice client (what aiortc uses) through the same creds
            from aioice.turn import create_turn_endpoint
            echo_proto = EchoProtocol()
            transport, proto = await create_turn_endpoint(
                lambda: echo_proto,
                server_addr=("127.0.0.1", SERVER_B_PORT),
                username=entry["username"], password=entry["credential"],
                lifetime=600)
            aio_relayed = transport.get_extra_info("sockname")
            check("aioice client: allocation via signaling creds",
                  aio_relayed is not None and aio_relayed[1] != SERVER_B_PORT,
                  str(aio_relayed))
            transport.sendto(b"aioice-through-relay", ("127.0.0.1", ECHO_PORT))
            got = await asyncio.wait_for(ECHO.received.get(), 3)
            check("aioice client: ChannelData reaches peer through relay",
                  got[0] == b"aioice-through-relay", str(got))
            ECHO.transport.sendto(b"echo-back", aio_relayed)
            back = await asyncio.wait_for(echo_proto.received.get(), 3)
            check("aioice client: relayed reply received",
                  back[0] == b"echo-back" and
                  back[1] == ("127.0.0.1", ECHO_PORT), str(back))
            transport.close()
    finally:
        await server_a.stop()
        await server_b.stop()

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    sys.exit(1 if FAIL else 0)


asyncio.run(main())
