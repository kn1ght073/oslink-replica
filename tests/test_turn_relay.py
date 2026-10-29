#!/usr/bin/env python3
"""TURN relay data-plane tests — against tools/mini-turn (RFC 5766 subset).

test_turn.py verifies the *plumbing* (credential generation, merge rules).
This file proves the relay actually relays, using three escalating layers:

  1. raw STUN protocol conformance (401 challenge / integrity / allocate /
     permissions / channels / refresh / retransmission cache)
  2. the real aioice TURN client (the code aiortc uses under the hood)
  3. a full ICE session forced through the relay (TransportPolicy.RELAY),
     plus an aiortc RTCPeerConnection gathering a relay candidate

Run:  python3 test_turn_relay.py [replica_root]
"""
import asyncio
import base64
import hashlib
import hmac as hmac_mod
import importlib.util
import struct
import sys
import time
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent.parent)

sys.path.insert(0, str(ROOT / "tools" / "mini-turn"))
from turn_server import TurnServer, make_integrity_key  # noqa: E402

from aioice import stun, TransportPolicy  # noqa: E402
from aioice.turn import create_turn_endpoint  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  [{extra}]"))


# ── layer 1 helpers: a minimal raw STUN client ─────────────────────────────


class RawClient(asyncio.DatagramProtocol):
    """Speaks just enough STUN to drive the server by hand."""

    def __init__(self, server_addr):
        self.server_addr = server_addr
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.queue.put_nowait(data)

    def send(self, msg: stun.Message, raw: bytes = None):
        self.transport.sendto(raw if raw is not None else bytes(msg))

    async def recv(self, timeout=2.0) -> stun.Message:
        data = await asyncio.wait_for(self.queue.get(), timeout)
        return stun.parse_message(data)

    async def recv_raw(self, timeout=2.0) -> bytes:
        return await asyncio.wait_for(self.queue.get(), timeout)

    async def request(self, msg: stun.Message, timeout=2.0) -> stun.Message:
        for attempt in range(3):
            self.transport.sendto(bytes(msg))
            try:
                self.last_raw = await self.recv_raw(timeout)
                return stun.parse_message(self.last_raw)
            except asyncio.TimeoutError:
                continue
        raise asyncio.TimeoutError(f"no response to {msg!r}")

    last_raw: bytes = b""


async def authed_allocate(c: RawClient, user: str, pw: str,
                          lifetime=600, transport=0x11000000):
    """Full authenticated ALLOCATE: returns (success-msg, key)."""
    req = stun.Message(stun.Method.ALLOCATE, stun.Class.REQUEST)
    req.attributes["LIFETIME"] = lifetime
    req.attributes["REQUESTED-TRANSPORT"] = transport
    ch = await c.request(req)
    assert ch.message_class == stun.Class.ERROR, "expected 401 challenge"
    nonce = ch.attributes["NONCE"]
    realm = ch.attributes["REALM"]
    key = make_integrity_key(user, realm, pw)
    req2 = stun.Message(stun.Method.ALLOCATE, stun.Class.REQUEST)
    req2.attributes["LIFETIME"] = lifetime
    req2.attributes["REQUESTED-TRANSPORT"] = transport
    req2.attributes["USERNAME"] = user
    req2.attributes["REALM"] = realm
    req2.attributes["NONCE"] = nonce
    req2.add_message_integrity(key)
    resp = await c.request(req2)
    return resp, key


