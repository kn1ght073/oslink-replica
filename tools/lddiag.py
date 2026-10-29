#!/usr/bin/env python3
"""
lddiag.py — LDPlayer guest diagnostics for the oslink replica agent.

WHEN TO RUN: `--ldplayer` mode misbehaves on a new machine (no video,
no input, wrong endpoint…). This probes everything the agent depends on,
in the order the agent uses it, and prints a compact report — paste the
whole output back into the chat.

USAGE (from the repo root, same Python/env as agent.py):

    py tools\\lddiag.py                     # autodetect everything
    py tools\\lddiag.py --adb 127.0.0.1:5555
    py tools\\lddiag.py --ld-dir "C:\\LDPlayer\\LDPlayer9"

WHAT IT PROBES
  1. ldconsole.exe discovery + `list2` (which instance is running)
  2. adb binary + endpoint probe (reported vs 5555/5557/5556 candidates)
  3. guest identity: `wm size`, Android release
  4. input plane: `getevent -pl` — touch devices present or not
  5. GUEST VIDEO: a real 4-second `adb exec-out screenrecord
     --output-format=h264 -` run — bytes received, stream head hexdump,
     Annex-B check (detects CR/LF-mangled or too-old adb) and a PyAV
     decode count. This is the exact command the agent's guest-video
     path uses (controlled/guest_video.py).
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONTROLLED = HERE.parent / "controlled"

# load ldplayer.py / guest_video.py the same way the tests do
sys.path.insert(0, str(CONTROLLED))
import ldplayer as ld          # noqa: E402
import guest_video as gv       # noqa: E402

LINES = []


def say(msg=""):
    print(msg)
    LINES.append(msg)


def head_hex(b: bytes, n=16):
    return " ".join(f"{x:02x}" for x in b[:n])


def main():
    ap = argparse.ArgumentParser(description="LDPlayer guest diagnostics")
    ap.add_argument("--adb", default=None, help="adb endpoint override")
    ap.add_argument("--adb-bin", default=None, help="adb binary override")
    ap.add_argument("--ld-dir", default=None, help="LDPlayer install dir")
    args = ap.parse_args()

    say("=" * 62)
    say("oslink-replica LDPlayer diagnostics")
    say("=" * 62)

    # 1. ldconsole ---------------------------------------------------------
    console = ld.find_ldconsole(args.ld_dir)
    say(f"\n[1] ldconsole: {console or 'NOT FOUND'}")
    inst = None
    if console:
        try:
            r = subprocess.run([console, "list2"], capture_output=True,
                               timeout=10)
            out = r.stdout.decode("utf-8", "replace")
            infos = ld.parse_ldconsole_list2(out)
            for i in infos:
                say(f"    index={i['index']} running={i['running']} "
                    f"adb_port(reported)={i['adb_port']!r} "
                    f"title={i['title']!r}")
            running = [i for i in infos if i["running"]]
            inst = running[0] if running else None
        except Exception as e:  # noqa: BLE001
            say(f"    list2 failed: {e}")
    if inst is None:
        say("    (no running instance — start one in LDPlayer first)")

    # 2. adb endpoint ------------------------------------------------------
    adb_bin = args.adb_bin or ld.find_adb_bin()
    say(f"\n[2] adb binary: {adb_bin}")
    try:
        r = subprocess.run([adb_bin, "version"], capture_output=True,
                           timeout=10)
        say("    " + (r.stdout or b"").decode("utf-8", "replace")
            .splitlines()[0].strip())
    except Exception as e:  # noqa: BLE001
        say(f"    adb version failed: {e}")

    endpoint = args.adb
    if endpoint is None:
        reported = (inst or {}).get("adb_port") or ""
        cands = []
        if reported.isdigit() and 1024 <= int(reported) <= 65535:
            cands.append(reported)
        for p in ("5555", "5557", "5556"):
            if p not in cands:
                cands.append(p)
        for p in cands:
            if ld.probe_adb(f"127.0.0.1:{p}", adb_bin):
                endpoint = f"127.0.0.1:{p}"
                say(f"    reachable endpoint: {endpoint} "
                    f"(probed; ldconsole reported {reported!r})")
                break
        else:
            endpoint = "127.0.0.1:5555"
            say(f"    NO reachable endpoint among {cands} — is the guest "
                f"booted and ADB debugging enabled in its settings?")
    else:
        say(f"    endpoint {endpoint} reachable: "
            f"{ld.probe_adb(endpoint, adb_bin)}")
    say(f"    -> using {endpoint}")

    adb = ld.Adb(endpoint, adb_bin)
    if not adb.connect():
        say("    adb connect failed — everything below will fail")
        return report()

    # 3. guest identity ----------------------------------------------------
    say("\n[3] guest:")
    try:
        say("    wm size: " + (adb.shell("wm size") or "").strip())
    except Exception as e:  # noqa: BLE001
        say(f"    wm size failed: {e}")
    try:
        say("    android: " + (adb.shell("getprop ro.build.version.release")
                               or "").strip())
    except Exception as e:  # noqa: BLE001
        say(f"    getprop failed: {e}")

    # 4. input plane -------------------------------------------------------
    say("\n[4] input plane (getevent -pl):")
    try:
        out = adb.shell("getevent -pl") or ""
        devs = ld.parse_getevent_pl(out)
        n = len(re.findall(r"\s*add device(?:\s+\d+)?\s*:\s*\S+", out))
        say(f"    devices listed: {n}; multi-touch capable: "
            f"{len(devs)} ({[d['path'] for d in devs]})")
        if n and not devs:
            say("    -> expected on many LDPlayer guests (host input is "
                "translated by the emulator); 'input tap' still works, "
                "pinch does not")
    except Exception as e:  # noqa: BLE001
        say(f"    getevent failed: {e}")
    try:
        ok = (adb.shell("input tap 1 1") or "").strip()
        say(f"    input tap probe: sent (rc={ok!r})")
    except Exception as e:  # noqa: BLE001
        say(f"    input tap failed: {e}")

    # 5. guest video -------------------------------------------------------
    say("\n[5] guest video (screenrecord, 4 s):")
    argv = gv.screenrecord_argv(adb_bin, endpoint, None, 4_000_000, 4)
    say("    $ " + " ".join(argv))
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        data = b""
        t0 = time.monotonic()
        while time.monotonic() - t0 < 6.0 and proc.poll() is None:
            chunk = proc.stdout.read(65536)
            if not chunk:
                time.sleep(0.2)
                continue
            data += chunk
            if len(data) > 4 << 20:
                break
        if proc.poll() is None:
            proc.kill()
        err = (proc.stderr.read() or b"").decode("utf-8", "replace").strip()
        say(f"    received {len(data)} bytes in ~4-6 s")
        if data:
            say(f"    head: {head_hex(data)}")
            say(f"    looks like Annex-B H.264: {gv.looks_like_annexb(data)}")
            if b"\r\n" in data[:32]:
                say("    !! CR/LF corruption — adb too old for binary "
                    "exec-out; update platform-tools")
            try:
                import io
                import av
                n_frames = 0
                first = None
                container = av.open(io.BytesIO(data), format="h264")
                for frame in container.decode(video=0):
                    n_frames += 1
                    first = first or (frame.width, frame.height)
                say(f"    decoded frames: {n_frames}, first frame: {first}")
            except Exception as e:  # noqa: BLE001
                say(f"    PyAV decode FAILED: {e}")
        if err:
            say(f"    stderr: {err[:300]}")
        if not data:
            say("    !! no bytes — screenrecord unusable on this guest "
                "(agent will fall back to window capture)")
    except FileNotFoundError as e:
        say(f"    spawn failed: {e}")
    return report()


def report():
    say("\n" + "=" * 62)
    say("END OF REPORT — paste everything above into the chat")
    say("=" * 62)
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
