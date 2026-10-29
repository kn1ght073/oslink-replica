# Setup — control LDPlayer from your phone (the "accurate control" mode)

This mode reproduces what the original OSLink does when the phone connects
to an **LDPlayer instance** instead of the whole PC: the video is the
Android content only, and every tap lands **inside the Android guest**
through ADB — true multi-touch, no focus stealing, no mouse acceleration.

Everything runs on the Windows PC that hosts LDPlayer. The phone needs
nothing but a browser.

```
 phone browser ──WebRTC── agent.py (Windows PC)
                        ├─ video: adb screenrecord INSIDE the guest
                        │       (window overlap/minimize don't matter)
                        └─ input: ADB → LDPlayer guest (evdev multi-touch)
```

## Prerequisites

* Windows PC with **LDPlayer 9** installed and **at least one instance
  running** (the emulator must be running before the agent starts).
* Python 3.9+ on the PC. From the repo root:

  ```bat
  pip install aiortc mss numpy av websockets
  ```

* LDPlayer's ADB is on by default (`127.0.0.1:5555`); the agent finds it
  and the window automatically via `ldconsole.exe` when you pass
  `--ldplayer`.

## Run it (3 commands)

```bat
:: 1. signaling server — serves the web controller on the same port
cd server
python signaling_server.py

:: 2. the agent, in LDPlayer mode (new terminal)
cd ..\controlled
python agent.py --server ws://localhost:8443 --room demo --ldplayer

:: 3. on the phone (same Wi-Fi): open the page and tap Connect
http://<pc-ip>:8443/?room=demo
```

On the phone you now see only the emulator's Android screen (no window
frame, no desktop), at 30 fps with the stats HUD to prove it. Taps, drags,
pinch-zoom and two-finger gestures land in the guest; the key strip sends
Android keys (WIN→Home, ESC→Back, ENTER, TAB), and the text bar types via
the guest IME path.

For use over the internet instead of LAN, either open the same URL through
your usual access (VPN, port-forward, or a reverse proxy with TLS), or run
the signaling server on any reachable box — the agent connects out to it,
and video is still P2P phone↔PC whenever NAT allows.

## What `--ldplayer` does under the hood

* runs `ldconsole list2` to find the running instance and its **adb port**
  (probes the reported port plus 5555/5557/5556 — see Troubleshooting),
* **video (the important part)**: streams the guest display from INSIDE
  the guest — `adb exec-out screenrecord --output-format=h264 -` → PyAV
  decode → WebRTC. This is the original's architecture (its embedded
  scrcpy reads the guest framebuffer): the stream keeps running when the
  LDPlayer window is covered, loses focus or even gets minimized, and the
  resolution is the clean guest resolution (no window chrome/letterbox).
  `screenrecord` caps a single run at 180 s, so the agent restarts it
  every 170 s — a ~0.5 s freeze at each seam, nothing more.
* parses the guest's touch device from `getevent -pl` (slot protocol, ABS
  ranges) and injects touches as **raw `sendevent` batches** on a
  persistent ADB shell — ~2–6 ms per sample, i.e. 60 Hz-capable gestures.

If the guest-side video cannot start (no `screenrecord` binary, ancient
adb mangling the binary stream, …) the agent logs the reason and falls
back to the old **window crop** (occlusion-sensitive) instead of dying;
`--video guest` forces the guest path (hard failure if unavailable),
`--video window` forces the crop.

## Manual flags (when you don't want the shorthand)

