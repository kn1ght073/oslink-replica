# OSLink for Windows — reverse-engineering analysis

*Analyzed 2026-10-29 from the user's own install: the `oslink_ens_889_inst.exe`
installer (LimeWire link `5CX9R`, SHA-1 `969d12a2b9d7dcc42f208e3d3d7747a3b1ae669f`,
identical to `oslink_ens_8002_inst.exe` in the same bucket) and the user's
running deployment (LimeWire link `yGI3o`, packaged as `OSLink.7z` from
`C:\LDPlayer\OSLink`). Windows build `01032905`, installed by LDPlayer 9.*

This answers the question: *how does the Windows exe connect, and how does
the Google-account pairing work?* Short answer up front, details below.

## Executive summary

The Windows program is **the same product as the Android app, with the same
three-plane architecture** (control plane = relay, video = ZEGO RTC, input =
normalized-touch protobuf). The two link up through a **vendor account
system, not through any direct network pairing**:

1. Both the PC (`ldremote.exe`) and the phone app log into the **LDPlayer
   account backend** (`usersdk.ldmnq.com`). The mobile client can sign in
   with **Google**; on the PC the login page is rendered in an embedded
   browser (miniblink/wke) inside `LDLoginFrame`, and third-party logins
   land on `LDLoginManager::LoginThird` → `POST /user/hwpcLogin`.
2. After login the PC registers itself as a *device* on the account
   (`POST /rcmnq/regDevice` with a hardware fingerprint). The phone lists the
   account's devices (`/rcmnq/list`) — that list is the pairing surface.
3. Tapping the PC in the app triggers a push (`/rcmnqMPush/pushMsgToMobileb`,
   gateway selection via `/rcmnq/selectRcmnqNetGateway`) and both peers
   connect to a TCP relay; the session response (`LD.AirControlConnectRes`)
   hands out the **ZEGO room + stream IDs** for media and control.
4. Video streams through **ZEGO Express** (appid `1167914989` observed in
   the engine logs); input travels back as the same `LD.MultiTouchReq` /
   `ScanCodeReq` / `VirtualKeyEventReq` / `ImeStringReq` protobuf messages
   the Android app uses — coordinates normalized to `[0,1]`.

So "connecting the same way" = *same account, vendor-brokered session*.
There is no IP address exchange, no room code, no QR pairing between the
two clients — the account IS the pairing mechanism (exactly like AnyDesk ID
or TeamViewer account devices, but with ZEGO doing media transport).

## Files analyzed

| Artifact | What it is |
|---|---|
| `oslink_ens_889_inst.exe` (51,171,536 B) | PE32 i386 installer, DigiCert-signed. PDB: `D:\code\windows-air-oslink\remote\install\bin\oslinkinst.pdb` |
| embedded `ZIP` resource (49.4 MB) | 7z payload: the whole OSLink Windows app |
| embedded `ZIPRES` resource | installer UI (DuiLib XML + 11-language TSV) |
| `OSLink.7z` (63,079,869 B) | user's deployed `C:\LDPlayer\OSLink` — binaries byte-identical to the installer payload (`ldremote.exe` SHA-1 `92267e37…`), plus runtime logs & account data |

## The installed component map

```
C:\LDPlayer\OSLink\bin\
├── ldremote.exe            main app (Qt + protobuf, 32-bit, requireAdministrator)
├── ldremoteservice.exe     "LDRemoteSvc" Windows service (SCM wrapper; runs ldremote
│                           in the user session via WTSQueryUserToken/CreateProcessAsUser)
├── ldremoteevent.exe       session-event helpers
├── ldremotesessionevent.exe
├── ldremoteuninst.exe      uninstaller
├── capture.exe             monitor capture (MonitorCapture + VideoFrameIPC shared-memory
│                           frames → handed to the ZEGO encoder) — the "real Windows" path
├── screencapture.dll, win-capture.dll, libwj-d3d11.dll, libwj-opengl.dll
│                           OBS-derived game/window capture backends ("wj" = WuJie 无界)
├── LdVKbd.sys / LdVMou.sys / LdScpVBus.sys
│                           signed kernel drivers: virtual keyboard, virtual mouse,
│                           virtual bus (ChangZhi “CZTech”, Win10+ / pre-Win10 variants)
├── ac_server               EMBEDDED APK  com.wujie.aircontrol — a scrcpy fork (class-for-class
│                           match with Genymobile scrcpy: Streamer/Codec/FakeContext/…)
├── libac.dll               scrcpy *client* library (ADB, device discovery, clipboard…)
├── adb.exe + AdbWin*.dll   ADB for the emulator path
├── ZegoExpressEngine.dll   ZEGO Express RTC (media plane)
├── node.dll                embedded Node.js runtime (27.9 MB)
├── Plugins/…               full VLC plugin tree (libVLC media handling)
├── avcodec-60/avformat-60/avutil-58.dll, SDL2.dll   FFmpeg + SDL
├── remoteupload/…          crash/log uploader (Huawei Cloud OBS SDK: libeSDKOBS,
│                           huaweisecurec — matches the "hw" prefixes)
├── 7za.exe, PsExec.exe, devcon.exe    install-time tooling
├── pathconfig.ini          [setting] player9=C:\LDPlayer\LDPlayer9\   ← emulator hook
└── myreg.bat, regservice.bat, reg_src.bat, gamekey_driver.bat, …
OSLink\userData\accounts\<uid>\userinfo.config   JWT loginKey (autoLogin), username, uid
```

