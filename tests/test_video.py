#!/usr/bin/env python3
"""Video-plane tests: pacing, resolution guardrails, encoder tuning.

Run:  python3 test_video.py [path-to-controlled-dir]
These are timing-loose (>=25fps over a window) so they stay stable on
loaded CI machines, while still catching the "10 fps" class of regressions:
an unpaced or over-copying recv() cannot reach 30.
"""
import asyncio
import importlib.util
import sys
import threading
import time
from pathlib import Path

import numpy as np

AGENT = Path(sys.argv[1] if len(sys.argv) > 1 else
             Path(__file__).parent.parent / "controlled") / "agent.py"

spec = importlib.util.spec_from_file_location("agent_mod", AGENT)
agent = importlib.util.module_from_spec(spec)
sys.modules["agent_mod"] = agent
spec.loader.exec_module(agent)

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  [{extra}]"))


class FakeCap:
    """Stands in for CaptureThread: a real producer thread sets the event
    at 90 Hz (like the mss loop would), keeping the always-fresh frame."""
    def __init__(self, hz=90):
        self.event = None
        self.w, self.h = 100, 60
        self.frame = (np.zeros((60, 100, 4), dtype=np.uint8), 100, 60, 0.0)
        self._hz, self._running = hz, True
    def start(self, loop):
        self.event = asyncio.Event()
        def producer():
            while self._running:
                try:
                    loop.call_soon_threadsafe(self.event.set)
                except RuntimeError:   # loop closed — test case ended
                    return
                time.sleep(1.0 / self._hz)
        threading.Thread(target=producer, daemon=True).start()
    def stop(self):
        self._running = False


def timed_consume(track, seconds):
    async def go():
        track.cap = FakeCap()
        n = 0
        t0 = time.monotonic()
        while time.monotonic() - t0 < seconds:
            await track.recv()
            n += 1
        return n
    return asyncio.run(go())


# ── 1. default track paces at 30 fps ────────────────────────────────────
track = agent.ScreenTrack(fps=30, max_width=0)
n = timed_consume(track, 1.5)
check("30 fps pacing reached (>=25 observed)", 25 <= n <= 60, f"n={n}")

# ── 2. 60 fps target paces faster ────────────────────────────────────────
track = agent.ScreenTrack(fps=60, max_width=0)
n = timed_consume(track, 1.0)
check("60 fps pacing reached (>=48 observed)", 48 <= n <= 100, f"n={n}")

# ── 3. runtime quality setters clamp ─────────────────────────────────────
track = agent.ScreenTrack(fps=30, max_width=1920)
track.set_fps(60)
track.set_max_width(1280)
check("set_fps/set_max_width apply", track.fps == 60 and track.max_width == 1280)
track.set_fps(500)
track.set_max_width(1)
check("quality setters reject absurd values",
      track.fps == 60 and track.max_width == 1280)

# ── 4. odd dimensions are guarded before encode ─────────────────────────
track = agent.ScreenTrack(fps=30, max_width=0)
track.cap = FakeCap()
track.cap.frame = (np.zeros((61, 101, 4), dtype=np.uint8), 101, 61, 0.0)
f = asyncio.run(track.recv())
check("odd sizes cropped to even", f.width == 100 and f.height == 60,
      f"{f.width}x{f.height}")

# ── 5. max_width downscale path (bgra -> yuv420p via swscale) ────────────
track = agent.ScreenTrack(fps=30, max_width=64)
track.cap = FakeCap()                      # 100x60 source
f = asyncio.run(track.recv())
check("downscale: bgra -> yuv420p at target width",
      f.width == 64 and f.height == 38 and f.format.name == "yuv420p",
      f"{f.width}x{f.height} {f.format.name}")

# ── 6. pts strictly monotonic even with stalled capture timestamps ───────
track = agent.ScreenTrack(fps=30, max_width=0)
track.cap = FakeCap()
async def pts_run():
    prev = -1
    for _ in range(40):
        f = await track.recv()
        assert f.pts > prev, f"pts not monotonic: {f.pts} <= {prev}"
        prev = f.pts
asyncio.run(pts_run())
check("pts strictly monotonic under identical capture ts", True)

# ── 7. encoder tuning hooks work on this aiortc ──────────────────────────
import aiortc.codecs.h264 as h264
before = h264.DEFAULT_BITRATE
agent.tune_encoder_defaults(4_000_000, 60)
check("tune_encoder_defaults patches DEFAULT_BITRATE",
      h264.DEFAULT_BITRATE == 4_000_000)
check("tune_encoder_defaults raises MAX_FRAME_RATE for >30fps",
      h264.MAX_FRAME_RATE == 60)
agent.tune_encoder_defaults(before, 30)
check("tune restores values", h264.DEFAULT_BITRATE == before)

