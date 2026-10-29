# Windows setup guide

Windows is the classic **controlled machine** in this architecture (same as
the original OSLink product's main target): the agent captures the screen
with the OS API, encodes H.264, and injects input with `SendInput` — no
administrator rights, no drivers, no extra tools. A Windows box can also host
the signaling server if you want the whole system on one machine.

---

## 0. Prerequisites

| Need | Check |
|---|---|
| Windows 10 or 11 (x64) | — |
| Python 3.10 or newer | `py --version` (the `py` launcher ships with python.org installers) |
| A browser (only if this PC also *controls*) | Edge / Chrome / Firefox |

Install Python from python.org if needed — tick **"Add python.exe to PATH"**
on the first installer screen, then reopen the terminal.

## 1. Get the project

```bat
git clone <this repo> oslink-replica
cd oslink-replica
```

(No git? Code → Download ZIP on the repo page, then extract.)

## 2. Run the agent on this PC (controlled role)

```bat
cd controlled
py -m pip install -r requirements.txt
py agent.py --server ws://<signaling-host>:8443 --room demo
```

That's the whole install. Notes:

- The `requirements.txt` marker only installs `pyautogui` on macOS — on
  Windows the input backend is pure `ctypes`/`SendInput` and the capture
  backend is `mss`, both dependency-light.
- **No inbound firewall rules needed.** The agent dials *out* to the
  signaling server (WebSocket) and media flows P2P over UDP; Windows
  Firewall may show a one-time "Allow Python" prompt for the UDP
  listener — allow it (private networks is enough).
- Multiple monitors: `--monitor 2` shares the second display. Hi-DPI
  screens are captured natively; `--max-width 1920` (default) downscales
  before encoding to keep bitrate sane.
- The console prints what the agent is doing; leave it running while you
  control the PC from elsewhere. `Ctrl+C` stops it.

Agent flags you may care about:

```bat
py agent.py --server ws://192.168.1.20:8443 --room demo --token changeme-dev-token --fps 30
py agent.py --server ws://localhost:8443 --test-pattern      :: synthetic source, no screen needed
```

## 3. Verify without a second machine (test pattern)

Everything localhost on one Windows box:

```bat
:: terminal 1 — server
cd server && py -m pip install -r requirements.txt && py signaling_server.py

:: terminal 2 — agent (synthetic pattern)
cd controlled && py agent.py --server ws://localhost:8443 --room demo --test-pattern
```

Then open **http://localhost:8443/** in Edge/Chrome: you should be
*streaming* the color-bar pattern within a couple of seconds, and the
`ack` counter in the stats line climbs as you move the mouse — that is
real input flowing through the datachannel. Replace `--test-pattern`
with nothing (real screen) when you're satisfied.

## 4. Host the signaling server on Windows (optional)

Any box with Python can be the meeting point:

```bat
cd server
py -m pip install -r requirements.txt
py signaling_server.py
```

- Defaults to `0.0.0.0:8443` — reachable from your LAN. Open
  `http://<this-pc>:8443/` from any device on the same network to control.
- `py signaling_server.py --host 127.0.0.1` locks it to this machine.
- `set OSLINK_TOKEN=my-secret && py signaling_server.py` (cmd) or
  `$env:OSLINK_TOKEN="my-secret"; py signaling_server.py` (PowerShell)
  changes the shared join token — every agent/viewer must present it.
- Windows Firewall will prompt once to allow Python inbound on 8443
  (TCP) — allow it, or `New-NetFirewallRule -DisplayName oslink -Direction Inbound -LocalPort 8443 -Protocol TCP -Action Allow`.

**Encrypt the signaling plane (https/wss):** generate a self-signed cert
and restart with `--tls-cert/--tls-key` — same port, one flag:

```bat
openssl req -x509 -newkey rsa:2048 -nodes -days 365 ^
  -subj "/CN=%COMPUTERNAME%" ^
  -addext "subjectAltName=DNS:%COMPUTERNAME%,IP:192.168.1.42" ^
  -keyout key.pem -out cert.pem
py signaling_server.py --tls-cert cert.pem --tls-key key.pem
```

(Windows ships `openssl.exe` with Git for Windows — run it from the
*Git Bash* prompt if cmd chokes on the `^` line breaks.) Browsers open
`https://<this-pc>:8443/`, accept the self-signed warning once, and the
page auto-connects via `wss://`. The agent pins the cert:
`python agent.py --server wss://<this-pc>:8443 --tls-ca cert.pem …`.
With a real certificate (Let's Encrypt / your LAN CA) no pinning is
needed at all.

## 5. Control a Windows PC *from* elsewhere

Nothing extra: the remote side (Mac browser, Android app, another PC's
browser) points at the same server + room. From the Windows side you only
ever run the agent (step 2). If you sit *at* the Windows PC and want to
control a remote machine instead, just open `http://<server>:8443/` —
the web controller works in Edge/Chrome/Firefox on Windows the same way.

Keyboard mapping notes for Windows agents: the web controller sends
Windows **VK codes** natively (the original OSLink protocol used the same
codes), so `WIN`, `ALT`, `F-keys`, and Shift combos land exactly where
you expect. The `WIN` button in the controller footer is sticky — press
WIN then click, to open the remote Start menu.

## 6. Troubleshoot

| Symptom | Fix |
|---|---|
| `'py' is not recognized` | Python not installed / not on PATH — reinstall from python.org with the PATH box ticked, or use `python` instead of `py` |
| Agent: *signaling server not reachable* | Server not up (agent retries ~60 s), wrong host/port, or a firewall blocking outbound to 8443 |
| Controller shows *waiting for agent* | Room name mismatch — both sides must use the same `--room` (default `demo`); or token mismatch (check the agent console for `bad token`) |
| Black screen / no video across networks | Restrictive NAT — default STUN usually suffices; for hard NATs deploy coturn and pass its URL with `--stun turn:…` (agent) and add it to the page's ICE config for controllers |
| Video stutters on Wi-Fi | Lower `--fps 15` / `--max-width 1280` / `--bitrate 1500` on the agent — or cap per-device via the controller URL `?w=960&bw=1200` |
| UAC prompt steals focus when controlled | Expected — Windows Secure Desktop blocks injection during elevation, same as every third-party remote tool |

### LDPlayer on this PC?

If the thing you want to control is **LDPlayer** (the Android emulator),
not the whole desktop, run the agent with `--ldplayer` instead: taps are
injected **inside the Android guest** over ADB (real multi-touch), and the
video is cropped to the emulator window. Full guide:
**[docs/SETUP_LDPLAYER.md](SETUP_LDPLAYER.md)** — works from any phone
browser, no app install.

## 7. Run the test suite (optional)

```bat
cd tests
py test_signaling.py
py test_input.py
py test_e2e.py
```

## 8. Package the agent as a single .exe (optional)

Don't want Python installed on the controlled PC? Build a self-contained
`agent.exe` (mss + aiortc + PyAV + websockets all bundled, ~60-80 MB):

```bat
REM from the repo root, on Windows, with Python 3.10+ available
packaging\build_windows.bat
```

The script creates a throwaway `.venv-build` (your system Python is
untouched), installs the dependencies + PyInstaller, and runs
`packaging\agent.spec`. The result is **`dist\agent.exe`** — copy it
anywhere and run it exactly like `python agent.py`:

```bat
agent.exe --server wss://your-server:8443 --room demo --token changeme-dev-token
agent.exe --server wss://your-server:8443 --room demo --ldplayer
agent.exe --server wss://your-server:8443 --room demo --codec h265
```

Notes:

* **Console stays on** — the agent is a service-style tool; its log window
  *is* the UI (same as the original's console output). Run it from `cmd`,
  or make a shortcut with your usual flags in Target.
* **Windows Defender / SmartScreen** may take a few seconds on first run
  for an unsigned exe (PyInstaller default) — that's the usual
  unsigned-binary dance, click "More info → Run anyway" if prompted.
* **No ViGEmBus needed.** The *original* OSLink agent installs the
  ViGEmBus kernel driver and creates a virtual Xbox controller so the
  machine sees real gamepad hardware. This replica deliberately does not:
  gamepads map to **keyboard events** (desktop profile) or **ADB
  `KEYCODE_BUTTON_*` events inside the LDPlayer guest** (android profile).
  No kernel drivers, no code-signing issues. True virtual-gamepad
  passthrough (vXbox/ViGEmBus) is documented in
  `docs/OSLINK_WINDOWS_ANALYSIS.md` but intentionally not shipped.
* **The exe is a snapshot** — after `git pull`, rebuild it to pick up
  agent changes (`packaging\build_windows.bat` again; delete
  `.venv-build\` first if dependency versions shifted).
* Firewall: the exe calls out (WebSocket to the signaling server) and
  receives WebRTC media — same rules as running `agent.py` directly.

