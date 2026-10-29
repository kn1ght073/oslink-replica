# zego-log-decode — ZEGO Express avlog decoder

`zegoavlog1.txt` / `zegoavlog2-<epoch>.zip` files written by the ZEGO
Express Engine (any app embedding `ZegoExpressEngine.dll` / the Android
`zego-express-engine` SDK) are not encrypted — they are **position-keyed
XOR obfuscated**: within every line, byte *i* is XORed with a fixed key
byte `k[i]` that only depends on the position and the SDK build.

That structure makes the obfuscation trivially reversible with per-column
frequency analysis, which is exactly what this tool does. Logs are text
(digits, identifiers, module tags), so after a few thousand lines the
per-position key converges and the whole file becomes readable — module
traces, room ids, stream ids, appids, relay addresses, hardware-encoder
probing, heartbeats.

## Usage

```bash
python3 zego_log_decode.py zegoavlog2-1793213974.zip -o decoded.txt
python3 zego_log_decode.py zegoavlog1.txt                 # to stdout
python3 zego_log_decode.py log.txt --key-hex <hex>        # reuse a found key
```

Options: `--max-pos N` (default 160 — extend for very long lines),
`--min-lines N` (default 50 — positions with fewer samples keep key 0),
`--key-hex` to skip recovery. The recovered key is printed to stderr so you
can reuse it on smaller files from the same SDK build.

No third-party dependencies (stdlib only).

## Verified output (OSLink Windows session)

```
... [room]:LoginRoom room ...
... OnLoginRoom code: 0, message: , roomid: 2098660130535403521
... OnLoginRoomSuccess enter_room: 0, room:|2098660130535403521
... aux -- publish cnt:1106000 [2,0,0], delay:[0] sound_level:0.00
... [cloudSetting]:GetHardwareEnvValue, gpu_name: NVIDIA GeForce GTX 1650 Ti,
    env type: H264Encode, value:[...]
... SendRoomHeartBeat roomid: 2098660130535403521, context_key: ...
... appid:1167914989, url:https://detaillog-global-dual.coolzcloud.c...
```

Long embedded config blobs carry a second encoding layer and stay partially
garbled — everything printed as plain text by the SDK decodes cleanly.

## Why it matters

For the OSLink analysis this decoder produced the ground truth of the media
plane from the user's own install: the ZEGO **appid**, the session **room
id**, the **stream ids** (`3` = main video, `7` = control), the **aux
custom-capture publish** (the same channel the Android app uses), and the
candidate **relay addresses** (Alibaba Cloud `47.91.x.x:8000`) plus the
LAN **P2P peer** (the controlling phone).
