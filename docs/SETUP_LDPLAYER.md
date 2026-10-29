# Setup — control LDPlayer from your phone (the "accurate control" mode)

This mode reproduces what the original OSLink does when the phone connects
to an **LDPlayer instance** instead of the whole PC: the video is the
Android content only, and every tap lands **inside the Android guest**
through ADB — true multi-touch, no focus stealing, no mouse acceleration.

Everything runs on the Windows PC that hosts LDPlayer. The phone needs
nothing but a browser.

```
 phone browser ──WebRTC── agent.py (Windows PC)
                        ├─ video: LDPlayer window crop (guest aspect)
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
  (falls back to `127.0.0.1:5555`),
* crops capture to the **LDPlayer window's client rect** (refreshed every
  frame — you can move/resize the window live), then fits it to the
  **guest aspect ratio** from `wm size` (re-checked every 5 s, so rotating
  a portrait game re-frames automatically),
* parses the guest's touch device from `getevent -pl` (slot protocol, ABS
  ranges) and injects touches as **raw `sendevent` batches** on a
  persistent ADB shell — ~2–6 ms per sample, i.e. 60 Hz-capable gestures.

## Manual flags (when you don't want the shorthand)

| Flag | Meaning |
|---|---|
| `--window LDPlayer` | crop to any window whose *title contains* this string (any app, not just LDPlayer) |
| `--input adb-evdev` | the accurate multi-touch path (default with `--ldplayer`) |
| `--input adb` | universal fallback: `input tap` / `input swipe` (single pointer, ~100 ms/event) |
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

1. **Host-level (no ADB)** — the agent injects with Windows `SendInput`,
   moving the real mouse cursor over the emulator window; LDPlayer itself
   translates host mouse events into guest touches (exactly like using
   the PC mouse on the emulator). This is what plain desktop mode does,
   and why it worked even with ADB debugging disabled. Limitation: one
   pointer, and the host cursor must sit over the window.
2. **Guest-level (ADB)** — `--ldplayer` injects *inside* Android via
   adb: raw `sendevent` evdev batches (true multi-touch, 60 Hz-capable)
   or the universal `input tap/swipe` fallback. Requires LDPlayer's
   "ADB debugging → Open local connection".

The ORIGINAL OSLink makes the same split: its emulator path pushes an
embedded scrcpy fork (`ac_server`) into the guest over ADB for
video+input, and its real-PC path uses signed virtual-HID kernel
drivers (LdVKbd/LdVMou) — the thing this replica deliberately avoids.
See `docs/OSLINK_WINDOWS_ANALYSIS.md` for the full map.

## Troubleshooting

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
public interfaces — `mss` window capture instead of scrcpy's framebuffer
socket, and shell-level `sendevent`/`input` instead of scrcpy's control
socket — so it works on any emulator, not just LDPlayer, and stays easy to
audit. Functionally: same guest-level multi-touch, same coordinate
normalization, slightly higher input latency on the video-adjacent paths
(none observable on taps).