**Two control paths in one binary** (answers "different versions"):

- **LDPlayer emulator path** — `pathconfig.ini` points at the LDPlayer 9
  install; the app talks ADB to the local emulator, pushes the embedded
  `ac_server` APK (scrcpy fork, package `com.wujie.aircontrol`) into it, and
  mirrors/controls it scrcpy-style. All "rcmnq" APIs (`rc` + `mnq` 模拟器 =
  emulator) serve this path.
- **Real Windows path ("fk", 反控 = reverse control)** — `capture.exe`
  captures the physical display (GDI/DXGI + OBS game capture for
  fullscreen games), and input is injected through the **signed virtual-HID
  kernel drivers** LdVKbd/LdVMou (plus LdScpVBus for gamepad/XINPUT
  passthrough). This is the Windows equivalent of Android's
  MediaProjection + AccessibilityService pair.

The single installer ships both; which path is used depends on what the
connecting phone selects (the device list distinguishes PC vs emulator
entries — `/rcmnq/getDeviceInfo`, `/rcmnqRoom/getRoomMnqRelation`).

## Installation flow (from `install.log`, `driver.log`, `ldremoteservice.log`)

1. LDPlayer 9 runs the installer (the app log line `runby=player9`).
2. Firewall allow rules for `ldremote.exe` (inbound + outbound) via
   `powershell New-NetFirewallRule`.
3. `ldremoteservice.exe --create` → Windows service **`LDRemoteSvc`**
   (auto-start). At boot it re-launches `ldremote.exe` inside the logged-in
   user session (`WTSQueryUserToken` → `CreateProcessAsUser`, handles
   fast-user-switch via WTS notifications — `ldremotesessionevent.exe`).
4. `devcon.exe` installs the three kernel drivers
   (`LdVMouse`, `LdVKeyboard`, `Root\LdScpVBus`) — `gamekey_driver.bat`.
5. `ldremote.exe --frominstall` starts.

## The connection sequence, step by step

```
 PC (ldremote.exe)                         LDPlayer backend                     Phone app
 ──────────────────                         ───────────────                     ─────────
 usersdk.ldmnq.com/sdk/initSdk  ───────────►  account SDK config
 LDLoginFrame (miniblink webview)
   password / QR / Google ─────────────────►  /user/login, /user/loginQRcode,
 LDLoginManager::LoginThird ────────────────►  /user/hwpcLogin  (third-party/Google)
                       ◄────────────────────  JWT loginKey  (stored, autoLogin)
 /rcmnq/regDevice  fingerprint:               device bound to account
   MAC|machineGUID|serial|board ───────────►  → "rcmac" device id
                                                                 Google login ──► same account
                                                                 /rcmnq/list ◄── device list (the PC!)
                                                                 user taps "connect"
 /rcmnqMPush/pushMsgToMobileb … wake/pair     ◄── /rcmnq/selectRcmnqNetGateway
       │                 (both sides now open the TCP relay — libuv TcpClient in C++,
       │                  the mirror of Android's Netty client; same RSA-wrapped
       │                  AES-128-CBC session envelopes, msgId=1 auth / 10001 LD.Msg)
       ◄──── LD.AirControlConnectRes{ streamId, controlStreamID, msgStreamId }
       │
 ZEGO Express: loginRoom(room 2098660130535403521…)   appid 1167914989
   • publish H.264 (NVENC on the user's GTX 1650 Ti; Intel UHD fallback)
     via the "aux" custom-capture channel — capture.exe frames in
   • input returns on the ordered control stream: LD.MultiTouchReq,
     ScanCodeReq, VirtualKeyEventReq(Ex), ImeStringReq, ImeClipboardReq —
     with MultiTouchRsp loss-number feedback every 100 events
   • injection: LdVKbd.sys / LdVMou.sys virtual HID (or, on the emulator
     path, scrcpy's own injection inside the emulator)
```

Endpoint map recovered from the binary:

