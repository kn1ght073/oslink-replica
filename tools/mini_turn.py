#!/usr/bin/env python3
"""mini_turn.py — a minimal RFC 5766 (TURN) server for protocol-level tests.

Why: the replica's TURN story (coturn + static-auth-secret) can only be
verified for real with a running relay. coturn needs root/packages, which
the dev sandbox does not have — so this implements just enough of TURN over
UDP in pure Python, on top of aioice's STUN codec, to test the whole chain:

    signaling server (welcome.ice_servers, coturn REST credentials)
        -> agent / web / android -> TURN allocate / refresh
        -> create-permission / channel-bind -> relayed data both ways

Supported (RFC 5766 + RFC 5389):
  * long-term credential auth (REALM/NONCE/MESSAGE-INTEGRITY, 401/438 flow)
  * coturn "REST API" static-auth-secret mode (--static-auth-secret):
    password = base64(hmac-sha1(secret, username)); usernames shaped
    "<expiry>:<pid>" are expiry-checked like coturn does
  * classic --user name:pass mode
  * ALLOCATE / REFRESH (lifetime=0 deletes) / CREATE_PERMISSION /
    CHANNEL_BIND / BINDING + SEND indications + ChannelData (0x4000-0x7FFF)
  * per-IP permissions (300 s), channel bindings (600 s), allocation
    lifetime (client-requested, clamped), stale allocation cleanup

Not supported (out of scope on purpose): TCP/TLS transports, IPv6 relay
advertising, DONT-FRAGMENT/EVEN-PORT/RESERVATION-TOKEN, bandwidth quotas,
multiple XOR-PEER-ADDRESS per CreatePermission. For production use coturn —
this exists so the test suite can prove the relay data plane end-to-end
without root.

Run:
    python3 tools/mini_turn.py --port 3478 --static-auth-secret SECRET
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import ipaddress
import logging
import re
import secrets
import socket
import struct
import time

from aioice import stun

log = logging.getLogger("mini-turn")

SOFTWARE = "mini-turn/oslink-replica"

# aioice's STUN codec has no DATA attribute (0x0013) — register it so
# Message can carry payloads for Send/Data indications.
if "DATA" not in stun.ATTRIBUTES_BY_NAME:
    _data_entry = (0x0013, "DATA", stun.pack_bytes, stun.unpack_bytes)
    stun.ATTRIBUTES.append(_data_entry)
    stun.ATTRIBUTES_BY_TYPE[0x0013] = _data_entry
    stun.ATTRIBUTES_BY_NAME["DATA"] = _data_entry

UDP_PROTO = 17

DEFAULT_PORT = 3478
DEFAULT_LIFETIME = 600          # RFC 5766 default allocation lifetime
PERMISSION_LIFETIME = 300       # RFC 5766 §8
CHANNEL_LIFETIME = 600          # RFC 5766 §11
NONCE_LIFETIME = 3600
RESPONSE_CACHE_TTL = 40         # RFC 5389: replay responses for retransmits
RESPONSE_CACHE_MAX = 1024

ERROR_REASONS = {
    400: "Bad Request",
    401: "Unauthorized",
    437: "Allocation Mismatch",
    438: "Stale Nonce",
    442: "Unsupported Transport Protocol",
    508: "Insufficient Capacity",
}


def rest_password(secret: str, username: str) -> str:
    """coturn REST-auth: credential = base64(hmac-sha1(secret, username))."""
    return base64.b64encode(
        hmac.new(secret.encode(), username.encode(), hashlib.sha1).digest()
    ).decode()


def rest_username_expired(username: str, now: float) -> bool:
    """coturn treats '<expiry>:<whatever>' usernames as time-limited."""
    m = re.match(r"^(\d{10,}):", username)
    if not m:
        return False
    return float(m.group(1)) < now


def integrity_key(username: str, realm: str, password: str) -> bytes:
    """RFC 5389 §15.4 long-term credential key."""
    return hashlib.md5(f"{username}:{realm}:{password}".encode()).digest()


def local_ip() -> str:
    """Best-effort primary local IPv4 (no packets are actually sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


class Allocation:
    """One TURN allocation: a client 5-tuple plus its relayed UDP socket."""

    def __init__(self, client_addr, username: str):
        self.client_addr = client_addr
        self.username = username
        self.transport: asyncio.DatagramTransport | None = None
        self.relay_port: int | None = None
        self.expires: float = 0.0
        self.permissions: dict[str, float] = {}          # peer ip -> expiry
        self.channels: dict[int, tuple[tuple[str, int], float]] = {}
        self.peer_to_channel: dict[tuple[str, int], int] = {}

    def permission_ok(self, peer_addr) -> bool:
        exp = self.permissions.get(peer_addr[0])
        return exp is not None and exp > time.time()

    def channel_for(self, peer_addr) -> int | None:
        ch = self.peer_to_channel.get(peer_addr)
        if ch is None:
            return None
        entry = self.channels.get(ch)
        if entry is None or entry[1] <= time.time():
            return None
        return ch


class RelayProtocol(asyncio.DatagramProtocol):
    """Forwards packets arriving on the relayed socket into the server."""

    def __init__(self, server: "MiniTurnServer", alloc: Allocation):
        self.server = server
        self.alloc = alloc

    def connection_made(self, transport):
        self.alloc.transport = transport

    def datagram_received(self, data: bytes, addr):
        self.server.relay_incoming(self.alloc, data, addr)

    def error_received(self, exc):  # ICMP port-unreachable etc.
        log.debug("relay socket error: %s", exc)


class MiniTurnServer:
    def __init__(
        self,
        listen_ip: str = "0.0.0.0",
        port: int = DEFAULT_PORT,
        realm: str = None,
        static_auth_secret: str = "",
        users: dict[str, str] = None,
        external_ip: str = None,
        relay_bind_ip: str = None,
        relay_port_range: tuple[int, int] = None,
        max_lifetime: int = 3600,
        permission_lifetime: int = PERMISSION_LIFETIME,
        channel_lifetime: int = CHANNEL_LIFETIME,
        nonce_lifetime: int = NONCE_LIFETIME,
        reap_interval: float = 2.0,
    ):
        self.listen_ip = listen_ip
        self.port = port
        self.realm = realm or (socket.gethostname() or "mini-turn")
        self.secret = static_auth_secret
        self.users = users or {}
        self.external_ip = external_ip or local_ip()
        self.relay_bind_ip = relay_bind_ip if relay_bind_ip is not None else listen_ip
        self.relay_port_range = relay_port_range
        self.max_lifetime = max_lifetime
        self.permission_lifetime = permission_lifetime
        self.channel_lifetime = channel_lifetime
        self.nonce_lifetime = nonce_lifetime
        self.reap_interval = reap_interval

        self.transport: asyncio.DatagramTransport | None = None
        self.allocations: dict[tuple, Allocation] = {}       # client addr -> alloc
        self.used_relay_ports: set[int] = set()
        self.nonces: dict[bytes, float] = {}                 # nonce -> expiry
        # RFC 5389 transaction cache: a retransmitted request (same txid,
        # e.g. ALLOCATE reply lost on a lossy link) must get the original
        # response replayed — not a fresh 437 from reprocessing.
        self.response_cache: dict[bytes, tuple[float, bytes, tuple]] = {}
        self._reaper: asyncio.Task | None = None
        self._closing = False

    # ── lifecycle ────────────────────────────────────────────────────────
    async def start(self):
        loop = asyncio.get_event_loop()
        self.transport, _ = await loop.create_datagram_endpoint(
            lambda: _ServerProtocol(self),
            local_addr=(self.listen_ip, self.port))
        self.port = self.transport.get_extra_info("sockname")[1]
        self._reaper = asyncio.ensure_future(self._reap_loop())
        log.info("mini-turn listening on %s:%d (realm=%s, external-ip=%s)",
                 self.listen_ip, self.port, self.realm, self.external_ip)

    async def stop(self):
        self._closing = True
        if self._reaper:
            self._reaper.cancel()
            self._reaper = None
        for alloc in list(self.allocations.values()):
            await self._close_allocation(alloc)
        if self.transport:
            self.transport.close()
            self.transport = None

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, *exc):
        await self.stop()

    async def _close_allocation(self, alloc: Allocation):
        self.allocations.pop(alloc.client_addr, None)
        if alloc.relay_port is not None:
            self.used_relay_ports.discard(alloc.relay_port)
        if alloc.transport:
            alloc.transport.close()
            alloc.transport = None

    async def _reap_loop(self):
        while not self._closing:
            await asyncio.sleep(self.reap_interval)
            try:
                await self.reap()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.debug("reap error: %s", e)

    async def reap(self):
        now = time.time()
        for addr, alloc in list(self.allocations.items()):
            if alloc.expires <= now:
                log.info("allocation expired: %s (%s)", addr, alloc.username)
                await self._close_allocation(alloc)
                continue
            alloc.permissions = {ip: exp for ip, exp in alloc.permissions.items()
                                 if exp > now}
            for ch, (peer, exp) in list(alloc.channels.items()):
                if exp <= now:
                    del alloc.channels[ch]
                    alloc.peer_to_channel.pop(peer, None)
        self.nonces = {n: exp for n, exp in self.nonces.items() if exp > now}
        self.response_cache = {txid: entry
                               for txid, entry in self.response_cache.items()
                               if entry[0] > now}

    # ── packet ingress ───────────────────────────────────────────────────
    def handle_datagram(self, data: bytes, addr):
        """Called from the event loop; schedules STUN processing."""
        if len(data) >= 4 and (data[0] & 0xC0) == 0x40:
            self.handle_channel_data(data, addr)
            return
        txid = data[8:20] if len(data) >= 20 else None
        if txid is not None:
            cached = self.response_cache.get(txid)
            if cached is not None and cached[0] > time.time():
                self.transport.sendto(cached[1], cached[2])    # replay
                log.debug("replayed cached response for %s", txid.hex()[:8])
                return
        try:
            msg = stun.parse_message(data)
        except ValueError as e:
            log.debug("undecodable datagram from %s: %s", addr, e)
            return
        asyncio.ensure_future(self.handle_stun(msg, data, addr))

    # ── STUN request/indication dispatch ─────────────────────────────────
    async def handle_stun(self, msg: stun.Message, raw: bytes, addr):
        if msg.message_class == stun.Class.INDICATION:
            if msg.message_method == stun.Method.SEND:
                self.handle_send_indication(msg, addr)
            return
        if msg.message_class != stun.Class.REQUEST:
            return

        method = msg.message_method
        if method == stun.Method.BINDING:
            resp = self._response(msg, stun.Class.RESPONSE)
            resp.attributes["XOR-MAPPED-ADDRESS"] = addr
            self._send(resp, addr, key=None)
            return

        if method not in (stun.Method.ALLOCATE, stun.Method.REFRESH,
                          stun.Method.CREATE_PERMISSION, stun.Method.CHANNEL_BIND):
            self._error(msg, addr, None, 400)
            return

        # authenticate (RFC 5389 long-term credentials; all TURN requests)
        creds = self._authenticate(msg, raw, addr)
        if isinstance(creds, stun.Message):          # an error response
            self._send(creds, addr, key=None)
            return
        username, key = creds

        if method == stun.Method.ALLOCATE:
            await self.handle_allocate(msg, addr, username, key)
        elif method == stun.Method.REFRESH:
            self.handle_refresh(msg, addr, key)
        elif method == stun.Method.CREATE_PERMISSION:
            self.handle_permission(msg, addr, key)
        elif method == stun.Method.CHANNEL_BIND:
            self.handle_channel_bind(msg, addr, key)

    # ── auth ─────────────────────────────────────────────────────────────
    def _authenticate(self, msg: stun.Message, raw: bytes, addr):
        """Returns (username, key) or an error Message ready to send."""
        username = msg.attributes.get("USERNAME")
        nonce = msg.attributes.get("NONCE")
        realm = msg.attributes.get("REALM")

        if username is None or nonce is None or realm is None \
                or "MESSAGE-INTEGRITY" not in msg.attributes:
            return self._error(msg, addr, None, 401)     # challenge

        if realm != self.realm:
            return self._error(msg, addr, None, 401)

        exp = self.nonces.get(nonce)
        if exp is None or exp <= time.time():
            return self._error(msg, addr, None, 438)     # stale nonce

        password = self._password_for(username)
        if password is None:
            return self._error(msg, addr, None, 401)

        key = integrity_key(username, self.realm, password)
        try:
            stun.parse_message(raw, key)    # raises on integrity mismatch
        except ValueError:
            return self._error(msg, addr, None, 401)
        return username, key

    def _password_for(self, username: str) -> str | None:
        if self.secret:
            if rest_username_expired(username, time.time()):
                return None
            return rest_password(self.secret, username)
        return self.users.get(username)

    def _new_nonce(self) -> bytes:
        nonce = secrets.token_hex(16).encode()
        self.nonces[nonce] = time.time() + self.nonce_lifetime
        return nonce

    # ── request handlers ─────────────────────────────────────────────────
    async def handle_allocate(self, msg, addr, username, key):
        if addr in self.allocations:
            self._error(msg, addr, key, 437)
            return
        rt = msg.attributes.get("REQUESTED-TRANSPORT")
        if rt is None:
            self._error(msg, addr, key, 400)
            return
        proto = (rt >> 24) & 0xFF if isinstance(rt, int) else 0
        if proto != UDP_PROTO:
            self._error(msg, addr, key, 442)
            return

        requested = msg.attributes.get("LIFETIME") or DEFAULT_LIFETIME
        lifetime = max(1, min(int(requested), self.max_lifetime))

        alloc = Allocation(addr, username)
        transport = await self._bind_relay(alloc)
        if transport is None:
            self._error(msg, addr, key, 508)
            return
        alloc.transport = transport
        alloc.relay_port = transport.get_extra_info("sockname")[1]
        alloc.expires = time.time() + lifetime
        self.allocations[addr] = alloc

        resp = self._response(msg, stun.Class.RESPONSE)
        resp.attributes["XOR-RELAYED-ADDRESS"] = (self.external_ip, alloc.relay_port)
        resp.attributes["XOR-MAPPED-ADDRESS"] = addr
        resp.attributes["LIFETIME"] = lifetime
        self._send(resp, addr, key)
        log.info("allocate: %s as %s -> relay %s:%d (lifetime %ds)",
                 addr, username, self.external_ip, alloc.relay_port, lifetime)

    async def _bind_relay(self, alloc: Allocation):
        loop = asyncio.get_event_loop()
        factory = lambda: RelayProtocol(self, alloc)  # noqa: E731
        if self.relay_port_range is None:
            try:
                transport, _ = await loop.create_datagram_endpoint(
                    factory, local_addr=(self.relay_bind_ip, 0))
                return transport
            except OSError as e:
                log.warning("relay socket failed: %s", e)
                return None
        lo, hi = self.relay_port_range
        for port in range(lo, hi + 1):
            if port in self.used_relay_ports:
                continue
            try:
                transport, _ = await loop.create_datagram_endpoint(
                    factory, local_addr=(self.relay_bind_ip, port))
                self.used_relay_ports.add(port)
                return transport
            except OSError:
                continue
        return None

    def handle_refresh(self, msg, addr, key):
        alloc = self.allocations.get(addr)
        if alloc is None:
            self._error(msg, addr, key, 437)
            return
        lifetime = msg.attributes.get("LIFETIME")
        if lifetime == 0:
            asyncio.ensure_future(self._close_allocation(alloc))
            resp = self._response(msg, stun.Class.RESPONSE)
            resp.attributes["LIFETIME"] = 0
            self._send(resp, addr, key)
            log.info("allocation deleted: %s", addr)
            return
        requested = lifetime or DEFAULT_LIFETIME
        granted = max(1, min(int(requested), self.max_lifetime))
        alloc.expires = time.time() + granted
        resp = self._response(msg, stun.Class.RESPONSE)
        resp.attributes["LIFETIME"] = granted
        self._send(resp, addr, key)

    def handle_permission(self, msg, addr, key):
        alloc = self.allocations.get(addr)
        if alloc is None:
            self._error(msg, addr, key, 437)
            return
        peer = msg.attributes.get("XOR-PEER-ADDRESS")
        if peer is None:
            self._error(msg, addr, key, 400)
            return
        alloc.permissions[str(ipaddress.ip_address(peer[0]))] = \
            time.time() + self.permission_lifetime
        self._send(self._response(msg, stun.Class.RESPONSE), addr, key)
        log.debug("permission: %s -> %s", addr, peer[0])

    def handle_channel_bind(self, msg, addr, key):
        alloc = self.allocations.get(addr)
        if alloc is None:
            self._error(msg, addr, key, 437)
            return
        channel = msg.attributes.get("CHANNEL-NUMBER")
        peer = msg.attributes.get("XOR-PEER-ADDRESS")
        if channel is None or peer is None:
            self._error(msg, addr, key, 400)
            return
        if not (0x4000 <= channel <= 0x7FFF):
            self._error(msg, addr, key, 400)
            return
        # RFC 5766 §11.2: a channel already bound to a different peer
        # cannot be rebound — the old binding must be deleted first.
        old_entry = alloc.channels.get(channel)
        if old_entry is not None and old_entry[0] != peer:
            self._error(msg, addr, key, 400)
            return
        now = time.time()
        # RFC 5766 §11: a ChannelBind also installs a permission for the IP
        alloc.permissions[str(ipaddress.ip_address(peer[0]))] = \
            now + self.permission_lifetime
        old = alloc.peer_to_channel.get(peer)
        if old is not None:
            alloc.channels.pop(old, None)
        alloc.channels[channel] = (peer, now + self.channel_lifetime)
        alloc.peer_to_channel[peer] = channel
        self._send(self._response(msg, stun.Class.RESPONSE), addr, key)
        log.debug("channel-bind: %s ch=0x%04x -> %s", addr, channel, peer)

    def handle_send_indication(self, msg, addr):
        # RFC 5766 §10.2: Send indications are NOT authenticated.
        alloc = self.allocations.get(addr)
        if alloc is None:
            return
        peer = msg.attributes.get("XOR-PEER-ADDRESS")
        data = msg.attributes.get("DATA")
        if peer is None or data is None:
            return
        if not alloc.permission_ok(peer):
            log.debug("send without permission: %s -> %s (dropped)", addr, peer)
            return
        alloc.transport.sendto(data, peer)

    # ── relay path ───────────────────────────────────────────────────────
    def relay_incoming(self, alloc: Allocation, data: bytes, peer):
        if self._closing or alloc.transport is None:
            return
        channel = alloc.channel_for(peer)
        if channel is not None:
            frame = struct.pack("!HH", channel, len(data)) + data
            self.transport.sendto(frame, alloc.client_addr)
            return
        if alloc.permission_ok(peer):
            ind = stun.Message(message_method=stun.Method.DATA,
                               message_class=stun.Class.INDICATION)
            ind.attributes["XOR-PEER-ADDRESS"] = peer
            ind.attributes["DATA"] = data
            ind.attributes["SOFTWARE"] = SOFTWARE
            self.transport.sendto(bytes(ind), alloc.client_addr)
            return
        log.debug("relay drop (no permission/channel): %s -> %s",
                  peer, alloc.client_addr)

    def handle_channel_data(self, data: bytes, addr):
        alloc = self.allocations.get(addr)
        if alloc is None or alloc.transport is None:
            return
        if len(data) < 4:
            return
        channel = int.from_bytes(data[0:2], "big")
        length = int.from_bytes(data[2:4], "big")
        entry = alloc.channels.get(channel)
        if entry is None or entry[1] <= time.time():
            log.debug("channel data on unbound channel 0x%04x from %s",
                      channel, addr)
            return
        peer = entry[0]
        if not alloc.permission_ok(peer):
            return
        alloc.transport.sendto(data[4:4 + length], peer)

    # ── message plumbing ─────────────────────────────────────────────────
    def _response(self, req: stun.Message, cls) -> stun.Message:
        resp = stun.Message(message_method=req.message_method,
                            message_class=cls,
                            transaction_id=req.transaction_id)
        resp.attributes["SOFTWARE"] = SOFTWARE
        return resp

    def _error(self, req: stun.Message, addr, key, code: int) -> stun.Message:
        resp = stun.Message(message_method=req.message_method,
                            message_class=stun.Class.ERROR,
                            transaction_id=req.transaction_id)
        resp.attributes["SOFTWARE"] = SOFTWARE
        resp.attributes["ERROR-CODE"] = (code, ERROR_REASONS.get(code, "?"))
        if code in (401, 438):
            resp.attributes["REALM"] = self.realm
            resp.attributes["NONCE"] = self._new_nonce()
        self._send(resp, addr, key)
        return resp

    def _send(self, msg: stun.Message, addr, key):
        if key is not None:
            msg.add_message_integrity(key)
        raw = bytes(msg)
        if self.transport is None:
            return
        self.transport.sendto(raw, addr)
        if msg.message_class in (stun.Class.RESPONSE, stun.Class.ERROR):
            if len(self.response_cache) >= RESPONSE_CACHE_MAX:
                oldest = min(self.response_cache, key=lambda t: self.response_cache[t][0])
                del self.response_cache[oldest]
            self.response_cache[msg.transaction_id] = (
                time.time() + RESPONSE_CACHE_TTL, raw, addr)


