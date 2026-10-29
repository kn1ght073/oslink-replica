# PROGRESS — task tracker & session-resume manual

> **Purpose of this file.** The development assistant's sandbox/memory can be
> reset at any time. This file is the single source of truth for *what is
> done, what is next, and how to resume*. It is committed together with every
> meaningful change, so the state survives resets.

**Last updated:** 2026-10-29 18:30 UTC · HEAD at update: this commit

---

## 0. Resume procedure (read this first after a reset)

1. **Re-clone the repo** (token comes from the user; never commit it):

   ```bash
   cd /home/z/my-project
   rm -rf oslink-repo
   git clone https://<TOKEN>@github.com/kn1ght073/oslink-replica.git oslink-repo
   ```

2. **Read, in this order:**
   - `git log --oneline -20` — what landed recently
   - `PROGRESS.md` (this file) — task status
   - `README.md` — what the project *is*
   - `docs/CONNECTION_FLOW.md` — architecture, original vs replica

3. **Reinstall the environment** (see §4 below).

4. **Re-arm the 5-minute auto-commit cron** (see §5 below) — sandbox resets
   also wipe scheduled jobs.

5. **Continue** with the first unchecked item in §2.

**Golden rule:** commit + push every ~5 minutes of work (small, themed
commits are fine). Uncommitted work is lost work.

---

## 1. What this project is

An open-source WebRTC replica of OSLink (LDPlayer WuJie, v1.3.16.21) —
remote screen share + remote control — reverse-engineered from the Android
APK and the Windows installer. Controlled agent (Python) streams
H.264 video to a browser/Android controller and injects mouse/keyboard
input over an ordered datachannel. Full architecture:
`docs/CONNECTION_FLOW.md`.

---

## 2. Task status

### ✅ Done (committed)