| URL | Role |
|---|---|
| `https://usersdk.ldmnq.com/sdk/initSdk` | LDPlayer account SDK init |
| `https://…/user/login`, `/user/loginQRcode`, `/user/hwpcLogin`, `/user/getUserToken` | login (password / QR / third-party→Google) |
| `https://…/rcmnq/regDevice`, `/rcmnq/list`, `/rcmnq/delDevice`, `/rcmnq/freezeDevice`, `/rcmnq/getDeviceInfo`, `/rcmnq/updateDeviceInfo` | account↔device binding |
| `https://…/rcmnq/auth`, `/rcmnq/init`, `/rcmnq/checkVersion`, `/rcmnq/selectRcmnqNetGateway` | session auth, gateway selection |
| `https://…/rcmnqMPush/pushMsgToMobileb` | mobile push/wake |
| `https://…/rcmnqRoom/getRoomMnqRelation` | room↔emulator relations |
| `https://hwres.oslink.io/pc/ldconfig`, `/rc/appTempParam.data`, `/rc/fkParam.data` | remote config ("hw" = Huawei Cloud hosting) |
| `https://wjapi.oswjql.com/rcmnq/pcGameConfigList` | per-game input mappings |
| `https://paysdk.ldmnq.com/…`, `/userVip/…` | VIP / billing |
| `zego: udpdispatch1167914989.coolzcloud.com…` | ZEGO edge dispatch |

Registry: `HKLM\SOFTWARE\XuanZhi\OSLink` (XuanZhi/ChangZhi = LDPlayer's
company). Anonymous config fetch showed wjapi/wjlog DNS pinning to Alibaba
Cloud (`8.218.163.192/244`) and confirmed `androidVersionCode 1031621`
matches the analyzed APK 1.3.16.21 — same product line.

## Evidence from the user's live logs

The deployed `OSLink.7z` contained the runtime logs, which confirm every
step above with real data (values partially redacted here):

- `bin/log/ldremote1.log` — plaintext lifecycle: `**start**01032905`,
  `runby=player9`, launch flags `--fromserver/--byself/--frominstall`,
  hardware fingerprint line `MAC|MachineGuid|Serial|Board`, `myuid:
  226072…` (the account uid), `reg ret rcmac:<hash>` (device registered).
- `bin/log/install.log` — firewall rules, service creation, driver
  installs (`devcon`), `write openid 104`, launch of `ldremote.exe
  --frominstall`.
- `bin/log/ldremoteservice.log` — Session-0 service handing the app to the
  interactive session (`CreateProcessAsUser success`), sleep/wakeup cycles.
- `bin/log/zegoEngine.log/zegoavlog2-*.zip` — ZEGO engine logs, XOR-obfuscated
  (per-line position-keyed; we broke it with per-position frequency
  analysis, see `tools/limewire-dl` sibling `tools/zego-log-decode`):
  - `appid:1167914989`, `LoginRoomSuccess … room: 2098660130535403521`
  - relay candidates `47.91.108.99:8000`, `47.91.110.192:8000` (Alibaba Cloud),
    LAN P2P peer `10.7.6.145:*` (the phone)
  - `aux -- publish cnt:… [2,0,0], delay:[0]` — the auxiliary screen-capture
    publisher (same AUX channel as the Android app)
  - `GetHardwareEnvValue, gpu_name: NVIDIA GeForce GTX 1650 Ti, env type:
    H264Encode` — hardware encoder selection
  - stream ids: `3` (main video), `7` (control — matches the Android
    controlStreamID semantics), room heartbeats with `context_key`
- `userData/accounts/<uid>/userinfo.config` — `{"userName":…, "uid":…,
  "autoLogin":true, "loginKey":"eyJhbGciOiJIUzI1NiJ9…"}` — an HS256 JWT
  whose `sub` carries `chennelid/gamepid/openid/param[0]=device secret` —
  the persistent account credential (structure only; not reproduced here).

## What this means vs the Android findings

Every element of the Android three-plane model has a Windows counterpart:

| Plane | Android (`io.oslink.link`) | Windows (`ldremote.exe`) |
|---|---|---|
| control | Netty TCP relay, LD protobuf `msgId=10001` envelopes, RSA-wrapped AES-128-CBC | libuv `TcpClient`/`TcpChannel`, same `LD::Msg` protobuf envelopes, same endpoints family |
| video | ZEGO Express, MediaProjection → AUX custom capture, H.264/H.265 hw | ZEGO Express (`ZegoExpressEngine.dll`), `capture.exe` MonitorCapture → AUX publish, NVENC/QuickSync |
| input | `MultiTouchReq` [0,1] via Zego RealTimeSequentialData → `dispatchGesture` | same `LD.*` messages → **LdVKbd/LdVMou virtual-HID kernel drivers** (and scrcpy inside the emulator) |

The account-pairing model is the LDPlayer account system; Google is one of
the login providers on it (the config even gates `google_pay_sub`). The PC
never talks to Google directly — the webview-based login page does, then
hands the resulting credential to `/user/hwpcLogin`.

## Analysis tooling used (all in this repo)

- `tools/limewire-dl/limewire_dl.py` — fetched & decrypted both LimeWire E2E
  links (method: PBKDF2→AES-KW→ECDH→AES-GCM/CTR, browser-context CSRF).
- `tools/zego-log-decode/zego_log_decode.py` — breaks the zegoavlog
  position-keyed XOR obfuscation and renders readable logs.
- PE section/overlay dumpers, resource-directory walker, and a 7z payload
  extractor (kept in `tools/oslink-bin/`).