async def layer1_protocol(ts: TurnServer, port_range):
    """Raw STUN protocol conformance against the mini TURN server."""
    addr = ts.addr
    loop = asyncio.get_event_loop()
    transport, client = await loop.create_datagram_endpoint(
        lambda: RawClient(addr), remote_addr=addr)
    try:
        # 1. unauthenticated allocate -> 401 + REALM + NONCE
        req = stun.Message(stun.Method.ALLOCATE, stun.Class.REQUEST)
        req.attributes["REQUESTED-TRANSPORT"] = 0x11000000
        resp = await client.request(req)
        check("401 challenge carries REALM + NONCE",
              resp.message_class == stun.Class.ERROR and
              resp.attributes["ERROR-CODE"][0] == 401 and
              resp.attributes.get("REALM") and
              len(resp.attributes.get("NONCE", b"")) >= 8,
              repr(resp.attributes))

        # 2. wrong password -> 401
        resp2 = await _raw_authed(client, "alice", "wrong-pw")
        check("wrong password rejected with 401",
              resp2.message_class == stun.Class.ERROR and
              resp2.attributes["ERROR-CODE"][0] == 401)

        # 3. unknown user -> 401
        resp3 = await _raw_authed(client, "mallory", "secret")
        check("unknown user rejected with 401",
              resp3.message_class == stun.Class.ERROR and
              resp3.attributes["ERROR-CODE"][0] == 401)

        # 4. stale nonce -> 438 with a fresh NONCE
        req4 = stun.Message(stun.Method.ALLOCATE, stun.Class.REQUEST)
        req4.attributes["REQUESTED-TRANSPORT"] = 0x11000000
        first = await client.request(req4)
        nonce = first.attributes["NONCE"]
        realm = first.attributes["REALM"]
        key = make_integrity_key("alice", realm, "secret")
        req5 = stun.Message(stun.Method.ALLOCATE, stun.Class.REQUEST)
        req5.attributes["REQUESTED-TRANSPORT"] = 0x11000000
        req5.attributes["USERNAME"] = "alice"
        req5.attributes["REALM"] = realm
        req5.attributes["NONCE"] = b"0" * 12          # never issued
        req5.add_message_integrity(key)
        resp5 = await client.request(req5)
        check("stale nonce -> 438 + fresh NONCE",
              resp5.message_class == stun.Class.ERROR and
              resp5.attributes["ERROR-CODE"][0] == 438 and
              resp5.attributes.get("NONCE", b"") != b"0" * 12)

        # 5. valid allocate
        resp6, key = await authed_allocate(client, "alice", "secret")
        ok6 = (resp6.message_class == stun.Class.RESPONSE and
               resp6.attributes.get("XOR-RELAYED-ADDRESS") and
               resp6.attributes.get("LIFETIME") == 600)
        relayed = resp6.attributes.get("XOR-RELAYED-ADDRESS")
        check("allocate succeeds: XOR-RELAYED-ADDRESS + LIFETIME", ok6,
              repr(resp6.attributes))
        check("relayed address inside announced port range",
              port_range[0] <= relayed[1] <= port_range[1], str(relayed))
        check("XOR-MAPPED-ADDRESS equals the client address",
              resp6.attributes["XOR-MAPPED-ADDRESS"] ==
              transport.get_extra_info("sockname"),
              str(resp6.attributes.get("XOR-MAPPED-ADDRESS")))

        # 6. success responses are integrity-protected (re-parse the raw
        #    datagram with the key; a forged/absent MI raises ValueError)
        try:
            stun.parse_message(client.last_raw, integrity_key=key)
            signed_ok = "MESSAGE-INTEGRITY" in resp6.attributes
        except ValueError:
            signed_ok = False
        check("success responses carry valid MESSAGE-INTEGRITY", signed_ok)

        # 7. retransmitted request (same transaction id) -> cached response
        resp7a = await client.request(req5)          # (this is a 438; fine)
        req8 = stun.Message(stun.Method.REFRESH, stun.Class.REQUEST)
        req8.attributes["LIFETIME"] = 300
        req8.attributes["USERNAME"] = "alice"
        req8.attributes["REALM"] = ts.realm
        req8.attributes["NONCE"] = list(ts.nonces)[-1]   # newest issued
        req8.add_message_integrity(key)
        client.transport.sendto(bytes(req8))
        raw_first = await client.recv_raw()
        client.transport.sendto(bytes(req8))           # retransmission
        raw_second = await client.recv_raw()
        check("UDP retransmission replays the cached response",
              raw_first == raw_second and len(ts.responses) >= 1)

        # 8. TCP transport request -> 442
        resp8, _ = await authed_allocate(client, "alice", "secret",
                                         transport=0x06000000)
        check("REQUESTED-TRANSPORT != UDP -> 442",
              resp8.message_class == stun.Class.ERROR and
              resp8.attributes["ERROR-CODE"][0] == 442)

        # 9. second allocate from same 5-tuple -> 437
        resp9, _ = await authed_allocate(client, "alice", "secret")
        check("duplicate 5-tuple allocate -> 437",
              resp9.message_class == stun.Class.ERROR and
              resp9.attributes["ERROR-CODE"][0] == 437)

        # 10. relay data plane: permission + SEND indication + DATA back
        peer_transport, peer = await _udp_peer()
        peer_addr = peer_transport.get_extra_info("sockname")
        reqp = stun.Message(stun.Method.CREATE_PERMISSION,
                            stun.Class.REQUEST)
        reqp.attributes["XOR-PEER-ADDRESS"] = peer_addr
        reqp.attributes["USERNAME"] = "alice"
        reqp.attributes["REALM"] = ts.realm
        reqp.attributes["NONCE"] = list(ts.nonces)[-1]
        reqp.add_message_integrity(key)
        respp = await client.request(reqp)
        check("CREATE_PERMISSION succeeds",
              respp.message_class == stun.Class.RESPONSE)
        check("permission installed on the allocation",
              peer_addr[0] in ts.allocations[client.transport
                    .get_extra_info("sockname")].permissions)

        # send indication -> peer receives the payload
        send = stun.Message(stun.Method.SEND, stun.Class.INDICATION)
        send.attributes["XOR-PEER-ADDRESS"] = peer_addr
        send.attributes["DATA"] = b"ping-via-turn"
        client.transport.sendto(bytes(send))
        got = await peer.queue.get()
        check("SEND indication relays to the peer", got == b"ping-via-turn",
              repr(got))

        # peer -> DATA indication back to the client
        peer_transport.sendto(b"pong-from-peer", relayed)
        back = await client.recv()
        check("peer traffic returns as a DATA indication",
              back.message_class == stun.Class.INDICATION and
              back.attributes.get("DATA") == b"pong-from-peer" and
              back.attributes.get("XOR-PEER-ADDRESS") == peer_addr,
              repr(back.attributes))

        # 11. send without permission is dropped
        other_transport, other_peer = await _udp_peer()
        other_addr = other_transport.get_extra_info("sockname")
        send2 = stun.Message(stun.Method.SEND, stun.Class.INDICATION)
        send2.attributes["XOR-PEER-ADDRESS"] = other_addr
        send2.attributes["DATA"] = b"should-be-dropped"
        client.transport.sendto(bytes(send2))
        dropped = True
        try:
            leaked = await asyncio.wait_for(other_peer.queue.get(), 0.3)
            dropped = False
        except asyncio.TimeoutError:
            pass
        check("SEND without a permission is silently dropped", dropped)

        # 12. channel bind + ChannelData both directions
        bind = stun.Message(stun.Method.CHANNEL_BIND, stun.Class.REQUEST)
        bind.attributes["CHANNEL-NUMBER"] = 0x4000
        bind.attributes["XOR-PEER-ADDRESS"] = peer_addr
        bind.attributes["USERNAME"] = "alice"
        bind.attributes["REALM"] = ts.realm
        bind.attributes["NONCE"] = list(ts.nonces)[-1]
        bind.add_message_integrity(key)
        respb = await client.request(bind)
        check("CHANNEL_BIND succeeds", respb.message_class == stun.Class.RESPONSE)

        client.transport.sendto(struct.pack("!HH", 0x4000, 5) + b"chan!")
        got = await peer.queue.get()
        check("ChannelData relays to the peer", got == b"chan!", repr(got))

        peer_transport.sendto(b"chan-back", relayed)
        frame = await client.recv_raw()
        ch_no, ch_len = struct.unpack("!HH", frame[:4])
        check("peer traffic returns as ChannelData",
              0x4000 <= ch_no <= 0x7FFF and frame[4:4 + ch_len] == b"chan-back",
              frame[:16].hex())

        # 13. channel rebind to a different peer -> 400
        bind2 = stun.Message(stun.Method.CHANNEL_BIND, stun.Class.REQUEST)
        bind2.attributes["CHANNEL-NUMBER"] = 0x4000
        bind2.attributes["XOR-PEER-ADDRESS"] = other_addr
        bind2.attributes["USERNAME"] = "alice"
        bind2.attributes["REALM"] = ts.realm
        bind2.attributes["NONCE"] = list(ts.nonces)[-1]
        bind2.add_message_integrity(key)
        respb2 = await client.request(bind2)
        check("channel rebind to a different peer -> 400",
              respb2.message_class == stun.Class.ERROR and
              respb2.attributes["ERROR-CODE"][0] == 400)

        # 14. refresh to 0 deletes the allocation
        reqd = stun.Message(stun.Method.REFRESH, stun.Class.REQUEST)
        reqd.attributes["LIFETIME"] = 0
        reqd.attributes["USERNAME"] = "alice"
        reqd.attributes["REALM"] = ts.realm
        reqd.attributes["NONCE"] = list(ts.nonces)[-1]
        reqd.add_message_integrity(key)
        respd = await client.request(reqd)
        check("REFRESH 0 deletes the allocation",
              respd.message_class == stun.Class.RESPONSE and
              respd.attributes["LIFETIME"] == 0 and
              len(ts.allocations) == 0)

        # 15. requests after deletion -> 437
        reqe = stun.Message(stun.Method.CREATE_PERMISSION,
                            stun.Class.REQUEST)
        reqe.attributes["XOR-PEER-ADDRESS"] = peer_addr
        reqe.attributes["USERNAME"] = "alice"
        reqe.attributes["REALM"] = ts.realm
        reqe.attributes["NONCE"] = list(ts.nonces)[-1]
        reqe.add_message_integrity(key)
        respe = await client.request(reqe)
        check("request after allocation deletion -> 437",
              respe.message_class == stun.Class.ERROR and
              respe.attributes["ERROR-CODE"][0] == 437)
    finally:
        transport.close()
        if ts.allocations:
            for a in list(ts.allocations.values()):
                ts._drop_allocation(a)


