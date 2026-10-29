# macOS setup guide

Covers the two roles a Mac can play in this project:

1. **Controller seat (recommended)** — the signaling server + the web
   controller both run on your Mac; you view and drive *other* machines from
   your Mac's browser.
2. **Controlled machine** — your Mac shares its screen and accepts input
   from a remote controller.

Both roles can run on the same Mac at once (that is the all-localhost demo),
and both need nothing but Python 3.10+ — there is no build step anywhere.

---

## 0. Prerequisites

| Need | Check |
|---|---|
| macOS 12+ (tested on Apple Silicon & Intel) | — |
| Python 3.10 or newer | `python3 --version` |
| Safari 16+, Chrome, Edge, or Firefox (web controller) | — |

Homebrew users: `brew install python` if the `python3` above is missing.

## 1. Get the project

```bash
git clone <this repo> oslink-replica
cd oslink-replica
```

## 2. Start the signaling server (also serves the web controller)

The server is one file and one dependency:

```bash
cd server
python3 -m pip install -r requirements.txt        # just aiohttp
python3 signaling_server.py
```

You will see the banner:

```
 OSLink replica — signaling server
 web controller : http://localhost:8443/
 signaling ws  : ws://<host>:8443  (same port)
 token         : changeme-dev-token (dev default)
```

Open **http://localhost:8443/** in your browser — that page *is* the
controller. It auto-connects to the signaling socket and waits in the room
`demo` for an agent.

Useful server variants:

```bash
python3 signaling_server.py 9000                  # different port
python3 signaling_server.py --host 127.0.0.1      # reachable from this Mac only
OSLINK_TOKEN=my-secret python3 signaling_server.py   # change the shared token

# https + wss on the same port (self-signed, 30 seconds):
openssl req -x509 -newkey rsa:2048 -nodes -days 365 \
  -subj "/CN=$(hostname)" \
  -addext "subjectAltName=DNS:$(hostname),DNS:localhost,IP:127.0.0.1" \
  -keyout key.pem -out cert.pem
python3 signaling_server.py --tls-cert cert.pem --tls-key key.pem
```

With TLS on, open `https://localhost:8443/` (accept the self-signed
warning once in Safari/Chrome) — the page auto-connects via `wss://`.
The agent pins the cert with `--tls-ca`:

```bash
python3 agent.py --server wss://localhost:8443 --room demo \
  --tls-ca /path/to/cert.pem          # trust exactly that cert
```

(Use the hostname or IP you actually connect to in the SAN list — a cert
for `localhost` won't validate when you dial `https://mymac.local:8443`.)

> The token is a dev-grade shared secret: every agent and viewer must present
> the same one to join. Change it whenever the server is reachable from a
> network you don't fully trust, and prefer `--host 127.0.0.1` for local-only
> sessions. Health check: `curl http://localhost:8443/api/health`
> (or `curl --cacert cert.pem https://localhost:8443/api/health` with TLS).

## 3. First success — the test pattern (30 seconds, no permissions)

Before sharing a real screen, prove the whole pipeline works:

```bash
cd ../controlled
python3 -m pip install -r requirements.txt
python3 agent.py --server ws://localhost:8443 --room demo --test-pattern
```

The browser page should switch from *waiting for agent* to **streaming** and
show moving color bars with a running clock. Move the mouse over the video —
the stats line (`… · ack N`) starts counting input events. If you see this,
signaling, WebRTC video, and the input datachannel all work; the only thing
left for real sharing is the two permission grants below.

## 4. Share your Mac's screen (controlled role)

macOS requires **two** explicit grants for the agent — one to *see* the
screen, one to *inject* input:

1. **System Settings → Privacy & Security → Screen Recording** → enable for
   the app you run the agent from (Terminal, iTerm2, VS Code…)
2. **System Settings → Privacy & Security → Accessibility** → enable the
   same app

Then:

```bash
cd controlled
python3 agent.py --server ws://localhost:8443 --room demo
```

Grant dialogs only appear once the app first tries to capture/inject —
start the agent once, approve both dialogs, then restart it. On macOS 15+
these toggles need the terminal app to restart before they take effect.

Platform notes for the Mac agent:

- **Retina**: captures are 2× (a 2560×1600 display yields 5120×3200
  frames). The agent downscales to `--max-width 1920` before encoding —
  keep that default for sane bitrate, pass `--max-width 0` for native.
- **Multiple displays**: `--monitor 2` shares the second display,
  `--monitor 1` is the primary.
- **Frame rate / quality**: `--fps 30` default (60 works on strong Macs);
  `--bitrate 4000` kbps default; a controller can request lower quality via
  its URL (`?w=1280&fps=30&bw=2500`) — clamped by the agent's own limits.
- **Other Macs on your LAN** can run the server too — point the agent at
  `ws://<that-mac>:8443` and open `http://<that-mac>:8443/`.

## 5. Drive a *remote* machine from your Mac (controller role)

This is the classic arrangement — nothing runs on the Mac except the
browser (and optionally the server):

1. On the remote Windows/macOS/Linux box, install the agent (see the
   matching guide) and point it at your server:
   `python3 agent.py --server ws://<your-mac>:8443 --room demo`
2. On the Mac, open `http://<your-mac>:8443/` (or `http://localhost:8443/`
   if the server is local).
3. Video starts as soon as the agent joins the room.

Mac-specific controller tips (Safari and Chrome both work):

- **⌨ grab** toggles your physical keyboard to the remote — printable keys
  go as text (layout/IME correct), shortcuts go as key combos.
- **⌘→Ctrl** (on by default on a Mac) maps Command to the remote Ctrl, so
  ⌘C/⌘V/⌘Tab arrive as Ctrl+C/Ctrl+V/Ctrl+Tab. Turn it off to send ⌘ as
  the Windows key instead.
- Trackpad two-finger scrolling and mouse-wheel both send wheel events.
- **ESC/TAB/ENTER** buttons send single taps; **WIN/CTRL/ALT** are
  *sticky* — press one, then click, to build ctrl-click etc.
- The footer text box is IME-friendly: type, press Enter, the whole line is
  sent as text.

## 6. Verify / troubleshoot

| Symptom | Fix |
|---|---|
| Browser says *waiting for agent* | Agent not started, wrong `--room`, or agent logged *bad token* — match room + token on both sides |
| Agent prints *signaling server not reachable* | Server not up yet (agent retries ~60 s), or wrong `--server` URL |
| Black video, no frames | Cross-machine NAT issue — leave the default STUN on; verify with `--test-pattern` first (loopback also works with the default STUN, `--stun none` just starts fastest) |
| Mac agent captures black frames | Screen Recording permission missing or granted after start — re-toggle the permission and restart the agent |
| Input doesn't reach the Mac agent | Accessibility permission missing; also check the page's 🖱 control toggle is *on* |
| Agent can't install `pyautogui` | That's the macOS input backend — install it on the Mac; Windows/Linux don't need it (the requirements marker installs it automatically on darwin only) |

Run the full test suite any time (server, input semantics, real WebRTC e2e):

```bash
cd tests && ./run_all.sh          # or: PYTHON=python3.13 ./run_all.sh
```
