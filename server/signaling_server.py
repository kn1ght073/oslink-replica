#!/usr/bin/env python3
"""
signaling_server.py — WebRTC signaling relay + host for the web controller.

ONE port, two jobs:
  * HTTP  GET /            -> web/index.html (the browser controller)
  * HTTP  GET /api/health  -> rooms/members summary (JSON)
  * WebSocket /  (or /ws)  -> signaling for the agent + controllers

Protocol (WebSocket JSON):
  {"op":"join",   "role":"agent"|"viewer", "room":"<id>", "token":"<secret>"}
  {"op":"welcome","room":..,"role":..,"pid":"<your id>","peers":[{"pid":..,"role":..}]}
  {"op":"peer_joined", "pid":.., "role":..}              # broadcast to room
  {"op":"peer_left",  "pid":.., "role":..}                # broadcast to room
  {"op":"sdp",   "to":"<pid>", "sdp":{...}}               # relayed verbatim
  {"op":"ice",   "to":"<pid>", "candidate":{...}}         # relayed verbatim

`pid` values come from the server (join -> welcome / peer_joined). SDP/ICE
relays carry the SENDER's pid in "pid" and role in "from"; if "to" is given
the message is unicast to that peer, otherwise broadcast to the room.

Roles: exactly ONE "agent" (the controlled machine) and any number of
"viewers" (web controller / Android controller) per room. The server never
touches media — all video/input flows P2P via WebRTC.

Run:
  pip install aiohttp
  python3 signaling_server.py [port] [--host H]     # default 0.0.0.0:8443
  python3 signaling_server.py --tls-cert c.pem --tls-key k.pem   # https/wss

With --tls-cert/--tls-key the same port serves https:// and wss:// (one
port still). Web browsers then auto-connect via wss (the page detects
https). The agent needs either a publicly-trusted cert or --tls-ca to
pin it. Self-signed quickstart:
  openssl req -x509 -newkey rsa:2048 -nodes -days 365 \
    -subj "/CN=$(hostname)" -keyout key.pem -out cert.pem

Token: env OSLINK_TOKEN (default "changeme-dev-token" — dev stub only!).

Then open  http://localhost:8443/  in a browser for the web controller.
"""
import argparse
import base64
import hashlib
import hmac
import json
import logging
import os
import ssl
import sys
import time
import uuid
import base64
import hashlib
from pathlib import Path

try:
    from aiohttp import web, WSMsgType
except ImportError:
    sys.exit("pip install aiohttp")

log = logging.getLogger("signal")

AUTH_TOKEN = os.environ.get("OSLINK_TOKEN", "changeme-dev-token")
WEB_DIR = Path(__file__).resolve().parent.parent / "web"

# ── TURN distribution (coturn "REST API" / static-auth-secret) ──────────
# Set OSLINK_TURN_URLS (comma-separated turn:/stun: urls) and optionally
# OSLINK_TURN_SECRET (coturn's static-auth-secret). Every joiner's welcome
# then carries time-limited TURN credentials generated per session —
# clients (agent/web/Android) pick them up automatically. See
# docs/SETUP_TURN.md.
TURN_URLS = [u.strip() for u in
             os.environ.get("OSLINK_TURN_URLS", "").split(",") if u.strip()]
TURN_SECRET = os.environ.get("OSLINK_TURN_SECRET", "")
TURN_TTL = int(os.environ.get("OSLINK_TURN_TTL", "3600"))  # seconds