| # | Task | Commit | Notes |
|---|------|--------|-------|
| 1 | Android APK reverse-engineering audit (14-page PDF) | `4ab0902` | `docs/OSLink_RE_Audit_and_Replication_Blueprint.pdf` — protocol, crypto, ZEGO plane |
| 2 | Clean-room replica: signaling server + web controller + agent | `4ab0902` | WebRTC video, ordered-DC input plane, normalized coords, seq/ack loss detection |
| 3 | Android Studio controller project (Kotlin + google-webrtc) | `4ab0902` | `controller/` |
| 4 | Test suite (87 checks incl. real-WebRTC e2e) | `4ab0902` | `tests/run_all.sh` |
| 5 | Windows exe deep-dive: installer anatomy, Google/LDPlayer account pairing (`hwpcLogin`), libuv relay, ZEGO session, virtual-HID, scrcpy-fork path | `e15bb93` | `docs/OSLINK_WINDOWS_ANALYSIS.md` |
| 6 | RE tooling: LimeWire E2E link downloader, ZEGO avlog XOR decoder, PE/7z/fingerprint extraction | `e15bb93` | `tools/limewire-dl`, `tools/zego-log-decode`, `tools/oslink-bin` |
| 7 | 30 fps video pipeline (dedicated capture thread, latest-slot, encoder tuning → was ~10 fps) | `689bfe0` | `agent.py`: `--fps 60`, `--bitrate 4000`, quality-hint URLs |
| 8 | LDPlayer mode: ADB evdev multi-touch injection inside guest + window-cropped capture | `689bfe0` | `controlled/ldplayer.py`, `--ldplayer` |
| 9 | Docs: end-to-end connection-flow deep-dive (original ↔ replica table) | `81f5bf7` | `docs/CONNECTION_FLOW.md` |
| 10 | Docs: LDPlayer quickstart + macOS/Windows guide refresh | `81f5bf7` | `docs/SETUP_LDPLAYER.md` etc. |
| 11 | Persistent task tracker (this file) + auto-commit cron procedure | `4fba366` | `PROGRESS.md` |
| 12 | **wss/TLS signaling** — server `--tls-cert/--tls-key` (https+wss same port), agent `--tls-ca` pinning + `--tls-insecure`, constant-time token compare (hmac), TLS e2e test (9 checks: pinned/untrusted/bad-token/full WebRTC over wss) | `1f66ab4` | suite went 87 → 96 |
| 13 | **TURN relay support** — signaling server announces coturn static-auth-secret credentials per join (`welcome.ice_servers`, OSLINK_TURN_URLS/SECRET/TTL or `--turn-url/--turn-secret`); agent auto-applies + `--ice-server/--turn-user/--turn-pass` manual override (inline `turn:user:pw@host`); web + Android apply welcome config automatically; `docs/SETUP_TURN.md` (coturn, Docker, external-ip, denied-peer-ip, verification, bandwidth math) | `36a6b92` | suite went 96 → 113 |
| 13b | **mini-TURN relay data plane** — `tools/mini_turn.py`: pure-Python RFC 5766 TURN server on aioice's STUN codec (long-term creds, coturn REST static-auth-secret mode, allocate/refresh, per-IP permissions, channel-bind, bidirectional ChannelData, RFC 5389 retransmission-response cache, allocation reaper, relay-port-range); `tests/test_mini_turn.py` (42 checks) proves at protocol level: 401/438 dance, unknown-user/wrong-creds/realm rejection, TCP→442, unpermitted send dropped, Data indications + ChannelData both ways, retransmitted ALLOCATE replays original response, channel-rebind-to-other-peer→400, expiry reaping, relay-port range, **signaling-server-minted credentials authenticate + a real aioice client relays through it**; `run_all.sh` now also runs test_turn.py (was missing); SETUP_TURN.md §7 (mini-turn) + §8 (aiortc first-TURN-only caveat, client dedup precedence) | `1580efc` | suite went 113 → 155 |
| 14 | **Binary control channel (protobuf)** — `controlled/rcpb.py`: dependency-free proto3 codec for `proto/remotecontrol.proto` (rc.Msg envelope, oneof body, proto3 default-omission with ONE exception: Key.down is always on the wire because the JSON plane defaults it true — omitted false would turn key releases into presses); negotiation: JSON hello carries `"pb":true` → agent flips to binary (old agents/controllers silently stay JSON; both sides accept both formats per message); agent datachannel now dispatches string=JSON / binary=rc.Msg and replies in kind; `web/index.html` ships a byte-identical JS codec (touch frame 167 B JSON → 48 B pb); `tests/test_proto.py` (71 checks): varints, all-type roundtrips, default-fill semantics, packed+unpacked repeated, unknown field/type skip, malformed→None, golden hand-derived frames, InputHandler on pb dicts (key-up regression!), loss detection, **node-verified byte-identical Python↔JS interop**; .proto extended (Pointer.button enum, Hello quality hints mw/fpsHint/bwBps) | this commit | suite went 155 → 226 |
| 15d | **Docs: ELI10 explainer** — `docs/ELI10_HOW_IT_WORKS.md`: how LDPlayer's screen gets captured (framebuffer/scrcpy-inside-the-guest vs window-crop), squished (H.264), carried (signaling/STUN/TURN vs ZEGO), and how taps travel back (normalized coords, protobuf, evdev injection) — everything explained to a 10-year-old, with a kid-words→grown-up-words table | this commit | answers the user's "how does it capture LDPlayer" question |
| 15e | **Docs: 3-device test guide** — `docs/TESTING_GUIDE_3_DEVICES.md` (canonical; earlier draft `TESTPLAN_3DEVICES.md` merged into it and removed this commit): complete Windows (server+agent+LDPlayer) → Mac → phone setup walkthrough + staged test checklist A–F (smoke, desktop mode, LDPlayer mode, handover/robustness, mini-TURN soak = task S1, beyond-LAN) + results template + known-limitations table + command reference | this commit | the playbook for the user's local test run |
| 15 | **H.265 option** — `controlled/h265.py`: aiortc has no native HEVC, so the module registers `video/H265` (+rtx) into `aiortc.codecs.CODECS["video"]` (next free dynamic PT; aiortc's `is_codec_compatible` matches HEVC by name+clockrate so browser fmtp variants all negotiate), patches the encoder/decoder/depayload dispatchers in `aiortc.codecs` + `rtcrtpsender`/`rtcrtpreceiver`; `H265Encoder` = PyAV libx265 (ultrafast+zerolatency, even-dim crop guard, same target_bitrate/force_keyframe contract as H264Encoder, x265 banner silenced via `x265-params log-level=error`); RFC 7798 packetization (single NAL + FU type-49, AP parse-only) + matching depayload/hevc decoder; `prefer_h265(pc)` reorders the negotiated codec list so the answer+sender pick HEVC when the controller offered it; agent `--codec h264|h265` (fallback + startup banner, tune_encoder_defaults reaches both modules); `test_video.py` +25 checks incl. **real aiortc↔aiortc HEVC negotiation e2e** (offer→prefer→answer first-codec-H265→libx265 encode→FU→depayload→hevc decode, 30 frames) | this commit | suite went 226 → 251 |
| 16a | **Multi-view rooms** — the agent serves N controllers simultaneously (replaces the one-session design): every viewer gets its own `RTCPeerConnection` + control datachannel + `InputHandler` (own seq/ack space — never mixes between controllers), all fed from **one shared `CaptureThread`** (`ScreenTrack(cap=…)` shares the capture; only the owner-track stops it — the capture dies with the last viewer); offers keyed by the signaling pid so a second viewer joining or an old one leaving never disturbs the others (the old code replaced the whole session on every offer); per-viewer quality hints (`?w=&fps=&bw=` downgrade only that viewer's track/bitrate); trickled ICE routed by sender pid; input is **last-writer-wins** across controllers (documented: two controllers interleave like two local users — deliberate, matches "one machine, many keyboards"); track `stop()` made sync (aiortc calls it unawaited — kills the RuntimeWarning on every viewer disconnect); `tests/test_multiview.py` (15 checks): shared-cap fan-out unit seam + **real two-viewer e2e** (both decode simultaneously, A survives B joining, per-viewer screen_meta + seq-100 acks, B leaving doesn't stop A's video); no server/web changes needed | `d39c54c` | suite went 251 → 266 |
| 16b | **Gamepad mapping** — full XInput path mirroring the original's `VirtualPadKeyEventReq`: `proto/remotecontrol.proto` adds `GAMEPAD=27` + `Gamepad` body field 25 (buttons bitmap = the original's PadButtonsValue, two 0–255 triggers, four sint32 thumbs — **zigzag varint** implemented in `rcpb.py` AND the JS codec, byte-identical); web controller: Gamepad API polling (rAF, 60 Hz) → quantized snapshots sent **only on state change** (sticks 1/32 steps, triggers 16 steps — a still pad costs zero messages), `pad: N` header tag, `gamepadconnected/disconnected` handling, view-only + unplug → zeroed release frames; agent: `controlled/gamepad.py` `GamepadMapper` — bitmap diff (one event per transition, no auto-repeat), Schmitt triggers for sticks (>0.50 press / <0.35 release) and triggers (64/32), per-device state, `android` profile (KEYCODE_BUTTON_A…/DPAD via the ADB path — the LDPlayer guest sees a controller) or `desktop` profile (WASD layout via SendInput/pyautogui), `--pad-profile auto|android|desktop` (auto: android with `--ldplayer`); `_drop_viewer` releases a vanished controller's held pad keys (nothing sticks); `tests/test_gamepad.py` (74 checks): zigzag goldens, roundtrips, clamping, hysteresis/no-chatter, multi-device isolation, InputHandler routing, drop-release, node byte-parity, **real e2e: 200 binary pad frames through a live agent → acked in its seq space** | this commit | suite went 266 → 342 |
| 16c | **ROI quality regions** — the fovea patch plane (per-MB QP is unreachable through PyAV, so a side plane carries the quality): `controlled/roi.py` `RoiStream` crops the region under the pointer from the LATEST captured frame at NATIVE resolution (pre-downscale — sharper than the base stream even when `--max-width` caps it), JPEG via PyAV mjpeg (monotonic pts — PyAV rejects a repeated pts with EINVAL), 60 Hz tick with cadence rules (move ≥16 px → patch now, rate cap 12/s; dwell → 250 ms refresh; idle > 2 s → silence; `is_wanted` gates everything → zero cost when idle); dedicated **`roi` datachannel** (unordered + maxPacketLifeTime 500 ms — a stale patch is dropped instead of retransmitted, and the ordered input channel is never head-of-line blocked by patch bytes), created by the agent so DCEP opens it browser-side; proto `RoiPatch` (type 28, body field 26; empty-bytes omission so the JS codec stays byte-identical); pointer position rides along with every touch/wheel event (`InputHandler.on_pointer`); ONE RoiStream fans out to every viewer's roi channel (#16a-friendly); web: `#roi` canvas composited over the letterboxed video rect (DPR-aware), 400 ms TTL, async `createImageBitmap` decode, `?roi=0` opt-out; agent flags `--roi/--no-roi --roi-size --roi-qscale`; `tests/test_roi.py` (38 checks): wire codec roundtrips + hand-derived golden + truncated-body rejection, **node byte-identical JS interop**, fake-clock cadence/clamp/even-size/pixel-truth unit, **two real e2e** (JSON mode → pb switch, patch follows the pointer 0.75→x=800 / 0.25→x=160, input_ack still lands while patches flow, `--no-roi` opens no channel at all) | `85c3884` | suite went 342 → 382 |
| 15g | **H.265 bounded GOP** — x265's default keyint is 250 (~8 s at 30 fps), so a viewer that misses a PLI on a lossy path stares at reference garbage for up to 8 s; the encoder now pins `keyint=60` in x265-params (worst case 2 s at 30 fps / 1 s at 60 fps, <3% bitrate cost on screen content); `test_video.py` +2 checks: depayload 75 frames of RTP back to Annex-B and assert the first frame is an IRAP (forced keyframe honored) and a second RAP lands within the bounded GOP | `85c3884` | video suite 37 → 39 |
| 19 | **Guest-side video + robust ADB-off fallback** (fixes the user's "another window covers LDPlayer and I lose the stream" report): `controlled/guest_video.py` streams the Android display from INSIDE the guest — `adb exec-out screenrecord --output-format=h264 -` → PyAV decode → BGRA latest-slot (CaptureThread-shaped: same `frame/event/w/h/on_resize/start/stop`, so ScreenTrack + ROI + multi-view planes consume it unchanged) — the ORIGINAL's architecture (its embedded scrcpy reads the guest framebuffer; window overlap/minimize/focus are irrelevant); segments restart every 170 s (screenrecord's 180 s cap; early exits are rate-limited so a crashing guest can't spin-loop), startup probe (10 s to first frame) falls back to the window crop with a self-diagnostics message (adb error text / CR-LF-mangling detection / stderr tail); agent `--video auto\|guest\|window` + `AgentSession(guest_cap=…)` reuses one capture across sessions/reconnects (like touch); `tools/lddiag.py` full guest diagnostic script (ldconsole, endpoint probe, wm size, getevent summary, live 4 s screenrecord capture + decode count); `tests/test_guest_video.py` 36 checks; `docs/SETUP_LDPLAYER.md` rewritten around the guest video path | this commit | see also #20 |
| 20 | **win32 ADB-free input plane + getevent parser fix** (parallel work landed between a01de3a and #19, verified and merged here): `controlled/win32io.py` — PostMessage mouse/key/text straight at the LDPlayer window handle (client-coord lParams), the classic "background control" rung: ADB can stay OFF, the window may be fully COVERED (messages go to the window, not the screen position), no focus stealing/cursor movement; single pointer, window must not be MINIMIZED; `Win32InputPlane` duck-types the ADB planes (touch/scroll/key/text/gw/gh) + `GeomClient` mirrors the capture's aspect-fit math from the client rect (1 Hz refresh, live window moves self-heal); `grab_window_bgra` = PrintWindow(PW_RENDERFULLCONTENT) client-area capture (occlusion-immune window capture, available for a future `--video window-print` source, not yet wired); agent: `--input win32` explicit mode + the ADB-off auto-degrade now prefers win32 (→ SendInput only as last resort) and forces `--video window` (screenrecord needs ADB too); getevent `-pl` parser now accepts the REAL AOSP format `add device 1:` (the old regex never matched real device output — misleading "no device list" hint; fixtures were wrong too, now real-format); `tests/test_win32io.py` 16 checks + `test_ldplayer.py` real-format fixtures (57 checks) | this commit | suite 421 → 483 |

### 🔲 Next up (in priority order)

| # | Task | Where | Status |
|---|------|-------|--------|
| 14 | **Binary control channel** — implement `proto/remotecontrol.proto` (protobuf framing on the datachannel, keep JSON as v1 fallback) | `controlled/agent.py`, `web/index.html` | **done ✅** |
| 15 | **H.265 option** — `--codec h265` where aiortc/av support it (bandwidth on constrained links) | `agent.py`, `controlled/h265.py` | **done ✅** |
| 16a | **Multi-view rooms** — agent serves N controllers simultaneously (replaces the one-session design; the known limitation in TESTING_GUIDE §7) | `agent.py`, `server/` | **done ✅** |
| 16b | **Gamepad mapping** — Gamepad API events (buttons/axes) on the controller → protobuf message → agent maps to LDPlayer/game input | `web/index.html`, `controlled/rcpb.py`, `agent.py` | **done ✅** |
| 16c | **ROI quality regions** — fovea patch plane (native-res crops under the pointer on an unordered side datachannel) | `controlled/roi.py`, `agent.py`, `web/index.html` | **done ✅** |
| 17 | Android controller gamepad parity — `controller/` doesn't send pad frames yet (the web controller does) | `controller/` | **paused** — user deprioritized ("least I would ever do"); the web controller covers the feature |
| 18 | Optional polish — Windows agent packaging (pyinstaller + ViGEmBus note), reconnect backoff tuning, clipboard parity checks on macOS | various | backlog |

### ⏸ Paused — waiting on user

| # | Task | Status |
|---|------|--------|
| S1 | **Real coturn/mini-turn soak test on the user's own Windows machine** (no VPS needed — user runs it locally/LAN and shares results; checklist in `docs/SETUP_TURN.md` §7) | user-side testing; results pending |

### ⏸ Deliberately out of scope

- Reimplementing ZEGO's proprietary SDK / relay crypto — the replica uses
  standards (WebRTC/STUN/TURN) instead; original's envelope format is
  *documented* in `docs/` but not reimplemented.
- Distributing vendor binaries — only analysis + tooling live in this repo.

---

## 3. Verification status

- **483 automated checks** (`cd tests && ./run_all.sh`) — all green on the
  current HEAD in the dev sandbox (Python 3.11+, aiortc 1.15, aioice 0.10,
  aiohttp 3.13).  Note: the interim wip commit `b674910` had captured a
  half-finished edit to the proto interop check (Python side tried to
  JSON-parse the JS harness's `"ok"` line) — fixed in `39735e7`; suite
  re-verified after the sandbox reset + dependency reinstall, then grew
  226 → 251 with the H.265 section (25 new checks incl. a real HEVC
  negotiation e2e), 251 → 266 with multi-view (15 new checks incl. a
  real two-viewer e2e), 266 → 342 with the gamepad section (74 new
  checks incl. the zigzag codec goldens + a real binary-pad-frame e2e
  against a live agent; test_proto grew 71 → 73 with two pad fixtures),
  342 → 421 with the ldplayer probe/fallback regressions + ROI, and
  421 → 483 with the guest-video plane (36), the real-format getevent
  fixtures (+6) and the win32 ADB-free plane (16).
  `test_e2e.py` does a real WebRTC handshake; `test_tls.py`
  runs the same stack over https/wss with a pinned self-signed cert;
  `test_turn.py` verifies coturn REST credentials + the client merge rules;
  `test_mini_turn.py` runs the **real relay data plane** (RFC 5766
  allocate/refresh/permission/channel-bind + bidirectional relayed data)
  against `tools/mini_turn.py` — no coturn and no root needed;
  `test_proto.py` proves the protobuf control channel incl. byte-identical
  Python↔JS interop; `test_gamepad.py` proves the pad wire codec + mapper
  semantics (hysteresis, no auto-repeat, release-on-drop) + the e2e. The
  real coturn/relay soak test will be run by the user **locally on their
  own Windows machine** (no VPS needed; §7 of the TURN guide covers the
  steps) — paused until the user shares the results.
- **Sandbox limits:** no GUI, no real screen to capture — `--test-pattern`
  and unit tests cover everything headless. Real-machine validation
  (macOS/Windows) is on the user's side; guides in `docs/`.

---

## 4. Environment setup (fresh sandbox)

```bash
# Python 3.10+ assumed
pip install aiohttp aiortc numpy av websockets pytest
# platform extras (agent): pyautogui (macOS), xdotool (Linux/X11)
# none of these are needed for the unit tests; e2e needs aiortc only
```

Run everything: `cd /home/z/my-project/oslink-repo/tests && ./run_all.sh`

---

## 5. Auto-commit cron (re-arm after every reset)

A recurring scheduled agent task keeps the repo updated every 5 minutes:

- **Schedule:** `fixed_rate`, every **300 s**, timezone Asia/Calcutta
- **Action (agentTurn):** if `/home/z/my-project/oslink-repo` exists →
  `git add -A && git commit -m "chore: auto-checkpoint <UTC time>" && git push`
  (skip silently when clean; re-clone first if the directory is missing);
  update the "Last updated" line in `PROGRESS.md` when tasks change state.
- **Why:** the user explicitly asked for ≤5-minute-granularity persistence;
  5 min is also the scheduler minimum.

---

## 6. Conventions

- Commit message style: `Area: what changed` + body bullets (see `git log`).
- Never commit: tokens, `.apk`/`.exe` vendor files (see `.gitignore`).
- Docs live in `docs/`, scripts in `tools/<name>/`, tests in `tests/`.
- When a task in §2 changes state, update this file **in the same commit**.
