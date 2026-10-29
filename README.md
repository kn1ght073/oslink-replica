# OSLink Replica — remote screen sharing + control over the internet

[![status](https://img.shields.io/badge/status-working%20PoC-brightgreen)](#tests)
[![license](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

An open-source (WebRTC) replica of the remote-control architecture used by
`io.oslink.link` (LDPlayer WuJie / OSLink, v1.3.16.21), reverse-engineered from
the Android APK **and the Windows installer**. See
`docs/OSLink_RE_Audit_and_Replication_Blueprint.pdf` for the 14-page Android
analysis and `docs/OSLINK_WINDOWS_ANALYSIS.md` for the Windows-exe study
(how the Google-account pairing and the ZEGO session actually work).

**Setup guides:** [macOS](docs/SETUP_MAC.md) · [Windows](docs/SETUP_WINDOWS.md) ·
[Android controller](docs/SETUP_ANDROID.md) · **[LDPlayer mode](docs/SETUP_LDPLAYER.md)** ·
**[TURN relay](docs/SETUP_TURN.md)**

**Research:** [Android audit PDF](docs/OSLink_RE_Audit_and_Replication_Blueprint.pdf) ·
[Windows exe analysis](docs/OSLINK_WINDOWS_ANALYSIS.md) ·
**[How the connection works](docs/CONNECTION_FLOW.md)**

The web controller in action (agent's `--test-pattern` source, Chromium):

![web controller demo](docs/img/web-controller-demo.png)

## What it does

- A **controlled machine (Windows / macOS / Linux)** captures its screen,
  encodes it to H.264, and streams it to a **controller** over WebRTC
  (P2P, or TURN when needed).
- The controller renders the stream — **30 fps by default** (`--fps` up to
  60, `--bitrate` up from aiortc's 1 Mbps default to 4 Mbps), with a live
  fps/bitrate HUD in the page header. Pointer / keyboard / wheel input is
  mapped to **normalized [0,1] coordinates in video space** and sent back
  over an **ordered RTCDataChannel**; the agent denormalizes them to absolute
  pixels and injects them with the OS-native API — click, drag, scroll,
  type, and shortcuts work from anywhere.
- **LDPlayer mode** (`--ldplayer`): the same trick the original uses for
  "accurate control" — taps are injected **inside the Android guest over
  ADB** (real multi-touch via `sendevent`), and the video is cropped to the
  emulator window fitted to the guest aspect. Works from any phone browser;
  see [docs/SETUP_LDPLAYER.md](docs/SETUP_LDPLAYER.md).
- A tiny **signaling server** introduces the peers and also **serves the web
  controller on the same port** — open `http://localhost:8443/` and you are
  connected. It never touches media.

```
┌──────────────┐   ws/http    ┌─────────────────┐
│ Web browser  │◄────────────►│  Signaling      │
│ controller   │  (same port) │  server :8443   │
│ (web/)       │              └─────────────────┘
└──────┬───────┘        ▲ join / sdp / ice
       │  WebRTC: H.264 video ↓   ordered datachannel (input) ↑
┌──────▼───────┐       │
│ Controlled    │───────┘
│ agent.py      │  aiortc + mss + SendInput / pyautogui / xdotool
└──────────────┘
```

## Quickstart on your Mac (all-localhost)

```bash
# 1. signaling server — also serves the web controller on http://localhost:8443
cd server
pip install aiohttp
python3 signaling_server.py            # or: python3 signaling_server.py 8443 --host 127.0.0.1

# 2. controlled agent — shares this Mac's screen
#    first: System Settings → Privacy & Security → grant your terminal
#    Screen Recording AND Accessibility, then:
pip install aiortc mss numpy av websockets pyautogui
cd ../controlled
python3 agent.py --server ws://localhost:8443 --room demo --stun none

# 3. open http://localhost:8443/ in Safari/Chrome — video starts instantly
```

## Link your Windows PC and your phone (60 seconds)

On the Windows PC (the machine to be controlled):

```bat
pip install aiortc mss numpy av websockets aiohttp
cd server && python signaling_server.py          :: terminal 1
cd ..\controlled && python agent.py --server ws://localhost:8443 --room demo   :: terminal 2
```

On the phone (same Wi-Fi): open `http://<pc-ip>:8443/?room=demo` and tap
**Connect** — you are watching and steering the PC at 30 fps. That is the
whole pairing story: unlike the original (which links both apps through a
Google-logged LDPlayer account and `/rcmnq` device lists — see
[CONNECTION_FLOW.md](docs/CONNECTION_FLOW.md)), the replica pairs by room.
For LDPlayer instead of the whole PC, use
[SETUP_LDPLAYER.md](docs/SETUP_LDPLAYER.md).

No screen or permissions yet? Verify the whole pipeline first:

```bash
python3 agent.py --server ws://localhost:8443 --test-pattern --stun none
# → you should see moving color bars + a running clock in the browser
```

Two machines? Run the server on either one (or a third), point the agent's
`--server` at it, and open `http://<server-host>:8443/` from anywhere —
add `--stun stun:stun.l.google.com:19302` for NAT traversal (already the
default).

## Layout

```text
oslink-replica/
├── README.md            this file
├── LICENSE              MIT (our code; see provenance note below)
├── docs/                setup guides + research (Android PDF, Windows analysis)
├── server/              signaling server (aiohttp; also hosts the web page)
├── controlled/          agent — the machine being viewed/controlled
├── web/                 browser controller (single HTML file, no build step)
├── controller/          Android Studio project (third controller frontend)
├── proto/               clean-room protocol + the extracted original schema
├── tools/               reverse-engineering tooling (reusable)
│   ├── limewire-dl/     LimeWire E2E share-link downloader (crypto + flow docs)
│   ├── zego-log-decode/ ZEGO Express avlog XOR decoder
│   └── oslink-bin/      PE resource dumper, 7z extractor, fingerprint triage
└── tests/               unit + end-to-end suite (run_all.sh)
```

| Path | What |
|---|---|
| `web/index.html` | **Web controller** — zero-dependency single file (WebRTC + input plane), served by the signaling server |
| `server/signaling_server.py` | aiohttp signaling relay (rooms, pid routing, SDP/ICE relay) **+ web hosting** |
| `controlled/agent.py` | Controlled agent: Windows SendInput, **macOS pyautogui**, Linux xdotool; dedicated capture thread (30 fps default), encoder/bitrate tuning; test-pattern source; Retina downscale |
| `controlled/ldplayer.py` | **LDPlayer / Android-guest input plane**: ADB evdev multi-touch (`sendevent` slot protocol), `input tap/swipe` fallback, ldconsole autodetect, guest-coordinate mapping |
| `controller/` | Android Studio project (Kotlin + google-webrtc) — same protocol, touch overlay |
| `docs/SETUP_MAC.md`, `docs/SETUP_WINDOWS.md`, `docs/SETUP_ANDROID.md`, `docs/SETUP_LDPLAYER.md` | Step-by-step guides per platform |
| `docs/CONNECTION_FLOW.md` | **How the connection works** — original vs replica, step by step, incl. how LDPlayer is accessed |
| `docs/SETUP_TURN.md` | **TURN relay guide** — coturn + static-auth-secret, auto-distributed to all clients |
| `docs/OSLink_RE_Audit_and_Replication_Blueprint.pdf` | Full Android reverse-engineering audit (14 pages) |
| `docs/OSLINK_WINDOWS_ANALYSIS.md` | **Windows exe deep-dive**: installer anatomy, account pairing (Google via LDPlayer account + `/user/hwpcLogin`), device registration, relay + ZEGO session, virtual-HID drivers, scrcpy-fork emulator path — with evidence from live logs |
| `tools/limewire-dl/` | Download + decrypt any LimeWire E2E passphrase link from the CLI (full crypto chain documented) |
| `tools/zego-log-decode/` | Break the ZEGO Express avlog position-keyed XOR obfuscation |
| `tools/oslink-bin/` | PE resource walker (pulls the embedded 7z payload), 7z extractor, fingerprint scanner |
| `tests/` | Unit + end-to-end suite (`run_all.sh`) |
| `proto/LDMessage-original-extracted.proto` | The exact protobuf schema extracted from the APK (LD remote protocol) |
| `proto/remotecontrol.proto` | Clean-room replica protocol (the PoC speaks JSON; this is the binary upgrade path) |

## Using the web controller

- **Connect** — the panel pre-fills `ws://<this-host>` when served by the
  signaling server; pick a room + token and press Connect (it also
  auto-connects on load).
- **Mouse** — click = left, right-click = right, middle works, drag works.
  Moving the cursor over the video moves the remote cursor (hover).
- **Scroll** — trackpad/two-finger and wheel both scroll the remote.
- **Keyboard** — toggle `⌨ grab` and type: printable keys go as text
  (layout/IME correct), shortcuts (Ctrl/Alt/Win combos) go as VK pairs.
  On a Mac, `⌘→Ctrl` (on by default) sends Command as Ctrl — ⌘C, ⌘V etc.
  work as Ctrl+C, Ctrl+V remotely. Modifier buttons (WIN/CTRL/ALT) are
  *sticky*: press one, then click, to ctrl+click.
- **Gamepad** — pair a Bluetooth/USB pad, press any button once (browser
  anti-fingerprinting), and it streams the same XInput snapshot the
  original protocol uses. The agent maps it (`--pad-profile`): Android
  `KEYCODE_BUTTON_*` into LDPlayer, or a WASD-style key layout on the
  desktop. Held keys are released automatically when the pad vanishes
  or you toggle `control: off` (see `controlled/gamepad.py`).
- **Status** — the header shows resolution, fps, bitrate, RTT, P2P/TURN and
  the last `input_ack` sequence — the same feedback loop the original app
  uses (`MultiTouchRsp` every 100 events).

## Run it — three controllers, one agent

**1. Signaling server** (any box with Python 3.10+):

Full walkthroughs: **[docs/SETUP_MAC.md](docs/SETUP_MAC.md)** ·
**[docs/SETUP_WINDOWS.md](docs/SETUP_WINDOWS.md)** ·
**[docs/SETUP_ANDROID.md](docs/SETUP_ANDROID.md)**

```bash
cd server && pip install aiohttp
python3 signaling_server.py 8443              # 0.0.0.0 — LAN reachable
python3 signaling_server.py 8443 --host 127.0.0.1   # localhost only
OSLINK_TOKEN=secret python3 signaling_server.py     # override dev token
python3 signaling_server.py --tls-cert cert.pem --tls-key key.pem   # https/wss
OSLINK_TURN_URLS="turn:turn.x:3478?transport=udp" \
OSLINK_TURN_SECRET=$(openssl rand -hex 32) \
python3 signaling_server.py                  # announce TURN to every joiner
```

**2. Controlled agent** (the machine being viewed):

```bash
cd controlled
pip install aiortc mss numpy av websockets pyautogui   # mac (pyautogui mac-only)
python3 agent.py --server ws://<host>:8443 --room demo --token changeme-dev-token
# video knobs: --fps 30|60 --bitrate 4000 (kbps) --max-width 1920
# LDPlayer on this PC: add --ldplayer (see docs/SETUP_LDPLAYER.md)
# wss:// signaling: add --tls-ca cert.pem (pin a self-signed cert)
# TURN: normally auto (server announces it); manual: --ice-server "turn:user:pw@host:3478"
```

Platform notes:

- **macOS**: grant the terminal *Screen Recording* (capture) and
  *Accessibility* (injection) in System Settings → Privacy & Security.
  Retina captures are 2x — `--max-width 1920` (default) downscales before
  encode. Use `--monitor 2` to share a second display.
- **Windows**: no extra deps; SendInput handles absolute mouse, VK keys and
  unicode IME text.
- **Linux/X11**: `xdotool` for injection (testing fallback).

**3a. Web controller** (recommended):

Open `http://<server-host>:8443/` — served by the signaling server itself.
Quality hints for slow links live in the URL: `?w=960&fps=30&bw=1500`
(width cap / fps / kbps — requests the agent clamps to its own limits).

**3b. Android controller**:

Open `controller/` in Android Studio, run on device/emulator, and edit
`MainActivity.kt` → `connectSignaling()` (`10.0.2.2` = emulator's host).

**3c. Any WebRTC-speaking client** — the protocol is plain JSON over
WebSocket + datachannel (below).

## Protocol

### Signaling (WebSocket JSON, same for all clients)

```jsonc
{"op":"join",   "role":"agent"|"viewer", "room":"demo", "token":"…"}
{"op":"welcome","room":"demo","role":"viewer","pid":"viewer-1a2b3c",
 "peers":[{"pid":"agent-9f8e7d","role":"agent"}],
 "ice_servers":[{"urls":["turn:turn.x:3478?transport=udp"],
                 "username":"1700000000:viewer-1a2b3c",   // only when
                 "credential":"base64-hmac"}]}             // TURN configured
{"op":"peer_joined","pid":"agent-9f8e7d","role":"agent"}
{"op":"peer_left","pid":"…","role":"…"}
{"op":"sdp","to":"agent-9f8e7d","sdp":{"type":"offer","sdp":"v=0…"}}
{"op":"ice","to":"agent-9f8e7d","candidate":{"candidate":"candidate:…","sdpMid":"0","sdpMLineIndex":0}}
```

The server stamps relays with the sender's `pid`/`from`; `"to"` makes a
relay unicast, omit it to broadcast. The **viewer always creates the offer**
(recvonly video + `control` datachannel); the agent answers and attaches to
the offered channel (`pc.on("datachannel")`).

### Input plane (JSON over the ordered datachannel)

```jsonc
// controller → agent (input)
{"type":"touch","seq":41,"pointers":[{"id":0,"x":0.53,"y":0.42,
                                      "phase":"down","button":"left"}]}
{"type":"wheel","seq":42,"x":0.5,"y":0.5,"dy":2,"dx":0}   // dy>0=down, dx>0=right
{"type":"key","seq":43,"vk":13,"down":true}               // Windows VK codes
{"type":"text","seq":44,"text":"hello world"}             // IME/unicode path

// agent → controller (feedback)
{"type":"screen_meta","w":2560,"h":1440,"fps":30,"protocol":1}
{"type":"input_ack","appliedSeq":100,"missing":[41,42],"protocol":1}
```

The controller's `hello` may also carry quality hints
(`{"type":"hello","mw":1280,"fps":30,"bw":1500000}` — sent from the URL
params above); the agent clamps them against `--max-width/--fps/--bitrate`.

`button` is optional (the Android app omits it → left; the web controller
sends `left`/`middle`/`right`, `none` for hover).

Key design rules inherited from the original app (all reverse-engineered):

1. **Coordinates are always normalized [0,1]** — resolution-independent, so
   capture resolution can change mid-session without breaking input.
2. **Every input event carries the full active pointer set + a monotonic
   sequence number** — the agent detects loss and reports it
   (`input_ack.missing`, acknowledged every 100 events — the original's
   `MultiTouchRsp.lossNumbers`).
3. **Video and input ride different transports** — video on the RTC media
   path, input on an ordered reliable datachannel. One can degrade without
   harming the other.
4. **The agent announces its screen size** (`screen_meta`) so the controller
   normalizes against the rendered *video rect*, not the raw display —
   letterboxing never shifts the coordinate space.

## Tests

```bash
cd tests && ./run_all.sh
# test_signaling.py  — 15 checks (rooms, auth, pid routing, web serving)
# test_input.py      — 10 checks (input semantics, loss detection, acks)
# test_video.py      — 12 checks (30/60fps pacing, size guards, encoder tuning)
# test_ldplayer.py   — 41 checks (getevent/wm parsing, evdev multi-touch stream,
#                      gesture coalescing, ldconsole)
# test_e2e.py        —  9 checks (server + agent + viewer, real WebRTC)
# test_tls.py         —  9 checks (https/wss signaling, pinned self-signed
#                      cert, bad-token + untrusted-client rejection)
# test_turn.py        — 17 checks (coturn REST credentials, welcome
#                      distribution, client-side merge/dedup rules)
#                     = 113 checks total
```

`test_e2e.py` spawns the real server and agent CLIs, streams the test
pattern to an aiortc viewer, and verifies the full three-plane stack —
the same flow a browser performs.

## Production hardening (see PDF §12)

- ~~Serve signaling over `wss://`~~ — **done**: `--tls-cert/--tls-key` on the
  server, `--tls-ca` pinning on the agent (see the setup guides; verified by
  `tests/test_tls.py`). What remains is a real certificate (Let's Encrypt
  etc.) instead of self-signed, and rotating the token out of the repo default.
- ~~Deploy a TURN server~~ — **done**: [docs/SETUP_TURN.md](docs/SETUP_TURN.md)
  (coturn + `use-auth-secret`; the signaling server hands per-session
  credentials to every joiner — agent, web and Android pick them up
  automatically; `--ice-server` for manual overrides). Remaining: running
  coturn on your own VPS is on you (that's the guide).
- Replace the JSON control channel with `proto/remotecontrol.proto` messages
- ~~Add H.265 + gamepad mapping + multi-view rooms~~ — **done**: H.265
  (`--codec h265`), gamepads (Stage H of the test guide), multi-view rooms
  (Stage G). Remaining: ROI quality regions

## Authorized use

This is a remote-access tool: run the agent **only on machines you own or
have explicit permission to control**, and expose the signaling server only
ton networks you trust (or behind TLS + a real token). The dev token
(`changeme-dev-token`) and cleartext `ws://` are for experimentation only.

## Credits / legal

Reverse-engineering performed on a user-provided APK for interoperability
research. All code in this repo is original, written from the protocol
description — no vendor SDKs are used or redistributed.
`proto/LDMessage-original-extracted.proto` and the audit PDF document the
original vendor's protocol and are included for research/interoperability
reference. Not affiliated with LDPlayer/OSLink or ZEGO.
`OSLink`, `LDPlayer` and `ZEGO` are trademarks of their respective owners.