async def _raw_authed(c: RawClient, user: str, pw: str) -> stun.Message:
    """One allocate attempt with credentials — returns the response."""
    req = stun.Message(stun.Method.ALLOCATE, stun.Class.REQUEST)
    req.attributes["REQUESTED-TRANSPORT"] = 0x11000000
    ch = await c.request(req)
    key = make_integrity_key(user, ch.attributes["REALM"], pw)
    req2 = stun.Message(stun.Method.ALLOCATE, stun.Class.REQUEST)
    req2.attributes["REQUESTED-TRANSPORT"] = 0x11000000
    req2.attributes["USERNAME"] = user
    req2.attributes["REALM"] = ch.attributes["REALM"]
    req2.attributes["NONCE"] = ch.attributes["NONCE"]
    req2.add_message_integrity(key)
    return await c.request(req2)


class _UdpPeer(asyncio.DatagramProtocol):
    def __init__(self):
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()

    def datagram_received(self, data, addr):
        self.queue.put_nowait(data)


async def _udp_peer():
    loop = asyncio.get_event_loop()
    transport, peer = await loop.create_datagram_endpoint(
        _UdpPeer, local_addr=("127.0.0.1", 0))
    return transport, peer


# ── layer 2: the real aioice TURN client ──────────────────────────────────


