# Complete setup & test guide — Windows → Mac → phone

*The full walkthrough for the classic 3-device arrangement: the Windows PC
is the **controlled machine** (it runs the signaling server, the agent and
LDPlayer), the Mac and the phone are **controllers** (browser only). At the
end: a concrete test checklist with expected results for every device —
including the local mini-TURN relay test that is waiting on your results.*

```
                ┌────────────────────────── Windows PC ──────────────────────────┐
                │  signaling_server.py :8443   ← the "matchmaker" + web page     │
                │  agent.py --ldplayer         ← captures + injects              │
                │  LDPlayer 9 (running)        ← the thing being controlled      │
                └───────────────┬────────────────────────────┬───────────────────┘
             WebRTC video ↓ / taps ↑          same          same
        ┌──────────────────────┐      ┌─────────────────┐   ┌────────────────┐
        │ Mac — any browser    │      │ Phone — browser │   │ (opt) Android  │
        │ http://<pc-ip>:8443  │      │ same URL        │   │ app (repo)     │
        └──────────────────────┘      └─────────────────┘   └────────────────┘
```

Conventions used below:

* `<pc-ip>` = the Windows PC's LAN address — find it with `ipconfig`
  (look for *IPv4 Address* under your Wi-Fi/Ethernet adapter, e.g.
  `192.168.1.42`).
* Room name is `demo` and the dev token is `changeme-dev-token` unless you
  change them (§1.7).

---

## 1. Windows — the anchor (do this first)

Everything lives on this one machine: server, agent, LDPlayer. One repo
clone, two terminals.

### 1.1 Install Python and get the repo

1. Install **Python 3.10+** from python.org — tick **"Add python.exe to
   PATH"** on the first screen. Verify in a *new* terminal: `py --version`.