class _ServerProtocol(asyncio.DatagramProtocol):
    def __init__(self, server: MiniTurnServer):
        self.server = server

    def connection_made(self, transport):
        self.server.transport = transport

    def datagram_received(self, data: bytes, addr):
        self.server.handle_datagram(data, addr)

    def error_received(self, exc):
        log.debug("server socket error: %s", exc)


async def amain(args):
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    users = {}
    for spec in args.user or []:
        name, _, pwd = spec.partition(":")
        if name:
            users[name] = pwd
    rng = None
    if args.relay_port_range:
        lo, _, hi = args.relay_port_range.partition("-")
        rng = (int(lo), int(hi or lo))
    server = MiniTurnServer(listen_ip=args.listen_ip, port=args.port,
                            realm=args.realm,
                            static_auth_secret=args.static_auth_secret,
                            users=users, external_ip=args.external_ip,
                            relay_port_range=rng,
                            max_lifetime=args.max_lifetime)
    await server.start()
    print(f"mini-turn ready on {args.listen_ip}:{server.port} "
          f"(realm={server.realm}, external-ip={server.external_ip})")
    try:
        await asyncio.Event().wait()
    finally:
        await server.stop()


def main():
    ap = argparse.ArgumentParser(description="minimal RFC 5766 TURN server "
                                             "(testing tool, use coturn in prod)")
    ap.add_argument("--listen-ip", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--realm", default=None,
                    help="STUN realm (default: hostname)")
    ap.add_argument("--static-auth-secret", default="",
                    help="coturn use-auth-secret mode: credential = "
                         "base64(hmac-sha1(secret, username))")
    ap.add_argument("--user", action="append", default=[],
                    metavar="NAME:PASS", help="classic long-term credential")
    ap.add_argument("--external-ip", default=None,
                    help="address advertised in XOR-RELAYED-ADDRESS "
                         "(default: auto-detected primary IP)")
    ap.add_argument("--relay-port-range", default=None, metavar="LO-HI",
                    help="restrict relayed ports to this range")
    ap.add_argument("--max-lifetime", type=int, default=3600)
    ap.add_argument("--verbose", action="store_true")
    asyncio.run(amain(ap.parse_args()))


if __name__ == "__main__":
    main()