class _Sink(asyncio.DatagramProtocol):
    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue()

    def datagram_received(self, data, addr):
        self.queue.put_nowait((data, addr))


async def layer2_aioice_client(ts: TurnServer):
    """aioice's official TURN endpoint: 401 retry, channels, refresh task."""
    turn_transport, sink = await create_turn_endpoint(
        _Sink, server_addr=ts.addr,
        username="alice", password="secret", transport="udp")
    try:
        relayed = turn_transport.get_extra_info("sockname")
        check("aioice client allocates (relayed address granted)",
              relayed is not None and relayed[1] > 0, str(relayed))

        peer_transport, peer = await _udp_peer()
        peer_addr = peer_transport.get_extra_info("sockname")

        # client -> peer (aioice auto-binds a channel, sends ChannelData)
        turn_transport.sendto(b"aioice-ping", peer_addr)
        got = await asyncio.wait_for(peer.queue.get(), 2)
        check("aioice sendto relays through the relay socket",
              got == b"aioice-ping", repr(got))

        # peer -> client (comes back as ChannelData on the same channel)
        peer_transport.sendto(b"aioice-pong", relayed)
        data, frm = await asyncio.wait_for(sink.queue.get(), 2)
        check("peer traffic reaches the aioice client",
              data == b"aioice-pong" and frm == peer_addr, f"{data!r} {frm}")

        check("allocation visible on the server",
              len(ts.allocations) == 1)
        peer_transport.close()
    finally:
        turn_transport.close()
        await asyncio.sleep(0.2)