def turn_ice_servers(pid: str, now: float = None) -> list:
    """ICE-server list for a joiner, coturn REST-auth style.

    With a static-auth-secret set, credentials are
      username   = "<unix-expiry>:<pid>"
      credential = base64( hmac-sha1( secret, username ) )
    which is exactly what coturn's `use-auth-secret` expects, so the
    server never needs a realm/realm-file and creds expire on their own.
    Without a secret, urls are announced without credentials (works for
    stun: entries and for turn servers with auth disabled on a LAN).
    """
    if not TURN_URLS:
        return []
    now = time.time() if now is None else now
    entry = {"urls": list(TURN_URLS)}
    if TURN_SECRET:
        expiry = int(now) + TURN_TTL
        username = f"{expiry}:{pid}"
        digest = hmac.new(TURN_SECRET.encode(), username.encode(),
                          hashlib.sha1).digest()
        entry["username"] = username
        entry["credential"] = base64.b64encode(digest).decode()
        entry["ttl"] = TURN_TTL
    return [entry]


def welcome_ice_servers(pid: str) -> list:
    """Public wrapper kept separate so tests can monkeypatch TURN_URLS."""
    return turn_ice_servers(pid)


class Room:
    def __init__(self, rid: str):
        self.rid = rid
        self.members = {}  # ws -> {"pid": str, "role": str}

    def peer_list(self):
        return [{"pid": v["pid"], "role": v["role"]} for v in self.members.values()]

    def has_role(self, role: str) -> bool:
        return any(v["role"] == role for v in self.members.values())

    async def send(self, ws, msg: dict):
        try:
            await ws.send_json(msg)
        except (ConnectionResetError, RuntimeError):
            pass

    async def broadcast(self, msg: dict, exclude=None, to_pid: str = None):
        for ws, v in list(self.members.items()):
            if ws is exclude:
                continue
            if to_pid is not None and v["pid"] != to_pid:
                continue
            await self.send(ws, msg)


ROOMS: dict = {}


async def handle_ws(request):
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1 << 20)
    await ws.prepare(request)

    room: Room = None
    pid = None
    role = None
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                m = json.loads(msg.data)
            except json.JSONDecodeError:
                await ws.send_json({"op": "error", "why": "bad json"})
                continue

            op = m.get("op")

            if op == "join":
                if role is not None:
                    await ws.send_json({"op": "error", "why": "already joined"})
                    continue
                if not hmac.compare_digest(str(m.get("token", "")), AUTH_TOKEN):
                    # constant-time compare; also survives non-str tokens
                    await ws.send_json({"op": "error", "why": "bad token"})
                    continue
                role = m.get("role")
                if role not in ("agent", "viewer"):
                    await ws.send_json({"op": "error", "why": "bad role"})
                    continue
                rid = m.get("room", "default")
                room = ROOMS.setdefault(rid, Room(rid))
                if role == "agent" and room.has_role("agent"):
                    await ws.send_json({"op": "error", "why": "agent already present"})
                    role = None
                    room = None
                    continue
                pid = f"{role}-{uuid.uuid4().hex[:6]}"
                room.members[ws] = {"pid": pid, "role": role}
                welcome = {"op": "welcome", "room": room.rid, "role": role,
                           "pid": pid, "peers": room.peer_list()}
                ice = welcome_ice_servers(pid)
                if ice:
                    welcome["ice_servers"] = ice
                await ws.send_json(welcome)
                await room.broadcast({"op": "peer_joined", "pid": pid, "role": role},
                                     exclude=ws)
                log.info("join room=%s pid=%s role=%s peers=%s%s",
                         room.rid, pid, role, room.peer_list(),
                         " ice_servers=yes" if ice else "")

            elif op in ("sdp", "ice"):
                if room is None or ws not in room.members:
                    await ws.send_json({"op": "error", "why": "not joined"})
                    continue
                out = dict(m)
                out["from"] = role      # sender's role (Android compat)
                out["pid"] = pid        # sender's pid (for "to" routing)
                to_pid = m.get("to")    # unicast if given, else broadcast
                await room.broadcast(out, exclude=ws, to_pid=to_pid)

            elif op == "ping":
                await ws.send_json({"op": "pong"})

            else:
                await ws.send_json({"op": "error", "why": "unknown op"})

    finally:
        if room is not None and ws in room.members:
            room.members.pop(ws)
            await room.broadcast({"op": "peer_left", "pid": pid, "role": role})
            if not room.members:
                ROOMS.pop(room.rid, None)
            log.info("left room=%s pid=%s role=%s", room.rid, pid, role)
    return ws


