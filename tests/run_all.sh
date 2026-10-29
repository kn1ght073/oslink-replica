#!/usr/bin/env bash
# run_all.sh — full test suite for the oslink replica.
#   ./run_all.sh                     (uses python3; needs aiohttp + aiortc + av + numpy)
#   PYTHON=python3.13 ./run_all.sh   (pick a specific interpreter)
set -e
cd "$(dirname "$0")"
PY="${PYTHON:-python3}"
echo "== signaling unit tests =="
"$PY" test_signaling.py
echo
echo "== input handler unit tests =="
"$PY" test_input.py
echo
echo "== video plane (pacing + encoder tuning) =="
"$PY" test_video.py
echo
echo "== LDPlayer input plane (adb/evdev) =="
"$PY" test_ldplayer.py
echo
echo "== guest-side video plane (adb screenrecord + window-origin input) =="
"$PY" test_guest_video.py
echo
echo "== win32 ADB-free input plane (PostMessage geometry) =="
"$PY" test_win32io.py
echo
echo "== TURN plumbing (credentials + client merge) =="
"$PY" test_turn.py
echo
echo "== mini-TURN relay data plane (RFC 5766 e2e, no coturn needed) =="
"$PY" test_mini_turn.py
echo
echo "== protobuf control channel (rcpb + web codec interop) =="
"$PY" test_proto.py
echo
echo "== gamepad mapping (wire codec + mapper + e2e) =="
"$PY" test_gamepad.py
echo
echo "== ROI quality regions (fovea patch plane + e2e) =="
"$PY" test_roi.py
echo
echo "== clipboard parity (ports + routing + wire) =="
"$PY" test_clipboard.py
echo
echo "== reconnect backoff (ladder + server-restart rejoin e2e) =="
"$PY" test_reconnect.py
echo
echo "== end-to-end (server + agent + viewer) =="
"$PY" test_e2e.py
echo
echo "== multi-view rooms (one agent, two simultaneous viewers) =="
"$PY" test_multiview.py
echo
echo "== end-to-end TLS (https/wss signaling, pinned self-signed cert) =="
"$PY" test_tls.py
echo
echo "ALL GREEN"
