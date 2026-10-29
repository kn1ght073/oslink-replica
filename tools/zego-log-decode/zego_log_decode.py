#!/usr/bin/env python3
"""
zego_log_decode.py — decode ZEGO Express Engine avlog files (zegoavlog*.txt).

The SDK writes "zegoavlog1.txt" / zipped "zegoavlog2-<epoch>.zip" logs with a
per-line, position-keyed XOR obfuscation: the key byte at index *i within a
line* is fixed across the whole file (per SDK build). Recovery therefore
works with classic frequency analysis per column: logs are dominated by
digits, ASCII letters and a few separators, so the best-scoring XOR byte per
position converges after a few thousand lines.

Usage:
  python3 zego_log_decode.py zegoavlog1.txt            # -> decoded to stdout
  python3 zego_log_decode.py zegoavlog2-<epoch>.zip     # zip handled too
  python3 zego_log_decode.py log.txt -o decoded.txt --max-pos 200

Method notes:
  * key length is adaptive: we analyze up to --max-pos positions and only
    keep positions with enough samples (--min-lines default 50).
  * scoring uses a log-likelihood of expected log-file characters
    (digits 0-9 weighted heaviest, then lower/upper letters, then
    ' :|,.[]()-_=' etc.).
  * long embedded payload sections (base64/JSON blobs) can be encoded with a
    second layer and stay partially garbled; everything the SDK prints as
    plain text (module, room, stream, appid lines) decodes cleanly.

Verified against: OSLink Windows `bin/log/zegoEngine.log` (appid 1167914989,
room 2098660130535403521, aux publish counters, relay candidates
47.91.x.x:8000, LAN P2P peers, NVENC H264Encode hardware detection).
"""
import argparse
import math
import sys
import zipfile
from collections import Counter

FREQ = {}
for c in b"0123456789":
    FREQ[c] = 0.030
for c in b"abcdefghijklmnopqrstuvwxyz":
    FREQ[c] = 0.012
for c in b"ABCDEFGHIJKLMNOPQRSTUVWXYZ":
    FREQ[c] = 0.006
for ch, p in {" ": 0.10, ":": 0.02, ",": 0.02, "|": 0.02, ".": 0.01,
              "[": 0.01, "]": 0.01, "-": 0.005, "/": 0.005, "_": 0.005,
              "=": 0.004, '"': 0.004, "%": 0.003, "(": 0.003, ")": 0.003,
              "\r": 0.01, "\t": 0.01}.items():
    FREQ[ord(ch)] = p
LOGF = {c: math.log(p) for c, p in FREQ.items()}
LOGMISS = math.log(1e-7)


def load(path: str) -> bytes:
    if path.endswith(".zip"):
        with zipfile.ZipFile(path) as z:
            return z.read(z.namelist()[0])
    return open(path, "rb").read()


def recover_key(lines, max_pos: int, min_lines: int):
    hist = [Counter() for _ in range(max_pos)]
    for l in lines:
        for i, c in enumerate(l[:max_pos]):
            hist[i][c] += 1
    key = [0] * max_pos
    for pos, h in enumerate(hist):
        if sum(h.values()) < min_lines:
            continue
        best, bestscore = 0, -1e18
        for k in range(256):
            s = sum(cnt * LOGF.get(c ^ k, LOGMISS) for c, cnt in h.items())
            if s > bestscore:
                bestscore, best = s, k
        key[pos] = best
    return key


def main():
    ap = argparse.ArgumentParser(description="ZEGO avlog position-keyed XOR decoder")
    ap.add_argument("input")
    ap.add_argument("-o", "--output", help="write here instead of stdout")
    ap.add_argument("--max-pos", type=int, default=160)
    ap.add_argument("--min-lines", type=int, default=50)
    ap.add_argument("--key-hex", help="use a known key (hex) instead of recovering")
    args = ap.parse_args()

    data = load(args.input)
    lines = [l for l in data.split(b"\n") if len(l) > 20]
    if not lines:
        sys.exit("no usable lines found")

    if args.key_hex:
        key = bytes.fromhex(args.key_hex)
        key = key + b"\x00" * max(0, args.max_pos - len(key))
    else:
        key = recover_key(lines, args.max_pos, args.min_lines)
        print(f"# recovered key positions from {len(lines)} lines", file=sys.stderr)
        print("# key hex: " + bytes(key).hex(), file=sys.stderr)

    out = []
    for l in lines:
        out.append(bytes((c ^ key[i]) if i < len(key) else c
                         for i, c in enumerate(l)))
    blob = b"\n".join(out) + b"\n"
    if args.output:
        open(args.output, "wb").write(blob)
        print(f"# wrote {len(blob):,} bytes to {args.output}", file=sys.stderr)
    else:
        sys.stdout.buffer.write(blob)


if __name__ == "__main__":
    main()