async def handle_index(request):
    # a WebSocket client hitting "/" upgrades; a browser gets the controller
    if request.headers.get("Upgrade", "").lower() == "websocket":
        return await handle_ws(request)
    page = WEB_DIR / "index.html"
    if not page.exists():
        return web.Response(text="web/index.html not found — run from the repo layout",
                            status=500)
    return web.FileResponse(page, headers={"Cache-Control": "no-store"})


async def handle_health(request):
    return web.json_response({
        "ok": True,
        "rooms": [{"room": r.rid, "members": r.peer_list()} for r in ROOMS.values()],
    })


def build_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", handle_index)
    app.router.add_get("/ws", handle_ws)
    app.router.add_get("/api/health", handle_health)
    return app


def build_ssl_context(cert: str, key: str) -> ssl.SSLContext:
    """Server-side TLS context for https + wss on the same port."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    return ctx


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("port", nargs="?", type=int, default=8443)
    ap.add_argument("--host", default="0.0.0.0",
                    help="bind address (use 127.0.0.1 for localhost-only)")
    ap.add_argument("--tls-cert", metavar="PEM",
                    help="TLS certificate (enables https/wss on this port)")
    ap.add_argument("--tls-key", metavar="PEM",
                    help="TLS private key matching --tls-cert")
    ap.add_argument("--turn-url", action="append", default=None,
                    help="TURN/STUN url announced to joiners, repeatable "
                         "(env OSLINK_TURN_URLS, comma-separated)")
    ap.add_argument("--turn-secret", default=None,
                    help="coturn static-auth-secret (env OSLINK_TURN_SECRET); "
                         "omit for credential-free announcement")
    args = ap.parse_args()

    global TURN_URLS, TURN_SECRET
    if args.turn_url:
        TURN_URLS = [u for spec in args.turn_url for u in spec.split(",")
                     if u.strip()]
    if args.turn_secret is not None:
        TURN_SECRET = args.turn_secret

    if bool(args.tls_cert) != bool(args.tls_key):
        sys.exit("--tls-cert and --tls-key must be given together")
    ssl_ctx = None
    if args.tls_cert:
        for p in (args.tls_cert, args.tls_key):
            if not Path(p).exists():
                sys.exit(f"TLS file not found: {p}")
        ssl_ctx = build_ssl_context(args.tls_cert, args.tls_key)

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    scheme = "https" if ssl_ctx else "http"
    ws_scheme = "wss" if ssl_ctx else "ws"
    url = f"{scheme}://localhost:{args.port}/"
    print("=" * 62)
    print(" OSLink replica — signaling server")
    print(f" web controller : {url}")
    print(f" signaling ws  : {ws_scheme}://<host>:{args.port}  (same port)")
    print(f" token         : {'OSLINK_TOKEN env' if os.environ.get('OSLINK_TOKEN') else 'changeme-dev-token (dev default)'}")
    if ssl_ctx:
        print(" tls           : ON — cert must be trusted by browsers and")
        print("                 the agent (self-signed: agent --tls-ca cert.pem)")
    if TURN_URLS:
        print(f" turn          : {', '.join(TURN_URLS)}"
              f" ({'static-auth-secret' if TURN_SECRET else 'no credentials'})")
    if args.host == "0.0.0.0":
        print(" note: bound to all interfaces (LAN reachable).")
        print("       use --host 127.0.0.1 for localhost-only.")
    print("=" * 62)

    web.run_app(build_app(), host=args.host, port=args.port, print=None,
                access_log=None, ssl_context=ssl_ctx)


if __name__ == "__main__":
    main()
