# The 3-device test guide — Windows (controlled) + Mac & phone (controllers)

*Everything you need to set the rig up from zero and then test it properly,
in order, on all three devices. Companion to `SETUP_WINDOWS.md`,
`SETUP_LDPLAYER.md`, `SETUP_MAC.md`, `SETUP_ANDROID.md` (which stay the
per-topic deep-dives). This is the playbook for your local test run.*

---

## The rig

```
                 ┌────────────────────────────────────────────┐
                 │  WINDOWS PC (the controlled machine)        │
                 │  · LDPlayer 9 running an instance           │
                 │  · signaling server  →  http://<pc-ip>:8443 │
                 │  · agent (--ldplayer or desktop mode)      │
                 └───────────────┬────────────────────────────┘
                                 │ same Wi-Fi (LAN)
              ┌──────────────────┴──────────────────┐
              │                                     │
        ┌─────▼─────┐                         ┌─────▼─────┐
        │   MAC    │                         │   PHONE   │
        │ (browser │                         │ (browser  │
        │controller)│                        │controller)│
        └───────────┘                         └───────────┘
```

Three facts to keep straight while testing:

1. **Windows plays both roles**: it runs the *signaling server* (the
   meeting point, also serves the controller web page) and the *agent*
   (the thing being watched and driven).
2. **Mac and phone are just browsers** — nothing is installed on them.
   Each one opens the same link: `http://<pc-ip>:8443/?room=demo`.
   That link **is** the pairing: room name + token is the whole identity
   system (the original used an LDPlayer account instead).
3. **One controller at a time** (current design): if the Mac is connected
   and the phone joins, the phone *replaces* the Mac. Test sequentially,
   and test the handover deliberately (Phase 4). True simultaneous
   multi-view is backlog task #16.

---

## Part 1 — Windows setup (do this first, ~10 minutes)

### 1.0 Prerequisites

| Need | How to check |
|---|---|
| Windows 10/11 x64 | — |
| Python 3.10+ | `py --version` (if missing: python.org installer, **tick "Add python.exe to PATH"**, reopen terminal) |
| LDPlayer 9 installed | `C:\LDPlayer\LDPlayer9\ldconsole.exe` exists |

### 1.1 Get the code

```bat
git clone https://github.com/kn1ght073/oslink-replica.git
cd oslink-replica
```

(No git? GitHub → Code → Download ZIP, extract, `cd` inside.)

### 1.2 Start LDPlayer

Launch **at least one emulator instance** from the LDPlayer window and let
it fully boot (the agent needs the instance running before it starts).
Note which game/app you'll use for tests — pick something touch-heavy,
e.g. any game with drag + pinch, or just the home screen + Settings app.

### 1.3 Terminal 1 — signaling server

```bat
cd server
py -m pip install -r requirements.txt
py signaling_server.py
```

You should see the banner (`web controller : http://localhost:8443/`,
`token : changeme-dev-token`). Leave it running.

- Allow Python inbound on 8443 when Windows Firewall asks (private
  networks is enough), or run once as admin:
  `netsh advfirewall firewall add rule name="oslink" dir=in action=allow protocol=TCP localport=8443`
