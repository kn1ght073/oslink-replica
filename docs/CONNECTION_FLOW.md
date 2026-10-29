# How the connection works — the original OSLink and this replica

This document is the full answer to *"how does the app work — how does it
connect the PC and the phone, and how does it access LDPlayer?"* It covers
the original product (reconstructed from the Android APK, the Windows
installer, and the user's live logs — see `OSLINK_WINDOWS_ANALYSIS.md` and
the audit PDF for the raw evidence) and then the same walk-through for this
replica, so the two can be compared line by line.

---

## 1. The original OSLink, end to end

There are always exactly **three parties**: the **phone app** (Android or
iOS), the **PC client** (`ldremote.exe` inside `C:\LDPlayer\OSLink\`), and
**LDPlayer's cloud backend**. Nothing ever connects directly to your
machine's IP — the account backend is what introduces the two ends to each
other, and a relay/RTC cloud carries the traffic.

### 1.1 Identity — one LDPlayer account, Google is just a login button

Both apps (phone and PC) log into the **same LDPlayer account**:

* The PC client renders a small webview (`LDLoginFrame`, miniblink/CEF)
  pointing at `usersdk.ldmnq.com`. You can sign in with a password, a QR
  code, or **"Login with Google"** — Google is a *third-party identity
  provider* (`LDLoginManager::LoginThird` → `/user/hwpcLogin`), not a
  participant in the connection. After the OAuth handshake the backend
  issues its own **JWT `loginKey`**, which the client stores for
  `autoLogin`.
* The phone app does the same with the same account (Google or otherwise).

**"Linking the PC and the phone" therefore means: both ends presented the
same account identity.** There is no pairing code and no cable.

### 1.2 Pairing — the account's device list

* The PC registers itself as a device on the account:
  `/rcmnq/regDevice` with a hardware fingerprint
  (`MAC|MachineGuid|Serial|Board`) → the backend returns an `rcmac`
  device id.
* The phone fetches the account's devices with `/rcmnq/list` — that is
  literally the machine list you see in the app. Tap one, and
  `/rcmnq/selectRcmnqNetGateway` + a push notification
  (`/rcmnqMPush/pushMsgToMobileb`) bring both ends into the same session.

### 1.3 Session bring-up — control plane

Both sides open a persistent **TCP relay** connection to an LDPlayer
gateway (Alibaba Cloud in the captured logs). The framing is the same
72-byte-header protobuf envelope seen in the Android app: RSA-wrapped
AES-128-CBC (hardcoded IV `1269571569321021`), `msgId=1` for auth and
`msgId=10001` for the `LD.Msg` business messages. On the PC this client is
a **libuv `TcpClient`** in C++ — the exact mirror of Android's Netty
client, same protocol. The relay answers with
`LD.AirControlConnectRes{streamId, controlStreamID, msgStreamId}` — the
IDs the media plane will use.

### 1.4 Media plane — ZEGO RTC, not WebRTC

OSLink does not run its own media stack: it embeds the **ZEGO Express
SDK** (commercial RTC). Both peers log into the same ZEGO room
(appid `1167914989`, room id derived from the session, e.g.
`2098660130535403521`) and:

* the PC **publishes** an H.264 stream on the *aux* (screen-capture)
  channel — frames come from its own `capture.exe` (NVENC when the GPU
  supports it, as on the user's GTX 1650 Ti), and
* the phone **subscribes** and renders, while the input plane (below)
  flows the other way on the *ordered control stream* (stream id `7` in the
  logs — matching the Android `controlStreamID`).

### 1.5 Input plane

Every touch on the phone becomes a `LD.MultiTouchReq` on the control
stream: **normalized [0,1] coordinates in video space**, the full active
pointer set, monotonic `seq`. Keys arrive as `ScanCodeReq` (Windows
scancodes), `VirtualKeyEventReq`, IME text as `ImeStringReq`, clipboard as
`ImeClipboardReq`. The PC acknowledges with `MultiTouchRsp` every 100
events, including a *lost-sequence list* — a lightweight reliability layer
for a stream that is otherwise fire-and-forget.

### 1.6 How it accesses LDPlayer specifically — the two control paths

This is the key part. **The PC client contains both control profiles, and
picks per session:**

**Path A — "control LDPlayer" (the emulator profile).** When the phone
connects to a *player* device, the client uses the **embedded scrcpy
fork** (`bin/ac_server`, package `com.wujie.aircontrol`) over the
emulator's **ADB interface**:

* video: scrcpy grabs the guest's framebuffer directly over ADB — no
  GDI/DXGI desktop capture, no title bar, no other windows, perfectly
  synced with the guest;
* input: touch events are **injected inside the Android guest** as real
  `evdev` events — that is why multi-touch, pinch and drag "just work"
  and why taps never miss because of focus or mouse acceleration;
* keyboard/text likewise go through the guest's input framework.

The signed kernel drivers (`LdVKbd.sys`, `LdVMou.sys`, `LdScpVBus.sys`)
are still installed by the installer but are used by the *computer*
profile; the emulator profile does not need them.

**Path B — "control Computer" (the desktop profile).** When the phone
connects to the machine itself, the client instead:

* captures the whole desktop (`capture.exe` MonitorCapture + OBS
  `win-capture.dll`),
* injects input as **virtual HID devices at kernel level**
  (`LdVKbd`/`LdVMou` virtual keyboard/mouse, installed by `devcon` with
  the `driverPreWin10` set on older systems) — kernel-level so it works
  even against anti-cheat-protected games and UAC prompts,
* and streams with the same ZEGO aux publish.

The two "versions" the user found (LDPlayer-specific vs normal Windows)
are therefore **one binary, two profiles** — selected by the device type
the phone tapped.

---

## 2. The replica, end to end

The replica reproduces the same three-plane architecture with open
components (aiohttp + aiortc + browser WebRTC), minus the proprietary
account backend — pairing is a **room id** on a tiny signaling server, and
media is **P2P WebRTC** (H.264, `zerolatency`, 30 fps default) instead of
ZEGO's cloud.

```
 phone (any browser)                     signaling server :8443
 ┌──────────────────┐    join/sdp/ice    ┌──────────────────────┐
 │ web/controller   │◄──────────────────►│ server/signaling_*.py│
 │ (or Android app)│                    └──────────┬───────────┘
 └────────┬─────────┘                               │ join/sdp/ice
          │ WebRTC: H.264 video ↓ (P2P/TURN)   ordered datachannel (input) ↑
 ┌────────▼─────────┐                               │
 │ controlled/agent.py ─────────────────────────────┘
 │  capture thread → aiortc H.264 → SRTP
 │  input: SendInput / pyautogui / xdotool      (desktop profile)
 │       or ADB → Android guest evdev/tap       (LDPlayer profile)
 └──────────────────┘
```

### 2.1 Pairing (the replica's "account")

1. Start the signaling server anywhere reachable — the Windows PC itself
   is the usual choice (`python server/signaling_server.py`, port 8443).
   It also *serves the web controller* on the same port, so the phone
   needs no app: open `http://<pc-ip>:8443/?room=demo`.
2. Start the agent on the machine to be controlled:
   `python agent.py --server ws://<pc-ip>:8443 --room demo`.
3. The phone's browser and the agent meet in the room; the browser
   creates the WebRTC offer (recv-only video + `control` datachannel),
   the agent answers, ICE/STUN handles NAT, and media flows **directly
   peer-to-peer** — the server never touches it.

The Android app (`controller/`) is a native alternative to the browser
with the same protocol if you want an installable controller.

### 2.2 Media plane (video)

* A **dedicated capture thread** owns its own `mss` instance, grabs at up
  to 90 Hz, and always keeps only the **newest** frame — a slow encoder
  can never build latency (latest-slot, not a queue).
* Frames pass to PyAV as **bgra**; swscale does colorspace conversion and
  any downscale in C. `recv()` paces the track at the target fps
  (default **30**, `--fps` up to 60) with capture-timestamp pts.
* The encoder is libx264 `zerolatency` Baseline; aiortc's 1 Mbps default
  is patched to **4 Mbps** (`--bitrate`), and the exact value is applied
  to the negotiated sender via the same knob aiortc's REMB handler uses.
* The controller can request lower quality in its URL (`?w=1280&fps=30&bw=2500`);
  the agent clamps it against its own limits. The stats HUD shows the
  live `framesDecoded` rate so 30 fps is verifiable on the phone.

### 2.3 Input plane

The web controller normalizes every pointer to **[0,1] in video space**
(letterbox-aware, like the original's `TouchOverlay`), batches the full
active pointer set with a monotonic `seq`, and sends it over the ordered
datachannel. The agent denormalizes to pixels and injects with the OS
native API — `SendInput` (Windows), `pyautogui` (macOS), `xdotool`
(Linux/X11). Wheel, key (Windows VK), IME text and a key strip
(ESC/TAB/ENTER/WIN/CTRL/ALT) all work, and the agent replies with
`input_ack` every 100 events including a lost-sequence list — the same
reliability contract as `MultiTouchRsp`.

**Framing (v1 JSON, v2 protobuf).** By default messages are JSON text
frames — human-readable and debuggable. The hello can offer `"pb": true`,
and both sides then switch to binary `rc.Msg` protobuf frames
(`proto/remotecontrol.proto`, codec `controlled/rcpb.py` + the byte-identical
JS mirror in `web/index.html`) — same messages at roughly a third of the
size and far cheaper to encode/decode at 60 Hz. Both sides accept both
formats on every message, so old agents/controllers negotiate down to JSON
transparently. `tests/test_proto.py` proves the two codecs byte-identical.

**Gamepads** ride the same channel as `GAMEPAD` messages — one XInput
snapshot (button bitmap + two analog triggers + four thumb axes), the same
shape as the original's `VirtualPadKeyEventReq`. The browser quantizes
(1/32 stick steps, 16 trigger steps) and sends **only on state change**,
so a still pad costs nothing. The agent diffs snapshots per pad and injects
only transitions; sticks and triggers pass through Schmitt triggers into
the key plane (android `KEYCODE_BUTTON_*`/DPAD in LDPlayer mode, a WASD
table on the desktop — `controlled/gamepad.py`, `--pad-profile`). A pad
that vanishes (or a controller that disconnects mid-hold) has its keys
released immediately — nothing sticks.

### 2.4 LDPlayer access in the replica

`--ldplayer` reproduces the original's emulator profile with the same
mechanism — **ADB into the Android guest** — implemented in
`controlled/ldplayer.py`:

| Original (exe) | Replica |
|---|---|
| embedded scrcpy fork `ac_server` over ADB | ADB to `127.0.0.1:5555` (autodetected via `ldconsole list2`) |
| scrcpy guest framebuffer grab | `mss` crop of the LDPlayer **window client rect**, refreshed every grab, **fitted to the guest aspect** (`wm size`) so the video contains only the Android content |
| guest evdev injection | `AdbEvdevTouch`: batched `sendevent` lines on the guest's `/dev/input/eventX` (type-B slot protocol parsed from `getevent -pl`) — real multi-touch at up to ~60 Hz |
| guest keyboard/text | `input keyevent` (VK→Android keycode map) and `input text` |
| — | `AdbInputTouch` fallback: `input tap`/`input swipe` (single pointer, works anywhere) |
| virtual-HID drivers for the desktop profile | `SendInput` (the same profile switch the original does) |

Because coordinates are mapped **normalized video → guest `wm size`
pixels → evdev ABS units**, taps land exactly where the finger lands in
the browser, independent of window size, DPI or letterboxing.

---

## 3. Correspondence table (original ↔ replica)

| Plane | Original OSLink | Replica |
|---|---|---|
| Identity | LDPlayer account, Google as IdP (`hwpcLogin`), JWT `loginKey` | room id on the signaling server (token-authed) |
| Device discovery | `/rcmnq/regDevice` + `/rcmnq/list` | join/announce in the room |
| Session bring-up | gateway select + libuv TCP relay, RSA/AES envelopes | WebSocket signaling, SDP offer/answer relayed verbatim |
| Media | ZEGO Express RTC (appid 1167914989), NVENC aux publish | WebRTC P2P (aiortc ⇄ browser), H.264 zerolatency, 30 fps default |
| Video source (PC) | `capture.exe` / OBS win-capture | `mss` capture thread (bgra → swscale) |
| Video source (LDPlayer) | scrcpy framebuffer over ADB | window crop fitted to guest aspect |
| Input transport | ZEGO ordered control stream (`controlStreamID`) | ordered `RTCDataChannel` ("control") |
| Input framing | `LD.Msg` protobuf envelope | v2: same idea — `rc.Msg` protobuf (`rcpb.py`); v1 JSON fallback auto-negotiated |
| Input semantics | `MultiTouchReq` [0,1] + full pointer set + seq, `MultiTouchRsp` every 100 | same message shape (JSON), same ack/lost-list contract |
| Injection (desktop) | `LdVKbd`/`LdVMou` kernel virtual HID | `SendInput` / `pyautogui` / `xdotool` |
| Injection (LDPlayer) | guest evdev via scrcpy fork | guest evdev via ADB `sendevent` |
| Push/wake | `/rcmnqMPush/pushMsgToMobileb` | (not needed — browser reconnect loop) |

## 4. Performance notes

* The capture thread and the encoder are decoupled by the latest-slot, so
  the *video rate is the encoder's*, not the capture's — the agent logs
  `video: WxH -> N fps sent` every 5 s, and the phone HUD shows the
  decode rate.
* 1080p30 fits in 4 Mbps comfortably; on weak PCs prefer
  `--max-width 1280 --bitrate 2000`, and let the phone drop the request
  via URL (`?w=960&bw=1200`) when on mobile data.
* Input is ~1 KB/s and independent of video quality — the datachannel
  stays instant even when video is throttled.