| Flag | Meaning |
|---|---|
| `--video guest\|window\|auto` | video source: guest = `adb screenrecord` (default when ADB is up), window = host window crop (occlusion-sensitive) |
| `--window LDPlayer` | crop to any window whose *title contains* this string (any app, not just LDPlayer) |
| `--input adb-evdev` | the accurate multi-touch path (default with `--ldplayer`) |
| `--input adb` | universal fallback: `input tap` / `input swipe` (single pointer, ~100 ms/event) |
| `--input win32` | ADB-free plane: PostMessage mouse/key events at the LDPlayer window (occlusion-immune, no ADB debugging needed; single pointer, window must not be minimized) |
| `--adb 127.0.0.1:5557` | override the adb endpoint (e.g. a second LDPlayer instance) |
| `--guest-size 1600x900` | override the guest resolution (default: read from `wm size`) |
| `--adb-bin path\to\adb.exe` | use a specific adb (default: PATH, then LDPlayer's) |
| `--fps 60 --bitrate 6000` | smoother/sharper video (see below) |

`--input adb`/`adb-evdev` also work **without** `--window`: the video then
shows the whole screen, but touches are still injected into the guest —
make sure the emulator window is where you expect it.

## Video quality

Default is 30 fps at up to 1920 px and 4 Mbps — LDPlayer windows are
typically 1280×720…1600×900, which the encoder handles easily. Useful
knobs:

* `--fps 60 --bitrate 6000` on a strong PC for extra smoothness;
* on the phone side, cap quality per-bookmark: `?w=960&fps=30&bw=1500`
  (requests are clamped by the agent's own limits);
* the HUD in the page header shows `WxH · fps · kB/s` live — if it says
  less than 30 fps, check the agent log line `video: WxH -> N fps sent`
  to see whether capture or the network is the limiter.

## Two ways input reaches LDPlayer (and what the original does)

It's worth understanding why some modes need ADB and others don't:

1. **Host-level (no ADB)** — two rungs, both requiring nothing but the
   window to exist:
   * `--input win32` (the default degrade when `--ldplayer` finds ADB
     off): mouse/key messages are POSTED directly to the LDPlayer window
     handle — they go to the window, not to the screen position, so other
     programs may fully cover it. Single pointer, and a MINIMIZED window
     stops rendering (restore it; covering is fine).
   * classic `SendInput` (last resort, e.g. when the window can't be
     found): moves the real cursor — clicks land on whatever is on top.
   This is the replica's answer to "the original doesn't need ADB
   debugging": for the real-phone product the controlling app runs
   INSIDE the guest (MediaProjection + AccessibilityService); for the
   LDPlayer profile the original embeds its own ADB stack — we offer
   PostMessage instead, no driver installs.
2. **Guest-level (ADB)** — `--ldplayer` injects *inside* Android via
   adb: raw `sendevent` evdev batches (true multi-touch, 60 Hz-capable)
   or the universal `input tap/swipe` fallback, and streams the video
   from inside the guest (`adb screenrecord`). Requires LDPlayer's
   "ADB debugging → Open local connection".

The ORIGINAL OSLink makes the same split: its emulator path pushes an
embedded scrcpy fork (`ac_server`) into the guest over ADB for
video+input, and its real-PC path uses signed virtual-HID kernel
drivers (LdVKbd/LdVMou) — the thing this replica deliberately avoids.
See `docs/OSLINK_WINDOWS_ANALYSIS.md` for the full map.

## Troubleshooting

* **"degrading to win32 window-message input"** — `--ldplayer` found
  ADB debugging OFF and switched to the PostMessage plane: occlusion-
  immune input, single pointer, window must not be minimized. Enable ADB
  debugging (LDPlayer settings → Other settings) for guest-side video
  + multi-touch.
* **"guest video unavailable … falling back to window capture"** — the
  `adb screenrecord` stream could not start on this guest. The agent
  keeps working via the window crop (occlusion-sensitive). The reason is
  in the log: adb error text, CR/LF corruption (ancient platform-tools —
  update them), or a guest without `screenrecord`. Run
  `py tools\lddiag.py` for a full guest-side diagnostic report.
* **Video freezes ~0.5 s every ~3 minutes** — normal: `screenrecord`
  caps each run at 180 s, so the agent restarts the stream every 170 s.
* **"evdev touch plane unavailable … falling back to 'input tap'"** —
  the guest's `getevent -pl` reported no `ABS_MT_POSITION_X/Y` device
  (or in a format the parser doesn't know). The agent **stays up** on
  `input tap`: single pointer, taps/drags/keys work, pinch does not.
  The log prints the guest's raw device tree — paste that WARNING block
  into a bug report so the parser can be taught your build's format.
  Capture it manually with:
  `adb -s 127.0.0.1:5555 shell getevent -pl`
* **Explicit `--input adb-evdev` refusing to start** — same root cause,
  but the explicit flag fails loudly instead of degrading (that's
  intentional; use plain `--ldplayer` for auto-degradation).
* **"cannot reach adb device 127.0.0.1:…" at startup** — the agent
  probes the ldconsole-reported port **plus 5555/5557/5556** and uses the
  first one that answers (some ldconsole builds report the guest *width*
  where the port belongs, e.g. `1280`). If all are dead: make sure the
  instance is **fully booted**, enable **ADB debugging** (LDPlayer settings
  → Other settings → ADB debugging → Open local connection), and/or pass
  the endpoint yourself: `--adb 127.0.0.1:5555`.
* **"ldconsole.exe not found"** — pass `--ld-dir "C:\LDPlayer\LDPlayer9"`
  or set the adb endpoint manually: `--adb 127.0.0.1:5555`.
* **Taps feel offset** — you are running `--input adb*` **without** the
  window crop and the emulator window is not where the video shows it.
  Use `--ldplayer`, or add `--window LDPlayer`.
* **"adb: no devices / cannot reach"** — make sure LDPlayer is *running*
  (not just installed) and the port matches (`ldconsole list2`, column 8).
  If you use another emulator, `--adb 127.0.0.1:5555`-style endpoints work
  for any of them (MuMu, Nox, BlueStacks use different ports).
* **Right-click / hover don't do anything** — correct: a touchscreen has
  neither. Use tap, drag, the key strip, and the wheel (which scrolls in
  the guest via a short swipe).

## Differences vs the original

The original exe embeds a **scrcpy fork** (`ac_server`) that talks its own
ADB protocol for both video and input. The replica deliberately uses only
public interfaces — `adb exec-out screenrecord` instead of scrcpy's
framebuffer socket (same in-guest capture, but capped at 180 s segments
and a bit more latency), and shell-level `sendevent`/`input` instead of
scrcpy's control socket — so it works on any emulator, not just LDPlayer,
and stays easy to audit. Functionally: same guest-level multi-touch, same
coordinate normalization, slightly higher input latency on the
video-adjacent paths (none observable on taps). On guests that expose no
touch evdev node (typical LDPlayer build: only mouse/keyboard devices in
`getevent -pl`), evdev multi-touch is impossible and the agent uses
`input tap` — single pointer, no pinch — which is a real difference from
the original's injector; a future `scrcpy-server`-compatible injector
could close that gap.