# apply_sender_bitrate on a real (pre-negotiation) pc must not raise
from aiortc import RTCPeerConnection
pc = RTCPeerConnection()
agent.apply_sender_bitrate(pc, 4_000_000)
check("apply_sender_bitrate safe pre-negotiation", True)
asyncio.run(pc.close())

# ── 8. encode-rate floor: 720p30 must be encodable on this machine ───────
#     (random noise is the worst case; real screen content is far cheaper)
from aiortc.codecs.h264 import H264Encoder
from av import VideoFrame
from fractions import Fraction
enc = H264Encoder()
arr = (np.random.rand(720, 1280, 4) * 255).astype(np.uint8)
t0 = time.perf_counter()
N = 45
for i in range(N):
    vf = VideoFrame.from_ndarray(arr, format="bgra")
    vf.pts, vf.time_base = i * 3000, Fraction(1, 90000)
    enc.encode(vf, force_keyframe=(i == 0))
dt = (time.perf_counter() - t0) / N
check(f"720p bgra encode floor 30fps (measured {1/dt:.0f} fps)", 1 / dt >= 30)

# ── 9. H.265 (task #15): registration, RFC 7798 packetization, e2e ──────
# Load h265 under the same module name agent.py uses so both share one
# module object (matters for tune_encoder_defaults).
sys.path.insert(0, str(Path(__file__).parent.parent / "controlled"))
import h265 as h265mod

