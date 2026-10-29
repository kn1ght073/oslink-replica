# Setup — TURN relay (when P2P can't connect)

WebRTC peers exchange candidates and try to talk **directly** (P2P). That
works on home Wi-Fi networks and most offices, but fails when either side
sits behind a **symmetric NAT / CGNAT** — carrier mobile data, hotel and
campus networks, some fiber CPEs. The fix is a **TURN relay** on a machine
with a public IP: both peers can always reach it, so the session always
connects, at the cost of relaying the video through that box.

This guide stands up **coturn**, the reference open-source TURN server, and
wires it into the replica so *every* client picks it up automatically —
no per-client configuration.

```
                signaling (TCP, tiny)
   agent ──────────────┐         ┌────────────── browser
   │                   ▼         ▼              │
   │              ┌──────────────────┐           │
   │  STUN/TURN   │ signaling server │           │
   │  ↳ fail →    │ + coturn config  │           │
   │              └──────────────────┘           │
   │                    ▲    ▲                   │
   └── media: P2P ok? ──┘    └── media: relayed through TURN (UDP/TCP 3478,
                                                       or 443 with TLS)
```

---

## 0. Do you actually need TURN?

Run the stack as-is and watch the **stats pill** in the web controller
header: it shows `p2p` or `turn` (the Android app logs the same via ICE
state). Also check `chrome://webrtc-internals` → `selected-candidate-pair`.

- `p2p` on both sides → **no TURN needed**, skip this guide.
- One side stuck in `checking`/`failed`, or candidates only `host`/`srflx`
  and never connecting → symmetric NAT → **you need TURN**.
- Rule of thumb: if one party is on **mobile data**, deploy TURN. CGNAT is
  the most common hard failure.

Where to run coturn: any cheap VPS with a **public IPv4** (Hetzner, DO,
Lightsail…), or a home server with a port-forward — as long as
`turn.yourdomain` is reachable from *both* peers on UDP 3478.

---

## 1. Install coturn

Debian/Ubuntu:

```bash
sudo apt install coturn
# systemd may refuse to start it until you confirm daemon startup:
sudo sed -i 's/#TURNSERVER_ENABLED/TURNSERVER_ENABLED/' /etc/default/coturn
```

Alpine/Docker alternative:

```bash
docker run -d --network host --name coturn coturn/coturn \
  -n --use-auth-secret --static-auth-secret=<SECRET> \
  --realm=turn.yourdomain --no-cli
```

## 2. Configure it (static-auth-secret — recommended)

Edit `/etc/turnserver.conf` (Ubuntu keeps a fully commented sample at
`/etc/turnserver.conf.default`):

```conf
# ── listen ─────────────────────────────────────────────────────────
listening-port=3478                 # standard TURN port (UDP+TCP)
listening-ip=0.0.0.0
# if the box itself is behind 1:1 NAT (cloud VPS with floating IP):
external-ip=<PUBLIC-IP>/<PRIVATE-IP>

# ── auth: one shared secret, per-session credentials ──────────────
use-auth-secret                     # creds are HMAC-derived per session
static-auth-secret=<SECRET>         # same value the signaling server gets
realm=turn.yourdomain

# ── hygiene ────────────────────────────────────────────────────────
no-multicast-peers
no-cli
# deny relaying to private ranges unless you need them (prevents the
# relay being abused to scan your LAN):
denied-peer-ip=10.0.0.0-10.255.255.255
denied-peer-ip=172.16.0.0-172.31.255.255
denied-peer-ip=192.168.0.0-192.168.255.255
# also allow TLS turns: (optional, needs certs — see §5):
# tls-listening-port=5349
# cert=/etc/letsencrypt/live/turn.yourdomain/fullchain.pem
# pkey=/etc/letsencrypt/live/turn.yourdomain/privkey.pem
```

Generate a strong secret once:

```bash
openssl rand -hex 32
```

Then:

```bash
sudo systemctl restart coturn && sudo systemctl status coturn
# open the firewall:
sudo ufw allow 3478/udp && sudo ufw allow 3478/tcp
```

**Why `use-auth-secret`:** you never create user accounts. The signaling
server derives short-lived credentials (`username = <expiry>:<pid>`,
`password = base64(hmac-sha1(secret, username))`) for every join —
exactly the format coturn expects. Leaked credentials die within the TTL
(default 1 h), and nothing long-lived lives in the browser or the app.

## 3. Tell the signaling server about it

The signaling server is the single point of configuration — it announces
the ICE servers (with fresh credentials) to **every joiner** in the
`welcome` message. The agent, the web controller and the Android app all
apply it automatically.

```bash
# env style (survives your own service file):
export OSLINK_TURN_URLS="turn:turn.yourdomain:3478?transport=udp,turn:turn.yourdomain:3478?transport=tcp"
export OSLINK_TURN_SECRET="<SECRET>"          # the SAME secret as coturn
export OSLINK_TURN_TTL="3600"                 # credential lifetime, seconds
python3 signaling_server.py

# or flag style:
python3 signaling_server.py \
  --turn-url "turn:turn.yourdomain:3478?transport=udp" \
  --turn-url "turn:turn.yourdomain:3478?transport=tcp" \
  --turn-secret "<SECRET>"
```