- Also expect a firewall prompt for Python **UDP** later when the agent
  starts (that's the WebRTC media) — allow it.

### 1.4 Terminal 2 — the agent (controlled side)

```bat
cd controlled
py -m pip install -r requirements.txt
py agent.py --server ws://localhost:8443 --room demo --ldplayer
```

`--ldplayer` = the OSLink-like mode: video is the **Android content only**,
taps land **inside the guest** (real multi-touch). Drop the flag to share
the whole Windows desktop instead (desktop mode uses `SendInput`).

Expected console lines: `ldconsole` found the instance, `joined room 'demo'`,
and later `answered offer from … — waiting for media`.

### 1.5 Know your addresses

```bat
ipconfig
```

Find **IPv4 Address** under your Wi-Fi/Ethernet adapter, e.g.
`192.168.1.42` — that's `<pc-ip>` below. The phone and Mac must be on the
**same Wi-Fi** for LAN testing.

### 1.6 Sanity check before involving other devices

On the Windows PC itself, open **http://localhost:8443/?room=demo** in
Edge/Chrome. You should see the emulator's Android screen streaming within
a couple of seconds, with a stats HUD (`WxH · fps · kB/s`) in the header
reading ~30 fps. Tap the video — the taps should land in the emulator.

*If you want the fastest possible no-LDPlayer sanity check first:*
run the agent with `--test-pattern` (moving color bars, no screen needed) —
it proves signaling + video + input with zero moving parts.*

---

## Part 2 — Mac setup (controller seat, ~1 minute)

Nothing to install. Requirements: Safari 16+/Chrome/Edge/Firefox, on the
same Wi-Fi as the PC.

1. Open `http://<pc-ip>:8443/?room=demo` (e.g. `http://192.168.1.42:8443/?room=demo`).
2. The page connects, shows *waiting for agent* briefly, then **streams**
   the emulator screen.
3. Note the HUD: video size, live fps, kB/s.

Mac-specific controls in the page:

| Control | What it does |
|---|---|
| **⌨ grab** (header) | toggle to send your physical keyboard to the remote — printable chars arrive as text (layout/IME-correct), key combos as key events |
| **⌘→Ctrl** (header, Mac default ON) | maps ⌘ to the remote Ctrl, so ⌘C/⌘V/⌘Tab arrive as Ctrl+C/Ctrl+V/Ctrl+Tab |
| **⛶ full** | fullscreen the video |
| **ESC/TAB/ENTER** (footer strip) | single key taps |
| **WIN/CTRL/ALT** (footer strip) | *sticky* modifiers — press one, then click, to build e.g. ctrl-click |
| **text box** (footer) | type a line, press Enter → sent as text through the guest IME |
| **🖱 control** (footer) | view-only toggle — disables input injection |

Trackpad: two-finger scroll = wheel. Click = left, right-click = right.

## Part 3 — Phone setup (controller seat, ~1 minute)

Same Wi-Fi as the PC. Open the same link in Chrome/Safari/Firefox:

```
http://<pc-ip>:8443/?room=demo
```

Tips:

- **Rotate to landscape** — the emulator's screen is landscape; you'll use
  the display much better.
- Everything is touch-native here: tap, long-press, drag, swipe,
  **two-finger pinch** and multi-touch all get sent as the full pointer set.
- The same footer strip (ESC/TAB/ENTER/WIN/CTRL/ALT + text box) is there.
- If the page sits on *waiting for agent*, check room name + Wi-Fi + that
  the agent is still running on the PC.

---

## Part 4 — The test checklist

Work through the phases **in order** — each builds on the last. Check the
boxes as you go and note anything odd (that's the feedback to report back).
Every item says which device you're holding.

### Phase 0 — Smoke test (on Windows itself)

- [ ] Server banner appears, `curl http://localhost:8443/api/health` answers
- [ ] Agent joins room `demo` (console line)
- [ ] `http://localhost:8443/?room=demo` on the PC shows **streaming** within ~5 s
- [ ] HUD reads ~30 fps; moving content (scroll a game/app) updates smoothly
- [ ] Tap the video on the PC → the tap lands in the emulator

### Phase 1 — Mac as controller, desktop mode (whole Windows screen)

First re-run the agent **without** `--ldplayer` (share the whole desktop):

```bat
py agent.py --server ws://localhost:8443 --room demo
```

On the Mac:

- [ ] Video shows the Windows desktop (taskbar visible), ~30 fps, < 1 s behind
- [ ] **Click**: open the Start menu; click an app icon
- [ ] **Right-click**: context menu appears on the desktop
- [ ] **Drag**: move a window by its title bar
- [ ] **Wheel/trackpad**: scroll a long page in a browser on the PC
- [ ] **Grab keyboard**: toggle ⌨ grab, open Notepad on the PC, type a
      sentence — text lands correctly, including punctuation
- [ ] **Shortcuts with ⌘→Ctrl on**: ⌘C / ⌘V in Notepad; ⌘Tab switches windows
- [ ] **Sticky keys**: press WIN then click → Start menu opens on the PC;
      CTRL then click → multi-select files in Explorer
- [ ] **Key strip**: ESC closes the Start menu; TAB moves focus; ENTER opens selection
- [ ] **Text bar**: type a line + Enter → arrives as one text paste
- [ ] **View-only toggle**: 🖱 control off → clicks do nothing on the PC;
      on again → they do
- [ ] **Quality URL**: reload with `?w=960&bw=1200` → HUD shows lower
      width/bitrate, video still smooth
- [ ] **Reconnect**: close the tab, reopen → streaming resumes within ~5 s

### Phase 2 — Mac as controller, LDPlayer mode (the core experience)

Back on Windows, `Ctrl+C` the agent and restart **with** `--ldplayer`
(and LDPlayer running):

```bat
py agent.py --server ws://localhost:8443 --room demo --ldplayer
```

On the Mac:

- [ ] Video is **Android content only** — no window frame, no taskbar, no desktop
- [ ] **Tap accuracy**: tap the four corners + center of app icons — every
      tap lands exactly under the cursor
- [ ] **Drag**: scroll the app drawer with a click-drag; pull down the
      notification shade from the top
- [ ] **Wheel** over the video → scrolls the Android UI (short swipe emulation)
- [ ] **Key strip semantics**: WIN → Home, ESC → Back, ENTER/TAB work
- [ ] **Text bar**: type into an Android search box → arrives via IME path
- [ ] **Rotate test**: in LDPlayer, rotate a portrait game/app → within ~5 s
      the video re-frames to the new aspect
- [ ] **Move/resize the LDPlayer window on the PC** while streaming → the
      crop follows live
- [ ] HUD: ~30 fps sustained while a game animates

*(Pinch/multi-touch can't be tested from a Mac trackpad — that's Phase 3.)*

### Phase 3 — Phone as controller

On the phone (same Wi-Fi, agent still in `--ldplayer` mode):

- [ ] Landscape: video fills the screen edge-to-edge, letterboxed correctly
- [ ] **Tap**: tap small app icons — accuracy holds (normalized coords)
- [ ] **Long-press** on the home screen → wallpaper/widgets menu appears
- [ ] **Drag/swipe**: scroll a long list with a flick, with momentum
- [ ] **Two-finger pinch**: zoom in/out in Maps or any zoomable app
- [ ] **Two-finger gestures**: two-finger swipe/rotate in a game that uses it
- [ ] **Key strip + text bar** on phone: same checks as Phase 2
- [ ] **Portrait**: rotate the phone — video letterboxes, input still accurate
- [ ] **Backgrounding**: switch apps, come back after ~30 s → video either
      resumes or a reload fixes it (note which)
- [ ] **Quality on the small screen**: reload with `?w=960&bw=1500` —
      visibly lighter stream, same responsiveness

### Phase 4 — Handover & robustness (all three devices)

- [ ] **Mac → phone handover**: Mac streaming, then phone opens the same
      URL → phone takes over (agent logs `replacing existing session`);
      Mac's page goes idle. This is expected today — confirm it's graceful
      (no crash, Mac shows waiting state)
- [ ] **Phone → Mac handover**: reverse direction works the same
- [ ] **Agent restart**: `Ctrl+C` the agent on the PC, restart it → the
      current controller reconnects automatically
- [ ] **Server restart**: `Ctrl+C` terminal 1, restart → agent re-joins
      within ~60 s, controller page needs a reload (note the delay)
- [ ] **Network blip**: phone Wi-Fi off for 10 s, back on → note whether
      the session survives or a reload is needed
- [ ] **Bad token** (optional): start the agent with `--token wrong` → it
      is rejected (`bad token`) — proves the gate works

### Phase 5 — Optional: cross-network / TURN soak (task S1, still local)

This is the paused soak test — only if you want to go beyond same-Wi-Fi:

- [ ] Phone on **mobile data** (Wi-Fi off) opens the LAN URL → expected to
      fail to reach the PC (private address) — this proves you need either
      a port-forward/VPN or a TURN relay for true remote play
- [ ] Follow `docs/SETUP_TURN.md` §7: run `tools/mini_turn.py` on the PC
      (`--external-ip <pc-ip>`), restart the server with
      `--turn-url turn:<pc-ip>:3478 --turn-secret <secret>`, repeat Phases
      2–3 over mobile data through the relay; note fps/latency vs LAN
- [ ] (Alternative to mini_turn: coturn binary the same way, §1–§6 of the guide)

---

## What to note down (results template)

For each phase, jot:

```
Device: Mac M1 / Safari 18 · Phone: Pixel 7 / Chrome 130 · PC: <cpu/gpu>
Phase 2: fps HUD ~28-31, tap lag feels <100 ms, drag smooth
Odd: text bar dropped the first character once after reconnect
Phase 3: pinch works in Maps; portrait letterbox correct
Phase 4: handover replaces cleanly; server restart took ~40 s to rejoin
```

Failures + the exact phase/item number are gold — paste them back into the
chat and they become fix-list items.

## Known limitations you should NOT report as bugs

| Behavior | Why it's expected |
|---|---|
| Second controller kicks the first | one-session design (backlog #16 multi-view) |
| UAC prompt can't be clicked | Windows Secure Desktop blocks all injection (same as TeamViewer) |
| No right-click/hover in LDPlayer mode | a touchscreen has neither — by design |
| Phone on mobile data can't reach `192.168.x.x` | private LAN address — needs TURN/port-forward (Phase 5) |
| ~40–60 s gap after server restart | agent's reconnect backoff |
| Video pauses when the emulator window is minimized | Windows stops painting minimized windows — keep it visible/restored |

## Quick command reference

```bat
:: server (terminal 1)                     agent (terminal 2)
cd server                                  cd controlled
py signaling_server.py                     py agent.py --server ws://localhost:8443 --room demo --ldplayer
                                           :: desktop mode: same, no --ldplayer

:: quality / tuning on the agent
py agent.py ... --ldplayer --fps 60 --bitrate 6000     :: smoother
py agent.py ... --ldplayer --fps 15 --max-width 1280 --bitrate 1500   :: weak PC/link

:: controller URL (Mac / phone / PC browser)
http://<pc-ip>:8443/?room=demo            :: default quality
http://<pc-ip>:8443/?room=demo&w=960&fps=30&bw=1500    :: light mode
```