2. Get the repo (needs [Git for Windows](https://git-scm.com/download/win),
   or download the ZIP from the repo page):

   ```bat
   git clone https://github.com/kn1ght073/oslink-replica.git
   cd oslink-replica
   ```

### 1.2 Install dependencies (one time)

```bat
:: server side (just aiohttp)
cd server
py -m pip install -r requirements.txt

:: agent side (aiortc, mss, numpy, av, websockets)
cd ..\controlled
py -m pip install -r requirements.txt
cd ..
```

### 1.3 Start the signaling server (terminal 1)

```bat
cd server
py signaling_server.py
```

* It serves **both** the WebSocket signaling and the web controller page on
  `0.0.0.0:8443`.
* **Windows Firewall will prompt once** — click *Allow* (private networks
  is enough). Without this, Mac/phone can't reach the page.
* Note the banner: it repeats the token in use and the turn config (empty
  for now).

### 1.4 Smoke test — prove the pipeline on this PC alone (terminal 2)

Before touching any other device:

```bat
cd controlled
py agent.py --server ws://localhost:8443 --room demo --test-pattern
```

Open **http://localhost:8443/** in Edge/Chrome → within ~2 s you should see
moving color bars with a running clock, and the stats line's `ack` counter
climbing as you move the mouse over the video. That proves signaling,
WebRTC video and the input datachannel — everything except screen capture,
which `--test-pattern` replaces with a synthetic source.

### 1.5 Real desktop agent (terminal 2, new command)

Stop the smoke agent (Ctrl+C) and start the real one:

```bat
py agent.py --server ws://localhost:8443 --room demo
```

Now the browser shows your actual Windows desktop, and clicks type into it.
First Firewall prompt for Python's UDP listener → *Allow*.

Useful flags: `--fps 30` (default; 60 on strong PCs), `--bitrate 4000`,
`--max-width 1920`, `--monitor 2` (share the second display).

### 1.6 LDPlayer mode (the OSLink-style path)

1. **Start LDPlayer 9 first** (at least one instance running) — the agent
   discovers it via `ldconsole`.
2. Terminal 2:

   ```bat
   py agent.py --server ws://localhost:8443 --room demo --ldplayer
   ```

The video is now cropped to the emulator window (Android content only, no
window frame) and taps are injected **inside the Android guest** over ADB —
true multi-touch. Details and flags: [SETUP_LDPLAYER.md](SETUP_LDPLAYER.md).

### 1.7 Optional but recommended: token + TLS

```bat
:: shared join token (both agents and viewers must present it):
set OSLINK_TOKEN=my-secret
py signaling_server.py

:: https + wss on the same port (self-signed; run from Git Bash if the
:: caret line-continuations misbehave in cmd):
openssl req -x509 -newkey rsa:2048 -nodes -days 365 -subj "/CN=%COMPUTERNAME%" ^
  -addext "subjectAltName=DNS:%COMPUTERNAME%,IP:192.168.1.42" ^
  -keyout key.pem -out cert.pem
py signaling_server.py --tls-cert cert.pem --tls-key key.pem
:: then open https://<pc-ip>:8443/ (accept the warning once), and start the
:: agent with: py agent.py --server wss://localhost:8443 --tls-ca cert.pem ...
```

---

## 2. Mac — controller seat (browser only)

Nothing to install. Safari 16+/Chrome/Edge/Firefox all work.

1. Make sure the Mac is on the **same network** as the Windows PC (same
   Wi-Fi/LAN) for the first tests.
2. Open **`http://<pc-ip>:8443/?room=demo`**.
3. Tap **Connect** → the Windows desktop (or LDPlayer) appears; the header
   HUD shows `WxH · fps · kB/s · ack N` live.

Mac-specific controller features to try:

* **⌨ grab** — toggles your physical keyboard to the remote machine.
* **⌘→Ctrl** — on by default: ⌘C/⌘V arrive as Ctrl+C/Ctrl+V on Windows.
  Turn it off to send ⌘ as the Windows key instead.
* **Trackpad two-finger scroll** and mouse wheel both send wheel events.
* Sticky modifiers: press **WIN/CTRL/ALT** once, then click — e.g. WIN then
  click opens the remote Start menu.

**Optional — also make the Mac a controlled machine** (Mac shows *its*
screen to the phone): clone the repo on the Mac, then
`python3 -m pip install -r controlled/requirements.txt` and run
`python3 agent.py --server ws://<pc-ip>:8443 --room mac-room`. macOS will
demand two grants: **System Settings → Privacy & Security → Screen
Recording** *and* **Accessibility** for your terminal app — approve both,
restart the agent. Details: [SETUP_MAC.md](SETUP_MAC.md).

---

## 3. Phone — controller

### 3.1 Browser (recommended start — zero install)

1. Phone on the same Wi-Fi as the PC.
2. Open **`http://<pc-ip>:8443/?room=demo`** (Chrome or Safari).
3. Tap **Connect**. Rotate to landscape for games.
4. *Android Chrome tip:* menu → *Add to Home screen* gives you a
   fullscreen-ish shortcut bookmark.

Controls on the phone:

* Tap = click, drag = move, pinch = multi-touch (in LDPlayer mode this
  reaches the game as a real two-finger gesture).
* Key strip: in **LDPlayer mode** the strip maps to Android keys —
  **WIN→Home, ESC→Back**, ENTER, TAB. In desktop mode they're Windows keys.
* Bottom text bar: type a line, press Enter — the whole line is delivered
  to the remote (IME path).
* Quality hints live in the URL: `?w=960&fps=30&bw=1500` for mobile data.

### 3.2 Optional — the native Android controller app

`controller/` is an Android Studio project speaking the same protocol:

1. Open the folder in Android Studio, let Gradle sync, Run ▶ on a device.
2. Edit three constants in `MainActivity.kt` (`connectSignaling()`,
   ~line 204): `url = "ws://<pc-ip>:8443"`, `room = "demo"`,
   `token = "changeme-dev-token"`.
3. The app goes full-bleed video with the same normalized-touch overlay.
   Details: [SETUP_ANDROID.md](SETUP_ANDROID.md).

---

## 4. The test checklist — operations on all 3 devices

Stages A–F cover the core; G adds multi-view rooms (#16a), H adds the
gamepad (#16b), and I adds the ROI quality plane (#16c). Do them in order
where possible — each builds on the previous. Expected results are in
*italics*. Tick them off as you go — this doubles as your soak-test report.

### Stage A — pipeline smoke (Windows only, 2 min)

| # | Operation | Expected |
|---|---|---|
| A1 | Server up, `--test-pattern` agent, open `http://localhost:8443/` in Edge | *Color bars + running clock within ~2 s* |
| A2 | Move mouse over the video | *`ack` counter in the stats line climbs* |
| A3 | Click, drag, scroll on the pattern | *No errors in either console* |

### Stage B — desktop control from Mac and phone (10 min)

Start the real desktop agent (§1.5), then:

| # | Device | Operation | Expected |
|---|---|---|---|
| B1 | Mac | Connect, watch the desktop | *HUD shows real fps (≈30) and kB/s climbing* |
| B2 | Mac | Move mouse, drag a window, two-finger scroll | *Cursor follows, window drags, page scrolls* |
| B3 | Mac | ⌨ grab, type text; WIN then click | *Text lands in remote apps; Start menu opens* |
| B4 | Mac | ⌘C / ⌘V into the remote Notepad | *Copy/paste works (⌘→Ctrl mapping)* |
| B5 | Phone | Connect | *Same desktop; letterboxing correct in portrait* |
| B6 | Phone | Tap, long-press, drag, scroll (wheel) | *Each gesture lands where the finger is* |
| B7 | Phone | Key strip: ESC, TAB, ENTER; type in text bar | *Keys + whole-line text arrive remotely* |
| B8 | Both | Watch the agent console while B1–B7 run | *`input_ack every 100` lines, no lost-seq spam* |

### Stage C — LDPlayer control (10 min)

Stop the desktop agent; start LDPlayer, then the `--ldplayer` agent (§1.6):

| # | Device | Operation | Expected |
|---|---|---|---|
| C1 | Mac | Connect | *Video shows ONLY Android content — no window frame/taskbar* |
| C2 | Mac | Play: tap, drag to scroll a list, pinch-zoom a photo/map | *Gestures reach the game; pinch works* |
| C3 | Phone | Same operations | *Same; taps land within a few px of the finger* |
| C4 | Phone | Key strip: WIN (→Home), ESC (→Back) | *Guest home screen / back navigation* |
| C5 | PC | Move/resize the LDPlayer window while streaming | *Crop follows within a second — no black edges* |
| C6 | PC | Run a portrait game (rotates the guest) | *Video re-frames to the new aspect within ~5 s* |
| C7 | Both | HUD fps + agent log `video: WxH -> N fps sent` | *≈30 fps at defaults; 60 with `--fps 60`* |

### Stage D — handover & resilience (5 min)

| # | Operation | Expected (current build) |
|---|---|---|
| D1 | Mac connected → phone taps Connect | **Multi-view (task #16a): both stay live now** — the agent answers both; each gets its own stream and input seq space. Input is last-writer-wins: whichever controller touched last owns the current gesture |
| D2 | Phone connected → Mac taps Connect again | *Same — Mac re-negotiates its own session; the phone's video never stops* |
| D3 | Ctrl+C the agent, restart it | *All controllers reconnect by themselves when the agent rejoins the room* |
| D4 | Close the phone tab, reopen the bookmark | *Back in control within seconds — closing/reopening only replaces that viewer's session* |
| D5 | (optional) Start the agent with `--token wrong` | *Rejected (`bad token`) — proves the room gate works* |

### Stage E — relay test on your Windows machine (the paused S1 task)

This is the mini-TURN soak you wanted to run locally — no VPS, no root:

| # | Operation | Expected |
|---|---|---|
| E1 | Terminal 3: `py tools/mini_turn.py --port 3478 --static-auth-secret abc123secret` | *Banner; stays quiet (it only logs activity)* |
| E2 | Stop the server (Ctrl+C); restart with relay config: `set OSLINK_TURN_URLS=turn:192.168.1.42:3478?transport=udp` then `set OSLINK_TURN_SECRET=abc123secret` then `py signaling_server.py` | *Banner prints `turn : turn:... (static-auth-secret)`* |
| E3 | Restart the agent (it auto-applies the announced ICE servers) | *Agent log: `server announced ice servers: ['turn:...']`* |
| E4 | `cd tests && py test_mini_turn.py` | *All 42 checks green — proves allocate/permission/channel-bind and that data really flows THROUGH the relay* |
| E5 | Connect from the phone and watch the stats pill | *On LAN it usually still says `host`/`srflx` (direct wins — that's correct). The relay path itself is proven by E4; the true cross-network check is Stage F* |

Report back E1–E5 results (especially any failures in E4) and we'll close
the paused task.

### Stage F — beyond the LAN (optional, when ready)

1. Make `<pc-ip>:8443` reachable from the internet (port-forward 8443/TCP
   on your router, or run the whole stack behind a VPN like Tailscale).
2. Phone on **mobile data** → same URL → connect.
3. *Expected: video flows; the stats pill likely shows `turn` when the
   mobile carrier blocks direct UDP — that's Stage E's relay doing its
   real job.* Then E1+E2 must be running, with
   `--external-ip <your-public-ip>` added to mini_turn if it's behind NAT.

### Stage G — multi-view rooms (task #16a, 5 min)

The agent now serves **many controllers at once** — Mac and phone can
both watch/control *simultaneously*. Each gets its own peer connection,
stream, and input-ack sequence space; all streams fan out from one shared
screen capture (so agent CPU grows per viewer, capture doesn't).

| # | Operation | Expected |
|---|---|---|
| G1 | Mac connected & streaming → connect the phone **without** touching the Mac | *Both show live video at the same time; Mac's stream never pauses when the phone joins* |
| G2 | Drag on the Mac, then immediately drag on the phone | *Both drags land — input is last-writer-wins (two controllers interleave like two local users; that's the documented design, not a race bug)* |
| G3 | Watch the agent console | *`2 viewer(s) live, streaming …` while both are connected; each viewer gets a `connected` line with its id* |
| G4 | Close the phone tab while the Mac keeps playing | *Mac's video keeps flowing (`viewer … gone — 1 watching`); the shared capture stops only when the last viewer leaves* |
| G5 | Connect a second Mac (or a new tab) and send 100+ rapid touches from two controllers at once | *Each controller's `input_ack` reports **its own** seq 100 — the two seq spaces never mix (agent-verified by `tests/test_multiview.py`)* |

### Stage H — gamepad (task #16b, 10 min)

Wire a Bluetooth/USB gamepad to a **controller** device — the pad is
mapped **on the agent**, so this works from the Mac browser, the phone
browser, or both at once. The wire format is the same XInput snapshot the
original app carries (`VirtualPadKeyEventReq`): bitmap + 2 triggers +
2 sticks.

**Important browser quirk:** Chrome/Safari only *expose* a gamepad after
you **press any button on it once** (anti-fingerprinting). Press A first,
watch the header — the `pad: N` tag flips on when the browser sees it.
iOS Safari does **not** support the Gamepad API at all; use the Mac or
an Android phone for this stage.

The agent picks the mapping itself (`--pad-profile`, default `auto`):
`android` when running with `--ldplayer` (buttons → Android
`KEYCODE_BUTTON_*` via ADB, so the guest/games see a controller), and
`desktop` otherwise (buttons → Windows keys, a generic WASD layout:
sticks+dpad → WASD/arrows, A → Space, B → Esc, LB/RB → Q/E, LT/RT → Z/C,
Back → Tab, Start → P).

| # | Operation | Expected |
|---|---|---|
| H1 | Connect the pad to the Mac (BT), open the controller page, press any pad button | *Header shows `pad: 1`; agent console stays quiet (no error)* |
| H2 | Desktop agent (no `--ldplayer`): open Notepad remotely, press A then release | *One space appears in Notepad — exactly one per press, no auto-repeat while held* |
| H3 | Hold the left stick up (or D-Up), then circle it | *A single `W` press-and-hold: key goes down once, stays down, releases only when the stick drops below the release threshold — no chatter at the diagonal crossings* |
| H4 | Squeeze the right trigger slowly, hold at half, release | *`C` fires once when passing ~25% and releases when you let go below ~12% — no machine-gun `C`s at a half-squeeze* |
| H5 | LDPlayer agent (`--ldplayer`): press A/B/X/Y + dpad inside a game | *The guest receives Android BUTTON_A/B/X/Y and DPAD events (games that show controller icons light up)* |
| H6 | Press Esc on the agent's own keyboard while pad keys are held | *Independent planes — pad and keyboard don't interfere* |
| H7 | Unplug/turn off the pad mid-hold (buttons held down) | *Agent releases every held key within a moment (`pad unplugged` path); nothing stays stuck* |
| H8 | Toggle `control: off` while holding a stick | *Same release — view-only mode zeroes the pad state; toggling back on re-sends on the next change* |
| H9 | Two viewers, one pad each (or one pad + one keyboard) | *Both inject (last-writer-wins, like Stage G); a viewer leaving releases only ITS held pad keys* |

*Notes:* the desktop table is a starting point — it lives in
`controlled/gamepad.py` (`DESKTOP_TABLE`), one dict, edit and restart the
agent. Sticks/triggers are mapped to keys via thresholds (no analog
passthrough): `input keyevent` has no analog axis, and SendInput has no
gamepad HID injection — both are documented limitations, same as the
original's keyboard-mapping feature in LDPlayer's own keymap tool.

### Stage I — ROI quality regions (task #16c, 5 min)

The "fovea patch plane": the agent crops the region under the pointer at
**native capture resolution** and sends it as JPEG patches on a dedicated
unordered datachannel; the browser composites them over the video for
~400 ms. The base video stream is untouched — this is pure upside on weak
links (`--max-width`-downscaled or low-bitrate streams benefit most, since
that's where the pointer region would otherwise be the blurriest). Zero
traffic when the pointer is idle (patches stop 2 s after the last move).

| # | Operation | Expected |
|---|---|---|
| I1 | Connect from the Mac, move the pointer slowly across small text (a file name, a menu) at a low bitrate (`--bitrate 1500` or `?bw=1500`) | *A sharp rectangle hugs the cursor — text inside it is crisper than the surrounding video; the rectangle follows the pointer* |
| I2 | Stop moving the pointer for ~2–3 s | *The sharp patch fades out (400 ms TTL); with the pointer parked the agent console shows no roi activity — silence when idle* |
| I3 | Whip the pointer across the screen fast | *Patches may lag behind then converge while you dwell — rate-capped at 12/s; no stutter on the video itself and typing stays responsive (the ordered input channel is never blocked by patch bytes)* |
| I4 | Two viewers (Stage G setup): each moves its own pointer | *Each viewer sees a fovea patch under ITS pointer — one RoiStream fans out to every viewer's roi channel* |
| I5 | Reload the page with `?roi=0` | *No overlay at all; video and control work exactly as before (opt-out works)* |
| I6 | Run the agent with `--no-roi` | *No roi datachannel is created; everything else identical (server-side kill switch)* |

*Notes:* patch size/quality are `--roi-size 320 --roi-qscale 3` by default
(~JPEG q90); the plane is codec-agnostic — it works identically over H.264
and H.265 (Stage H aside: gamepad frames and fovea patches share no state).
In LDPlayer mode the patch follows the in-guest pointer position exactly,
since normalized coords map 1:1 there.

### Quality knobs to experiment with (any stage)

* Agent side: `--fps 60 --bitrate 6000` (smooth), or `--max-width 1280
  --bitrate 2000` (weak Wi-Fi).
* Controller side, per bookmark: `?w=960&fps=30&bw=1500` (mobile data).
* HUD is the referee: if fps < target, the agent log line
  `video: WxH -> N fps sent` tells you whether capture or the network is
  the limiter.

---

## 5. When something breaks

| Symptom | First fix |
|---|---|
| Mac/phone page won't load | Windows Firewall prompt denied → re-allow Python; check same network; use `http://` not `https://` without TLS |
| *waiting for agent* forever | Room mismatch (`?room=` vs `--room`), or token mismatch after §1.7 — match both sides |
| Agent: *signaling server not reachable* | Server not started yet (it retries ~60 s) or wrong `--server` host |
| Black video on the Mac-agent path | Screen Recording permission missing → re-grant, restart agent |
| Taps do nothing (LDPlayer) | LDPlayer not *running* (only installed), or ADB port mismatch — see [SETUP_LDPLAYER.md](SETUP_LDPLAYER.md) troubleshooting |
| Taps feel offset (LDPlayer) | Running `--input adb*` without window crop → use `--ldplayer` or add `--window LDPlayer` |
| Video stutters | Lower `--fps`/`--bitrate` on the agent, or `?w=960&bw=1200` in the controller URL |
| UAC prompt freezes control | Expected — Secure Desktop blocks injection during elevation |

## 6. What to note down (results template)

For each stage, jot a line — this doubles as your soak-test report:

```
Device: Mac M1 / Safari 18 · Phone: Pixel 7 / Chrome 130 · PC: <cpu/gpu>
Stage B: fps HUD ~28-31, tap lag feels <100 ms, drag smooth
Stage C: pinch works in Maps; portrait letterbox correct
Odd: text bar dropped the first character once after reconnect
Stage D: both controllers stayed live; server restart took ~40 s to rejoin
Stage E: mini_turn 42/42 green; phone pill still host/srflx on LAN
Stage G: Mac+phone simultaneous; G4 phone-left did not disturb Mac video
Stage H: pad:1 tag; H2 single space; H7 unplug released everything
Stage I: fovea follows pointer at bw=1500; idle silence after ~2 s
```

Failures + the exact stage/item number are gold — paste them back and they
become fix-list items.

## 7. Known limitations — do NOT report these as bugs

| Behavior | Why it's expected |
|---|---|
| Two controllers typing at once interleave | multi-view input is last-writer-wins by design (#16a) — coordinate like two people at one keyboard |
| Gamepad sticks/triggers feel digital, not analog | they're mapped through thresholds onto keys — `input keyevent` has no analog axis and SendInput can't create a gamepad HID (documented in Stage H) |
| Pad invisible until a button is pressed | browser anti-fingerprinting — the page can only see pads after one interaction; iOS Safari has no Gamepad API at all |
| Agent CPU rises with each connected viewer | every viewer is its own encoder; capture is shared — close viewers you're not using |
| UAC prompt can't be clicked | Windows Secure Desktop blocks all injection (same as TeamViewer) |
| No right-click/hover in LDPlayer mode | a touchscreen has neither — by design |
| Phone on mobile data can't reach `192.168.x.x` | private LAN address — needs TURN/port-forward (Stage F) |
| ~40–60 s gap after server restart | agent's reconnect backoff |
| Video pauses when the emulator window is minimized | Windows stops painting minimized windows — keep it visible/restored |

## 8. Quick command reference

```bat
:: server (terminal 1)                     agent (terminal 2)
cd server                                  cd controlled
py signaling_server.py                     py agent.py --server ws://localhost:8443 --room demo --ldplayer
                                           :: desktop mode: same, no --ldplayer

:: relay (terminal 3, Stage E — optional)
py tools/mini_turn.py --port 3478 --static-auth-secret abc123secret

:: quality / tuning on the agent
py agent.py ... --ldplayer --fps 60 --bitrate 6000     :: smoother
py agent.py ... --ldplayer --fps 15 --max-width 1280 --bitrate 1500   :: weak PC/link
py agent.py ... --codec h265                           :: HEVC when the controller
                                                       :: offers it (Chrome 136+/Safari
                                                       :: on HEVC hardware); auto-falls
                                                       :: back to H.264 otherwise

:: controller URL (Mac / phone / PC browser)
http://<pc-ip>:8443/?room=demo            :: default quality
http://<pc-ip>:8443/?room=demo&w=960&fps=30&bw=1500    :: light mode
```