# ── layer 3: full ICE through the relay ───────────────────────────────────


async def layer3_forced_relay_e2e(ts: TurnServer):
    """ICE handshake that can ONLY succeed through the relay.

    Connection A gathers with TransportPolicy.RELAY, so its only local
    candidates are relay candidates at mini-turn.  If pairing + data
    exchange with host-only Connection B succeeds, every byte went
    through the TURN relay.
    """
    from aioice import Connection

    a = Connection(ice_controlling=True, turn_server=ts.addr,
                   turn_username="alice", turn_password="secret",
                   transport_policy=TransportPolicy.RELAY, use_ipv6=False)
    b = Connection(ice_controlling=False, use_ipv6=False)
    try:
        await a.gather_candidates()
        await b.gather_candidates()
        check("relay-only policy gathers exactly relay candidates",
              len(a.local_candidates) >= 1 and
              all(c.type == "relay" for c in a.local_candidates),
              str(a.local_candidates))

        a.remote_username = b.local_username
        a.remote_password = b.local_password
        b.remote_username = a.local_username
        b.remote_password = a.local_password
        a.remote_candidates = b.local_candidates
        b.remote_candidates = a.local_candidates

        await asyncio.wait_for(a.connect(), 10)
        await asyncio.wait_for(b.connect(), 10)
        check("ICE handshake completes through the relay", True)

        await a.send(b"ice-through-relay")
        data, _ = await asyncio.wait_for(b.recv(), 5)
        check("data A -> B through the relay", data == b"ice-through-relay")
        await b.send(b"relay-ack")
        data, _ = await asyncio.wait_for(a.recv(), 5)
        check("data B -> A through the relay", data == b"relay-ack")

        # the nominated pair on the relay side must sit on the relay socket
        nom = getattr(a, "_nominated", {}).get(1)
        lt = None
        if nom is not None:
            proto = getattr(nom, "protocol", None)
            lt = getattr(getattr(proto, "local_candidate", None), "type", None)
        check("nominated pair uses the relay candidate", lt == "relay",
              f"pair={nom!r}")
    finally:
        await a.close()
        await b.close()