if h265mod.available():
    check("libx265 encoder present", True)
    check("h265.install() succeeds", h265mod.install() is True)
    check("install() is idempotent", h265mod.install() is True)

    from aiortc import RTCRtpSender, RTCSessionDescription
    from aiortc.codecs import get_capabilities, get_encoder as _ge
    caps = get_capabilities("video").codecs
    h265_caps = [c for c in caps if c.mimeType == "video/H265"]
    check("video/H265 in capabilities", len(h265_caps) == 1)
    video_params = RTCRtpSender.getCapabilities("video").codecs
    check("video/H265 also in sender capabilities",
          any(c.mimeType == "video/H265" for c in video_params))
    enc265 = _ge(type("C", (), {"name": "H265"})())
    check("get_encoder dispatches video/H265 -> H265Encoder",
          type(enc265).__name__ == "H265Encoder")

    # RFC 7798: big NAL -> Fragmentation Units; depayload reassembles
    import os as _os
    big_nal = bytes([0x02, 0x01]) + _os.urandom(5000)   # TRAIL_R, 2-byte hdr
    pkgs = h265mod.packetize(iter([big_nal]))
    check("oversized NAL fragmented into multiple RTP payloads",
          len(pkgs) > 1, f"n={len(pkgs)}")
    ok49 = all(((p[0] >> 1) & 0x3F) == 49 for p in pkgs)
    check("every FU payload carries PayloadHdr type 49", ok49)
    check("first FU has S flag, last has E flag",
          bool(pkgs[0][2] & 0x80) and bool(pkgs[-1][2] & 0x40))
    reassembled = b"".join(h265mod.depayload(p) for p in pkgs)
    check("FU roundtrip reassembles the original Annex-B NAL",
          reassembled == b"\x00\x00\x00\x01" + big_nal)

    small_nal = bytes([0x02, 0x01, 0xAA, 0xBB])
    check("small NAL sent as a single NAL unit packet (no AP)",
          h265mod.packetize(iter([small_nal])) == [small_nal])

    # AP depayload: two small NALs aggregated
    n1, n2 = bytes([0x02, 0x01, 0x11]), bytes([0x02, 0x01, 0x22, 0x33])
    ap = bytes([0x60, 0x01])                      # PayloadHdr, type 48
    ap += len(n1).to_bytes(2, "big") + n1 + len(n2).to_bytes(2, "big") + n2
    check("AP depayload yields both NALs with start codes",
          h265mod.depayload(ap) ==
          b"\x00\x00\x00\x01" + n1 + b"\x00\x00\x00\x01" + n2)

    for bad in (b"", b"\x49",          # too short
                b"\x62\x01",           # FU (type 49) missing its FU header
                b"\x56\x01"):          # single NAL with type 43 (> 40)
        try:
            h265mod.depayload(bad)
            check(f"malformed payload rejected: {bad.hex() or 'empty'}", False)
        except ValueError:
            check(f"malformed payload rejected: {bad.hex() or 'empty'}", True)

    # odd-size safety: H265Encoder crops to even instead of raising
    enc_odd = h265mod.H265Encoder()
    vf = VideoFrame.from_ndarray((np.random.rand(61, 101, 4) * 255)
                                 .astype(np.uint8), format="bgra")
    vf.pts, vf.time_base = 0, Fraction(1, 90000)
    try:
        pkgs_odd, _ = enc_odd.encode(vf, force_keyframe=True)
        check("odd-dimension frame encoded (cropped, not crashed)",
              len(pkgs_odd) > 0)
    except Exception as e:  # noqa: BLE001
        check("odd-dimension frame encoded (cropped, not crashed)", False, repr(e))

    # agent.tune_encoder_defaults reaches the h265 module too
    agent.tune_encoder_defaults(2_500_000, 60)
    check("tune_encoder_defaults patches h265 DEFAULT_BITRATE",
          h265mod.DEFAULT_BITRATE == 2_500_000)
    check("tune_encoder_defaults raises h265 MAX_FRAME_RATE for 60fps",
          h265mod.MAX_FRAME_RATE == 60)

    # 720p x265 encode floor (ultrafast+zerolatency; noise = worst case;
    # x265 is ~2-3x slower than x264, so the floor is lower than check 8)
    enc_floor = h265mod.H265Encoder()
    arr720 = (np.random.rand(720, 1280, 4) * 255).astype(np.uint8)
    t0 = time.perf_counter()
    N265 = 15
    for i in range(N265):
        vf = VideoFrame.from_ndarray(arr720, format="bgra")
        vf.pts, vf.time_base = i * 3000, Fraction(1, 90000)
        enc_floor.encode(vf, force_keyframe=(i == 0))
    dt265 = (time.perf_counter() - t0) / N265
    check(f"720p x265 encode floor 15fps (measured {1/dt265:.0f} fps)",
          1 / dt265 >= 15)

    # bounded GOP (task #15 hardening): x265's default keyint is 250, which
    # leaves a PLI-less viewer staring at reference garbage for ~8 s. The
    # encoder now pins keyint=60, so a plain encode run (force_keyframe only
    # on frame 0) must emit a random-access-point NAL at least every 2.5 s
    # worth of frames. encode() returns RTP payloads, so depayload each one
    # back to Annex-B before counting NAL types.
    enc_gop = h265mod.H265Encoder()
    arr_gop = (np.random.rand(240, 320, 4) * 255).astype(np.uint8)
    annexb = b""
    for i in range(75):                     # 2.5 s at 30 fps
        vf = VideoFrame.from_ndarray(arr_gop, format="bgra")
        vf.pts, vf.time_base = i * 3000, Fraction(1, 90000)
        pkgs, _ = enc_gop.encode(vf, force_keyframe=(i == 0))
        for p in pkgs:
            annexb += h265mod.depayload(p)
    types = [((nal[0] >> 1) & 0x3F)
             for nal in h265mod._split_bitstream(annexb)]
    rap = [t for t in types if 16 <= t <= 21]   # BLA / IDR / CRA (IRAP set)
    check("first frame is a random-access point (forced keyframe honored)",
          len(rap) >= 1, f"types[:8]={types[:8]}")
    check("bounded GOP: RAP at least every 75 NALs (keyint=60)",
          len(rap) >= 2, f"raps={len(rap)} types={sorted(set(types))}")

    # full aiortc<->aiortc negotiation: receiver offers recvonly, agent-side
    # PC answers with prefer_h265() -> HEVC flows and decodes end to end
    from aiortc import RTCPeerConnection

    class FakeCap2(FakeCap):
        pass

    async def h265_e2e():
        rx = RTCPeerConnection()
        rx.addTransceiver("video", direction="recvonly")
        offer = await rx.createOffer()
        await rx.setLocalDescription(offer)
        check("offer (post-install) advertises video/H265",
              "H265/90000" in rx.localDescription.sdp)

        tx = RTCPeerConnection()
        track = agent.ScreenTrack(fps=30, max_width=0)
        tx.addTrack(track)
        await tx.setRemoteDescription(RTCSessionDescription(
            rx.localDescription.sdp, "offer"))
        used = h265mod.prefer_h265(tx)
        answer = await tx.createAnswer()
        await tx.setLocalDescription(answer)
        await rx.setRemoteDescription(RTCSessionDescription(
            tx.localDescription.sdp, "answer"))

        first_rtpmap = next(l for l in tx.localDescription.sdp.splitlines()
                            if l.startswith("a=rtpmap"))
        check("answer lists H265 as the first video codec",
              used and "H265" in first_rtpmap, first_rtpmap)
        check("prefer_h265 reports a usable HEVC match", bool(used))

        track.cap = FakeCap2()
        got = []
        rxtrack = rx.getReceivers()[0].track
        t_end = time.monotonic() + 4
        while time.monotonic() < t_end and len(got) < 30:
            try:
                got.append(await asyncio.wait_for(rxtrack.recv(), 2))
            except Exception:  # noqa: BLE001
                break
        send_enc = getattr(tx.getTransceivers()[0].sender,
                           "_RTCRtpSender__encoder", None)
        check("sender encoder is H265Encoder after negotiation",
              type(send_enc).__name__ == "H265Encoder",
              type(send_enc).__name__)
        check(f"HEVC frames decoded end to end (got {len(got)})",
              len(got) >= 10)
        track.cap.stop()
        await tx.close()
        await rx.close()

    asyncio.run(h265_e2e())
else:
    print("  SKIP h265 section — libx265 not available in this env")

print()
print(f"video: {len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
