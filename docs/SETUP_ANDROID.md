# Android setup guide (controller app)

`controller/` is a small Android Studio project — a third *controller*
frontend that speaks the exact same protocol as the web controller
(WebSocket signaling + WebRTC recv-only video + ordered datachannel input).
It renders the remote screen full-bleed and normalizes touch coordinates
against the video rect, exactly like the original app's `TouchOverlay`.

> The Android app is a **controller** — it views and drives remote
> machines. The *controlled* side on Android (MediaProjection capture +
> AccessibilityService injection, as the original OSLink does) is
> documented in the audit PDF but not implemented in this replica; use
> the Windows/macOS/Linux agent as the controlled side.

---

## 0. Prerequisites

| Need | Notes |
|---|---|
| Android Studio (Ladybug or newer) | with an up-to-date SDK + platform-tools |
| A device or emulator | API 26+ (Android 8.0); emulator is fine |
| A signaling server reachable from the device | see the Mac/Windows guides |

## 1. Open and build

1. In Android Studio: **File → Open…** → select the `controller/` folder.
2. Let Gradle sync (it pulls `google-webrtc`, OkHttp, and AppCompat).
3. **Run ▶** on your device or emulator.

No extra permissions are needed beyond `INTERNET` (see
`AndroidManifest.xml`); the app has no overlay or accessibility services.

## 2. Point it at your server

Edit three constants in
`app/src/main/java/com/replica/remotecontroller/MainActivity.kt`,
inside `connectSignaling()` (around line 204):

```kotlin
val url   = "ws://10.0.2.2:8443"        // 10.0.2.2 = host machine from the emulator
val room  = "demo"
val token = "changeme-dev-token"
```

- **Emulator**: `10.0.2.2` reaches the machine running the emulator —
  keep it if your signaling server runs on that dev machine.
- **Physical device**: use your server's LAN address, e.g.
  `ws://192.168.1.20:8443`. The manifest allows cleartext `ws://` for
  development; for production serve `wss://` behind TLS and remove
  `usesCleartextTraffic`.

## 3. Use it

1. Start the agent on the machine to be controlled (e.g.
   `python3 agent.py --server ws://<same-server>:8443 --room demo`).
2. Launch the app — it joins the room, waits for the agent, negotiates,
   and goes full-screen video.
3. Touch the video to click — the overlay sends the full active pointer
   set (down/move/up/cancel) as normalized `[0,1]` events, so taps, drags
   and multi-finger touches all map to the remote screen.
4. The **ESC / TAB / WIN / ENTER** strip at the top sends those keys as
   taps (the original's `AirControlAndroidKeyCode` set); the **"Type to
   send to PC…"** bar at the bottom commits the whole line as one `text`
   message to the remote IME.

Coordinate math mirrors the web controller: touch points are normalized
to `[0,1]` against the *rendered video rect* (letterbox-aware), so any
combination of screen sizes/orientations works without recalibration.

## 4. Troubleshoot

| Symptom | Fix |
|---|---|
| Gradle sync fails on `google-webrtc` | The artifact lives on the `google()` repo — check internet/proxy; or bump `webrtc` version in `app/build.gradle.kts` |
| Black screen, status *waiting* | Wrong `url`/`room`/`token` — the emulator cannot use `localhost` (that's the device itself); use `10.0.2.2` |
| Video connects, touches do nothing | Check the agent console — it logs every datachannel message; also confirm nothing else in the room already holds the agent slot |
| Emulator video freezes on rotate | Known emulator quirk — lock orientation or reconnect |
| Cleartext traffic error | You pointed the app at an `https://`/`wss://` origin, or removed `usesCleartextTraffic` while still using `ws://` — align the two |

## 5. Where things live

| File | Role |
|---|---|
| `MainActivity.kt` | Everything: signaling client, peer connection, touch overlay, key dispatch |
| `app/build.gradle.kts` | Deps: `google-webrtc`, OkHttp, AppCompat |
| `AndroidManifest.xml` | `INTERNET` permission, cleartext dev toggle |