async def layer4_aiortc_candidate(ts: TurnServer):
    """aiortc (the agent's stack) gathers a relay candidate from mini-turn."""
    from aiortc import RTCPeerConnection, RTCConfiguration, RTCIceServer

    pc = RTCPeerConnection(RTCConfiguration(iceServers=[
        RTCIceServer(urls="turn:127.0.0.1:%d" % ts.addr[1],
                     username="alice", credential="secret")]))
    try:
        pc.addTransceiver("video", direction="recvonly")
        offer = await pc.createOffer()
        await pc.setLocalDescription(offer)

        relayed = []
        deadline = time.time() + 15
        while time.time() < deadline:
            sdp = pc.localDescription.sdp
            relayed = [line for line in sdp.splitlines()
                       if "typ relay" in line]
            if relayed and pc.iceGatheringState == "complete":
                break
            await asyncio.sleep(0.1)
        check("aiortc gathers a relay candidate", len(relayed) >= 1,
              "\n".join(relayed))
        allocs = len(ts.allocations)
        check("relay candidate maps to a live server allocation", allocs >= 1,
              f"{allocs} allocations")
    finally:
        await pc.close()


# ── coturn REST-credential chain (signaling server -> mini-turn) ──────────


async def layer5_rest_chain(ts_rest: TurnServer, root: Path):
    """The exact credentials signaling_server distributes authenticate."""
    spec = importlib.util.spec_from_file_location(
        "sig", root / "server" / "signaling_server.py")
    sig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sig)
    sig.TURN_URLS = ["turn:127.0.0.1:%d" % ts_rest.addr[1]]
    sig.TURN_SECRET = "top-secret-coturn"
    sig.TURN_TTL = 600
    ice = sig.turn_ice_servers("viewer-e2e")
    entry = ice[0]
    check("signaling server announces mini-turn with REST credentials",
          entry["urls"][0].startswith("turn:127.0.0.1:") and
          entry.get("username") and entry.get("credential"), str(entry))

    user = entry["username"]
    pw = entry["credential"]
    # verify the username embeds a future expiry and the password is the
    # hmac coturn/mini-turn will recompute
    expiry = int(user.split(":", 1)[0])
    expected = base64.b64encode(hmac_mod.new(
        b"top-secret-coturn", user.encode(), hashlib.sha1).digest()).decode()
    check("REST credential matches the hmac vector",
          pw == expected and expiry > time.time())

    loop = asyncio.get_event_loop()
    transport, client = await loop.create_datagram_endpoint(
        lambda: RawClient(ts_rest.addr), remote_addr=ts_rest.addr)
    try:
        resp, _key = await authed_allocate(client, user, pw)
        check("welcome.ice_servers credentials authenticate to mini-turn",
              resp.message_class == stun.Class.RESPONSE and
              resp.attributes.get("XOR-RELAYED-ADDRESS") is not None)
    finally:
        transport.close()
        for a in list(ts_rest.allocations.values()):
            ts_rest._drop_allocation(a)


async def main():
    ts = await TurnServer(users={"alice": "secret"},
                          listen=("127.0.0.1", 0),
                          relay_range=(49160, 49200)).start()
    ts_rest = await TurnServer(secret="top-secret-coturn",
                               listen=("127.0.0.1", 0),
                               relay_range=(49201, 49240)).start()
    try:
        print("== TURN protocol conformance (raw STUN) ==")
        await layer1_protocol(ts, (49160, 49200))
        print()
        print("== aioice TURN client (aiortc's stack) ==")
        await layer2_aioice_client(ts)
        print()
        print("== forced-relay ICE session ==")
        await layer3_forced_relay_e2e(ts)
        print()
        print("== aiortc relay candidate ==")
        await layer4_aiortc_candidate(ts)
        print()
        print("== coturn REST credential chain ==")
        await layer5_rest_chain(ts_rest, ROOT)
    finally:
        await ts.close()
        await ts_rest.close()

    print()
    print(f"{len(PASS)} passed, {len(FAIL)} failed")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    asyncio.run(main())