The startup banner prints `turn : turn:... (static-auth-secret)` so you
can confirm at a glance. Leave `--turn-secret`/`OSLINK_TURN_SECRET` unset
to announce a credential-free server (fine for a LAN coturn with auth
disabled — not for the public internet).

> **Security note:** credentials travel over the signaling channel. On the
> public internet run the signaling server with
> `--tls-cert/--tls-key` (see SETUP_WINDOWS/MAC) and a real
> `OSLINK_TOKEN`, otherwise anyone who can read your signaling traffic
> can read your TURN credentials too.

## 4. Verify the whole chain

1. **coturn answers:**

   ```bash
   # from a machine OUTSIDE the turn server's network:
   turnutils_uclient -T -u dummy -w dummy turn.yourdomain   # needs auth off for this probe
   # or the quick smoke test (STUN binding over UDP 3478):
   nc -vzu turn.yourdomain 3478
   ```

2. **signaling announces:** connect any client and check its welcome:

   ```bash
   # the agent logs it:
   #   INFO server announced ice servers: ['turn:turn.yourdomain:3478?transport=udp', ...]
   ```

3. **end to end:** open the web controller from the restricted network
   (phone on mobile data is the perfect test), connect, and confirm the
   stats pill flips to `turn` and video flows.

If coturn logs show `allocate` requests arriving but the session still
fails, the usual culprit is `external-ip` (§2) — with a wrong public IP
the relay address handed to peers is unreachable.

## 5. Performance & hardening notes

- Relayed video costs the VPS its bandwidth: 1080p30 ≈ 4 Mbps ⇒ ~1.8 GB/h
  per session. Budget accordingly; `--bitrate` / `?bw=` URL hints still
  apply and are your main lever on a small box.
- `turns:` (TURN over TLS, port 5349) survives HTTP-blocking networks and
  hotel captive-portal middleboxes; it needs a real certificate for the
  `turn.` hostname. Add it as a *second* url in `OSLINK_TURN_URLS` —
  clients try URLs in order.
- coturn's `denied-peer-ip` ranges (§2) keep your relay from being used
  to reach internal networks; keep them.
- Long sessions outliving `OSLINK_TURN_TTL` are fine: credentials are
  only needed at allocation/refresh *start*; coturn honors the expiry in
  the username at request time. For multi-hour sessions set TTL ≥ your
  longest expected session, or lower it if you want aggressive rotation.

## 6. Manual override (no signaling-server config)

Any client can set ICE servers locally — useful when you control the TURN
but not the signaling server:

```bash
# inline credentials:
python3 agent.py --ice-server "turn:user:pass@turn.yourdomain:3478"
# or with separate flags:
python3 agent.py --ice-server "turn:turn.yourdomain:3478" \
                 --turn-user user --turn-pass pass
```

Local entries win over the server-announced ones (merged, deduped by URL);
both are used. The web page and the Android app take the server-announced
config only — by design, so credentials stay server-generated.

## 7. Testing the relay without root: tools/mini_turn.py

No coturn handy (no root, no packages)? `tools/mini_turn.py` is a minimal
RFC 5766 TURN server in pure Python (built on aioice's STUN codec) that
implements exactly what the replica needs: long-term-credential auth with
the same `use-auth-secret` scheme as coturn, allocate/refresh, per-IP
permissions, channel-bind and bidirectional ChannelData over UDP.

```bash
# same credential scheme as the signaling server distributes:
python3 tools/mini_turn.py --port 3478 --static-auth-secret "$SECRET"
# or classic credentials:
python3 tools/mini_turn.py --port 3478 --user alice:secret123
# behind NAT, advertise the public address:
python3 tools/mini_turn.py --static-auth-secret "$SECRET" --external-ip 203.0.113.7
```

Point `OSLINK_TURN_URLS` at it and the whole chain is exercisable end to
end; `tests/test_mini_turn.py` (37 checks) proves at the protocol level
that credentials minted by the signaling server authenticate, allocations
succeed, and data actually flows *through the relay* — the acceptance
test that "connection works" alone cannot provide (a green session with
host/srflx candidates proves nothing about TURN).

Scope notes: UDP transport only, one peer address per CreatePermission,
no TCP/TLS/DONT-FRAGMENT — deliberate; it is a test fixture, not a
coturn replacement. Production still uses coturn.

## 8. Client-side caveats worth knowing

- **aiortc uses the first TURN server that works and does not fail over
  automatically.** Put your *most reliable* `turn:` URL first in
  `OSLINK_TURN_URLS`; add `turns:` variants after it. (Browsers are
  similar; WebRTC lists are not a retry chain.)
- `turns:...?transport=udp` and `stun:...?transport=tcp` are combinations
  aiortc ignores — don't be surprised when they produce no candidates.
- The agent dedupes ICE entries by URL with *local flags winning* over
  the welcome-announced ones; if you rotate credentials, restart the
  agent (or drop the local override) so the fresh server credentials
  are the ones used.

