#!/usr/bin/env python3
"""mini-turn — a minimal RFC 5766 TURN server for development and CI.

Why this exists
--------------
The dev sandbox has no root access, so coturn cannot be installed.  This
server implements enough of TURN (RFC 5766) + the long-term credential
machinery of STUN (RFC 5389) for a *real* client — aioice, and therefore
aiortc, and therefore the replica's agent — to allocate, create
permissions, bind channels and relay data end to end.  It exists so the
relay data plane can be exercised in the automated test suite, not just
assumed (see tests/test_turn_relay.py).

Implemented
-----------
* ALLOCATE / REFRESH / CREATE_PERMISSION / CHANNEL_BIND requests
* SEND / DATA indications and ChannelData framing (both directions)
* long-term credentials (RFC 5389 s10): 401 challenge with REALM+NONCE,
  MESSAGE-INTEGRITY + FINGERPRINT verification, 438 stale-nonce retry
* two credential sources:
    --users alice=secret,bob=hunter2          static long-term users
    --static-auth-secret <s>                  coturn "REST API" style:
      username "<unix-expiry>:<anything>", password base64(hmac-sha1(s,
      username)) — byte-identical to what server/signaling_server.py
      distributes in welcome.ice_servers with OSLINK_TURN_SECRET=<s>
* UDP retransmission cache (responses replayed per transaction id)
* allocation / permission lifetimes with a periodic sweep

Not implemented (fine for loopback tests — NOT for the internet)
---------------------------------------------------------------
TURN over TCP/TLS, EVEN-PORT / reservation tokens, RFC 5780, peer ip
allow-lists, bandwidth caps, auth rate-limiting, IPv6 relays.  For
production use coturn — docs/SETUP_TURN.md covers it.

Usage
-----
    python3 turn_server.py [--listen 127.0.0.1:3478] [--realm oslink] \\
        (--users a=b,c=d | --static-auth-secret s) \\
        [--relay-ip 203.0.113.7] [--relay-range 49160-49260] \\
        [--lifetime 600] [-v]

Point the signaling server at it:
    OSLINK_TURN_URLS=turn:<host>:<port> OSLINK_TURN_SECRET=<s> \\
        python3 server/signaling_server.py --token dev
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import logging
import secrets
import socket
import struct
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Optional

from aioice import stun

log = logging.getLogger("mini-turn")

# ── aioice codec patches ─────────────────────────────────────────────────
# aioice's attribute table lacks DATA (RFC 5766 s12.4) and packs
# CHANNEL-NUMBER as 2 bytes where RFC 5766 s18.2 defines 4 (channel + 2
# reserved).  We register RFC-shaped codecs that remain *parse*-compatible
# with what aioice itself emits (its unpackers read data[0:2], so both the
# 2-byte and the 4-byte wire form decode fine on the way in).


def _pack_channel_number(value: int) -> bytes:
    return struct.pack("!HH", value, 0)


def _register_stun_codecs() -> None:
    if 0x0013 not in stun.ATTRIBUTES_BY_TYPE:
        entry = (0x0013, "DATA", stun.pack_bytes, stun.unpack_bytes)
        stun.ATTRIBUTES_BY_TYPE[0x0013] = entry
        stun.ATTRIBUTES_BY_NAME["DATA"] = entry
    # RFC 4-byte CHANNEL-NUMBER on the wire out, lenient (2-or-4 byte) in —
    # aioice's own unpack_unsigned_short already reads data[0:2].
    ch = (0x000C, "CHANNEL-NUMBER", _pack_channel_number,
          stun.unpack_unsigned_short)
    stun.ATTRIBUTES_BY_TYPE[0x000C] = ch
    stun.ATTRIBUTES_BY_NAME["CHANNEL-NUMBER"] = ch


_register_stun_codecs()

SOFTWARE = "mini-turn 1.0"
DEFAULT_LIFETIME = 600          # s, RFC 5766 s6.2
MAX_LIFETIME = 3600
PERMISSION_LIFETIME = 300       # s, RFC 5766 s8
NONCE_MAX_AGE = 3600
RESPONSE_CACHE_SECONDS = 40     # retransmission window
SWEEP_INTERVAL = 10
UDP_PROTOCOL = 0x11             # RFC 5766: 17 = UDP in the top byte
MAX_NONCES = 1024


def make_integrity_key(username: str, realm: str, password: str) -> bytes:
    """RFC 5389 s15.4 long-term-credential key."""
    return hashlib.md5(f"{username}:{realm}:{password}".encode()).digest()


class Credentials:
    """Two credential sources, both RFC 5389 long-term on the wire."""

    def __init__(self, users: dict[str, str] | None = None,
                 secret: str | None = None):
        self.users = users or {}
        self.secret = secret

    def password(self, username: str) -> Optional[str]:
        if username in self.users:
            return self.users[username]
        if self.secret:
            # coturn REST style: username "<expiry>[:<pid>]", the password
            # is the derived token base64(hmac-sha1(secret, username)).
            head = username.split(":", 1)[0]
            if head.isdigit() and time.time() < int(head):
                digest = hmac.new(self.secret.encode(), username.encode(),
                                  hashlib.sha1).digest()
                return base64.b64encode(digest).decode()
        return None


@dataclass
class Allocation:
    client: tuple[str, int]
    username: str
    relay_transport: asyncio.DatagramTransport
    relayed_addr: tuple[str, int]      # advertised (ip, port)
    expiry: float
    permissions: dict[str, float] = field(default_factory=dict)   # ip -> expiry
    channels: dict[int, tuple[str, int]] = field(default_factory=dict)
    peer_to_channel: dict[tuple[str, int], int] = field(default_factory=dict)


class _ClientProtocol(asyncio.DatagramProtocol):
    """The listening socket every client talks to."""

    def __init__(self, server: "TurnServer"):
        self.server = server

    def connection_made(self, transport):
        self.transport = transport
        self.server.client_transport = transport

    def datagram_received(self, data, addr):
        if len(data) >= 4 and (data[0] & 0xC0) == 0x40:
            self.server.channel_data_from_client(data, addr)
            return
        try:
            msg = stun.parse_message(data)
        except Exception as exc:          # struct/Value/Unicode errors
            log.debug("unparseable packet from %s: %s", addr, exc)
            return
        if msg.message_class == stun.Class.REQUEST:
            # requests may need to bind a relay socket (a coroutine)
            asyncio.get_event_loop().create_task(
                self.server.handle_request(msg, addr, data))
        elif msg.message_class == stun.Class.INDICATION:
            self.server.handle_indication(msg, addr)
        # responses/indications from a client are meaningless here


class _RelayProtocol(asyncio.DatagramProtocol):
    """Per-allocation relay socket: peers send here, the client is relayed."""

    def __init__(self, server: "TurnServer"):
        self.server = server
        self.alloc: Allocation | None = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, peer):
        alloc = self.alloc
        if alloc is None:
            return
        now = time.time()
        if alloc.expiry < now:                     # allocation dead
            return
        if alloc.permissions.get(peer[0], 0) < now:  # no permission: s8
            log.debug("relay %s: no permission for %s, dropping",
                      alloc.relayed_addr, peer)
            return
        channel = alloc.peer_to_channel.get(peer)
        if channel is not None:
            frame = struct.pack("!HH", channel, len(data))
            self.server.client_transport.sendto(frame + data, alloc.client)
        else:
            ind = stun.Message(stun.Method.DATA, stun.Class.INDICATION)
            ind.attributes["XOR-PEER-ADDRESS"] = peer
            ind.attributes["DATA"] = data
            self.server.client_transport.sendto(bytes(ind), alloc.client)


class TurnServer:
    def __init__(self, users: dict[str, str] | None = None,
                 secret: str | None = None,
                 realm: str = "oslink",
                 listen: tuple[str, int] = ("127.0.0.1", 3478),
                 relay_ip: str | None = None,
                 relay_range: tuple[int, int] | None = None,
                 lifetime: int = DEFAULT_LIFETIME,
                 max_lifetime: int = MAX_LIFETIME):
        self.creds = Credentials(users, secret)
        self.realm = realm
        self.listen_host, self.listen_port = listen
        self.relay_ip = relay_ip
        self.relay_range = relay_range
        self.lifetime = lifetime
        self.max_lifetime = max_lifetime

        self.allocations: dict[tuple[str, int], Allocation] = {}
        self.nonces: OrderedDict[bytes, float] = OrderedDict()
        self.responses: OrderedDict[tuple, tuple[float, bytes]] = OrderedDict()
        self._busy: set[tuple] = set()
        self._relay_next = relay_range[0] if relay_range else 0
        self.client_transport: asyncio.DatagramTransport | None = None
        self._task: asyncio.Task | None = None
        self.addr: tuple[str, int] | None = None
        self._advertised_ip: str | None = None
        self._closed = False

    # ── lifecycle ────────────────────────────────────────────────────────

    async def start(self):
        loop = asyncio.get_event_loop()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _ClientProtocol(self),
            local_addr=(self.listen_host, self.listen_port))
        self.client_transport = transport
        self.addr = transport.get_extra_info("sockname")
        self._advertised_ip = self.relay_ip or (
            self.addr[0] if self.addr[0] != "0.0.0.0" else _default_route_ip())
        self._task = loop.create_task(self._sweep_loop())
        return self

    async def close(self):
        self._closed = True
        if self._task:
            self._task.cancel()
        for alloc in list(self.allocations.values()):
            self._drop_allocation(alloc)
        if self.client_transport:
            self.client_transport.close()

    async def _sweep_loop(self):
        while not self._closed:
            await asyncio.sleep(SWEEP_INTERVAL)
            try:
                self.sweep()
            except Exception as exc:  # pragma: no cover
                log.warning("sweep failed: %s", exc)

    def sweep(self):
        now = time.time()
        for client, alloc in list(self.allocations.items()):
            if alloc.expiry < now:
                log.info("allocation %s -> %s expired",
                         client, alloc.relayed_addr)
                self._drop_allocation(alloc)
        for alloc in self.allocations.values():
            dead = [ip for ip, exp in alloc.permissions.items() if exp < now]
            for ip in dead:
                alloc.permissions.pop(ip, None)
                for ch in [c for c, p in alloc.channels.items() if p[0] == ip]:
                    log.debug("channel %d expired with permission %s", ch, ip)
                    alloc.peer_to_channel.pop(alloc.channels.pop(ch), None)
        while self.nonces and next(iter(self.nonces.values())) < now - NONCE_MAX_AGE:
            self.nonces.popitem(last=False)
        while (self.responses and
               next(iter(self.responses.values()))[0] < now - RESPONSE_CACHE_SECONDS):
            self.responses.popitem(last=False)

    # ── request path ─────────────────────────────────────────────────────

    async def handle_request(self, msg: stun.Message, addr, raw: bytes):
        k = (addr, msg.transaction_id)
        if k in self._busy:
            return                                   # duplicate in flight
        cached = self.responses.get(k)
        if cached and cached[0] > time.time() - RESPONSE_CACHE_SECONDS:
            self.client_transport.sendto(cached[1], addr)  # retransmission
            return
        self._busy.add(k)
        try:
            key = self._authenticate(msg, addr, raw)
            if key is None:
                return                               # 401/438 already sent
            handler = {
                stun.Method.ALLOCATE: self._allocate,
                stun.Method.REFRESH: self._refresh,
                stun.Method.CREATE_PERMISSION: self._create_permission,
                stun.Method.CHANNEL_BIND: self._channel_bind,
            }.get(msg.message_method)
            if handler is None:
                self._error(addr, msg, 400, "Bad Request", key)
                return
            await handler(msg, addr, key, raw)
        finally:
            self._busy.discard(k)

    def _authenticate(self, msg, addr, raw) -> Optional[bytes]:
        """RFC 5389 s10.2: returns the integrity key, or None (replied)."""
        username = msg.attributes.get("USERNAME")
        realm = msg.attributes.get("REALM")
        nonce = msg.attributes.get("NONCE")
        has_mi = "MESSAGE-INTEGRITY" in msg.attributes
        if not (username and realm and nonce and has_mi):
            return self._challenge(addr, msg, 401, "Unauthorized")
        issued = self.nonces.get(nonce)
        if issued is None or issued < time.time() - NONCE_MAX_AGE:
            return self._challenge(addr, msg, 438, "Stale Nonce")
        if realm != self.realm:
            return self._challenge(addr, msg, 401, "Wrong Realm")
        password = self.creds.password(username)
        if password is None:
            log.info("auth: unknown/expired user %r from %s", username, addr)
            return self._challenge(addr, msg, 401, "Unknown User")
        key = make_integrity_key(username, realm, password)
        try:
            stun.parse_message(raw, integrity_key=key)  # verifies MI+FP
        except ValueError:
            log.info("auth: MESSAGE-INTEGRITY mismatch for %r", username)
            return self._challenge(addr, msg, 401, "Integrity Failure")
        return key

    def _challenge(self, addr, msg, code: int, reason: str) -> None:
        nonce = secrets.token_bytes(12)
        self.nonces[nonce] = time.time()
        while len(self.nonces) > MAX_NONCES:
            self.nonces.popitem(last=False)
        resp = stun.Message(msg.message_method, stun.Class.ERROR,
                            transaction_id=msg.transaction_id)
        resp.attributes["ERROR-CODE"] = (code, reason)
        resp.attributes["REALM"] = self.realm
        resp.attributes["NONCE"] = nonce
        resp.attributes["SOFTWARE"] = SOFTWARE
        self._send(addr, msg.transaction_id, resp)

    async def _allocate(self, msg, addr, key: bytes, raw: bytes):
        existing = self.allocations.get(addr)
        if existing is not None:
            self._error(addr, msg, 437, "Allocation Mismatch", key)
            return
        rt = msg.attributes.get("REQUESTED-TRANSPORT")
        if rt is None:
            self._error(addr, msg, 400, "Bad Request", key)
            return
        if (rt >> 24) != UDP_PROTOCOL:
            self._error(addr, msg, 442, "Unsupported Transport Protocol", key)
            return
        transport, relay_addr = await self._bind_relay()
        if transport is None:
            self._error(addr, msg, 508, "Insufficient Capacity", key)
            return
        requested = msg.attributes.get("LIFETIME", self.lifetime)
        granted = max(1, min(int(requested), self.max_lifetime))
        alloc = Allocation(client=addr,
                           username=msg.attributes["USERNAME"],
                           relay_transport=transport,
                           relayed_addr=(self._advertised_ip, relay_addr[1]),
                           expiry=time.time() + granted)
        transport.get_protocol().alloc = alloc
        self.allocations[addr] = alloc
        log.info("allocate %s -> relay %s (%d s, user %r)",
                 addr, alloc.relayed_addr, granted, alloc.username)
        resp = self._success(msg)
        resp.attributes["LIFETIME"] = granted
        resp.attributes["XOR-RELAYED-ADDRESS"] = alloc.relayed_addr
        resp.attributes["XOR-MAPPED-ADDRESS"] = addr
        self._send(addr, msg.transaction_id, resp, key)

    async def _refresh(self, msg, addr, key: bytes, raw: bytes):
        alloc = self.allocations.get(addr)
        if alloc is None:
            self._error(addr, msg, 437, "Allocation Mismatch", key)
            return
        requested = int(msg.attributes.get("LIFETIME", self.lifetime))
        if requested == 0:
            self._drop_allocation(alloc)
            granted = 0
        else:
            granted = max(1, min(requested, self.max_lifetime))
            alloc.expiry = time.time() + granted
        resp = self._success(msg)
        resp.attributes["LIFETIME"] = granted
        self._send(addr, msg.transaction_id, resp, key)

    async def _create_permission(self, msg, addr, key: bytes, raw: bytes):
        alloc = self.allocations.get(addr)
        if alloc is None:
            self._error(addr, msg, 437, "Allocation Mismatch", key)
            return
        peers = _extract_peer_addresses(raw)
        if not peers:
            self._error(addr, msg, 400, "Bad Request", key)
            return
        now = time.time()
        for peer in peers:
            alloc.permissions[peer[0]] = now + PERMISSION_LIFETIME
            log.debug("permission %s -> %s (via create)", addr, peer[0])
        self._send(addr, msg.transaction_id, self._success(msg), key)

    async def _channel_bind(self, msg, addr, key: bytes, raw: bytes):
        alloc = self.allocations.get(addr)
        if alloc is None:
            self._error(addr, msg, 437, "Allocation Mismatch", key)
            return
        channel = msg.attributes.get("CHANNEL-NUMBER")
        peer = msg.attributes.get("XOR-PEER-ADDRESS")
        if channel is None or peer is None:
            self._error(addr, msg, 400, "Bad Request", key)
            return
        if not 0x4000 <= channel <= 0x7FFF:
            self._error(addr, msg, 400, "Bad Channel Number", key)
            return
        bound = alloc.channels.get(channel)
        if bound is not None and bound != peer:
            self._error(addr, msg, 400, "Channel Already Bound", key)
            return
        other = alloc.peer_to_channel.get(peer)
        if other is not None and other != channel:
            self._error(addr, msg, 400, "Peer Already Bound", key)
            return
        alloc.channels[channel] = peer
        alloc.peer_to_channel[peer] = channel
        # RFC 5766 s11.2: a channel bind (re)installs the permission
        alloc.permissions[peer[0]] = time.time() + PERMISSION_LIFETIME
        log.debug("bind %s: channel %d -> %s", addr, channel, peer)
        self._send(addr, msg.transaction_id, self._success(msg), key)

    # ── indications & channel data ──────────────────────────────────────

    def handle_indication(self, msg: stun.Message, addr):
        if msg.message_method != stun.Method.SEND:
            return                                  # RFC 5766 s11: ignore
        alloc = self.allocations.get(addr)
        if alloc is None or alloc.expiry < time.time():
            return
        peer = msg.attributes.get("XOR-PEER-ADDRESS")
        data = msg.attributes.get("DATA")
        if peer is None or data is None:
            return
        if alloc.permissions.get(peer[0], 0) < time.time():
            log.debug("send indication %s -> %s: no permission, dropping",
                      addr, peer)
            return
        alloc.relay_transport.sendto(data, peer)

    def channel_data_from_client(self, data: bytes, addr):
        alloc = self.allocations.get(addr)
        if alloc is None or alloc.expiry < time.time():
            return
        channel, length = struct.unpack("!HH", data[0:4])
        peer = alloc.channels.get(channel)
        if peer is None:
            return
        alloc.relay_transport.sendto(data[4:4 + length], peer)

    # ── plumbing ─────────────────────────────────────────────────────────

    async def _bind_relay(self):
        """Bind a relay socket from --relay-range (or an ephemeral port)."""
        loop = asyncio.get_event_loop()
        if self.relay_range:
            lo, hi = self.relay_range
            for _ in range(hi - lo + 1):
                port = self._relay_next
                self._relay_next = lo if self._relay_next >= hi \
                    else self._relay_next + 1
                try:
                    transport, _ = await loop.create_datagram_endpoint(
                        lambda: _RelayProtocol(self),
                        local_addr=("0.0.0.0", port))
                    return transport, ("0.0.0.0", port)
                except OSError:
                    continue
            return None, None
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _RelayProtocol(self), local_addr=("0.0.0.0", 0))
        return transport, transport.get_extra_info("sockname")

    def _drop_allocation(self, alloc: Allocation):
        self.allocations.pop(alloc.client, None)
        try:
            alloc.relay_transport.close()
        except Exception:  # pragma: no cover
            pass

    def _success(self, msg) -> stun.Message:
        resp = stun.Message(msg.message_method, stun.Class.RESPONSE,
                            transaction_id=msg.transaction_id)
        resp.attributes["SOFTWARE"] = SOFTWARE
        return resp

    def _error(self, addr, msg, code: int, reason: str, key: bytes = None):
        resp = stun.Message(msg.message_method, stun.Class.ERROR,
                            transaction_id=msg.transaction_id)
        resp.attributes["ERROR-CODE"] = (code, reason)
        resp.attributes["SOFTWARE"] = SOFTWARE
        if key is not None:
            # errors after authentication are integrity-protected (RFC 5389)
            self._send(addr, msg.transaction_id, resp, key)
        else:
            self._send(addr, msg.transaction_id, resp)

    def _send(self, addr, tid: bytes, msg: stun.Message, key: bytes = None):
        if key is not None:
            msg.add_message_integrity(key)
        data = bytes(msg)
        self.responses[(addr, tid)] = (time.time(), data)
        while len(self.responses) > 4096:
            self.responses.popitem(last=False)
        self.client_transport.sendto(data, addr)


def _default_route_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 53))
        return s.getsockname()[0]
    finally:
        s.close()


def _extract_peer_addresses(raw: bytes) -> list[tuple[str, int]]:
    """All XOR-PEER-ADDRESS values in a message.

    aioice's parse_message() keeps one value per attribute name, but RFC
    5766 s9 allows several XOR-PEER-ADDRESS attributes in a single
    CreatePermission (browsers batch them) — so we re-scan the raw bytes.
    """
    if len(raw) < stun.HEADER_LENGTH:
        return []
    tid = raw[8:20]
    peers = []
    pos = stun.HEADER_LENGTH
    while pos + 4 <= len(raw):
        attr_type, attr_len = struct.unpack("!HH", raw[pos:pos + 4])
        if attr_type == 0x0012 and pos + 4 + attr_len <= len(raw):
            try:
                peers.append(stun.unpack_xor_address(
                    raw[pos + 4:pos + 4 + attr_len], transaction_id=tid))
            except Exception:
                pass
        pos += 4 + attr_len + stun.padding_length(attr_len)
    return peers


def _parse_listen(spec: str) -> tuple[str, int]:
    host, _, port = spec.rpartition(":")
    return (host or "127.0.0.1", int(port))


def _parse_range(spec: str) -> tuple[int, int]:
    lo, _, hi = spec.partition("-")
    return (int(lo), int(hi))


def main() -> None:
    ap = argparse.ArgumentParser(
        description="minimal RFC 5766 TURN server (UDP) for dev & tests")
    ap.add_argument("--listen", default="127.0.0.1:3478",
                    help="host:port to listen on (default 127.0.0.1:3478)")
    ap.add_argument("--realm", default="oslink",
                    help="STUN realm presented in 401 challenges")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--users", metavar="u=p,u2=p2",
                   help="static long-term credentials")
    g.add_argument("--static-auth-secret", metavar="SECRET",
                   help="coturn REST-style: use-auth-secret equivalent")
    ap.add_argument("--relay-ip", default=None,
                    help="IP advertised in XOR-RELAYED-ADDRESS (default: "
                         "listen host, or the default-route ip for 0.0.0.0)")
    ap.add_argument("--relay-range", default=None, metavar="LO-HI",
                    help="relay port range, e.g. 49160-49260 "
                         "(default: ephemeral)")
    ap.add_argument("--lifetime", type=int, default=DEFAULT_LIFETIME,
                    help="default allocation lifetime in seconds")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s")

    users = None
    secret = None
    if args.users:
        users = {}
        for pair in args.users.split(","):
            u, _, p = pair.partition("=")
            users[u] = p
    else:
        secret = args.static_auth_secret

    server = TurnServer(users=users, secret=secret, realm=args.realm,
                        listen=_parse_listen(args.listen),
                        relay_ip=args.relay_ip,
                        relay_range=_parse_range(args.relay_range)
                        if args.relay_range else None,
                        lifetime=args.lifetime)

    async def run():
        await server.start()
        print(f"mini-turn listening on {server.addr[0]}:{server.addr[1]} "
              f"realm={server.realm!r} "
              f"auth={'static-auth-secret' if secret else 'users'} "
              f"relay-ip={server._advertised_ip} "
              f"range={args.relay_range or 'ephemeral'}")
        try:
            await asyncio.Event().wait()
        finally:
            await server.close()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        print("\nmini-turn: bye")


if __name__ == "__main__":
    main()
