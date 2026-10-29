"""H.265 (HEVC) support for aiortc — task #15.

aiortc 1.15 ships VP8 and H264 only. This module adds video/H265:

* registers the codec (+ rtx) in ``aiortc.codecs.CODECS["video"]`` so it
  appears in ``RTCRtpSender.getCapabilities("video")`` and can be matched
  against a controller's offer (aiortc treats non-H264 codecs as
  name+clockrate matches, adopting the remote payload type — so browser
  fmtp variants like ``profile-id``/``tx-mode`` all match);
* provides an ``H265Encoder`` backed by PyAV/libx265 with the same
  target_bitrate/force_keyframe contract as aiortc's H264Encoder, and
  RFC 7798 RTP packetization (single NAL unit + Fragmentation Unit;
  Aggregation Packets are optional in the RFC and are not emitted);
* provides the matching depayload + decoder so aiortc↔aiortc tests and
  any future receive path work end to end;
* ``prefer_h265(pc)`` reorders the negotiated codec list so the agent
  answers and sends with HEVC whenever the controller offered it.

Nothing here changes the default H264 path: ``install()`` only APPENDS a
codec and wraps the encoder/decoder dispatchers; if the controller never
offers H265, negotiation simply picks H264 as before.

Packetization notes (RFC 7798): a HEVC NAL header is TWO bytes,
nal_unit_type = (b0 >> 1) & 0x3F.  FU packets carry PayloadHdr with type 49
plus a one-byte FU header (S | E | fu_type).  Depayload reconstructs
Annex-B (00 00 00 01 + NAL) per packet, like aiortc's h264 depayload — the
jitter buffer concatenates fragments.
"""

from __future__ import annotations

import fractions
import logging
import math
from typing import Iterator, Optional

import av
from av.frame import Frame
from av.packet import Packet
from av.video.codeccontext import VideoCodecContext

from aiortc.codecs.base import Encoder, Decoder
from aiortc.rtcrtpparameters import RTCRtcpFeedback
from aiortc.jitterbuffer import JitterFrame
from aiortc.mediastreams import VIDEO_TIME_BASE, convert_timebase

logger = logging.getLogger(__name__)

DEFAULT_BITRATE = 1000000  # 1 Mbps — agent's tune_encoder_defaults raises it
MIN_BITRATE = 500000
# NOTE (parity with aiortc's H264Encoder, which has NO ceiling): the old
# 3 Mbps cap silently starved agents launched with --bitrate 6000 — the
# encoder clamped to 3M while the same flag gave H.264 the full 6M. Keep a
# sane ceiling (H.265 never needs more than this at the resolutions the
# agent serves) but make it far above every documented --bitrate default.
MAX_BITRATE = 20000000

MAX_FRAME_RATE = 30
PACKET_MAX = 1300

HEVC_NAL_HEADER_SIZE = 2
FU_HEADER_SIZE = 1
# RFC 7798 payload-structure types:
NAL_TYPE_AP = 48  # aggregation packet (not emitted, parsed for completeness)
NAL_TYPE_FU = 49  # fragmentation unit


def available() -> bool:
    """True when the local PyAV build can encode HEVC (libx265)."""
    try:
        av.Codec("libx265", "w")
        return True
    except Exception:  # noqa: BLE001
        return False


# ───────────────────────── bitstream helpers ────────────────────────────


def _split_bitstream(buf: bytes) -> Iterator[bytes]:
    """Yield NAL units without their Annex-B start codes (00 00 01 /
    00 00 00 01). Same algorithm as aiortc's h264 encoder."""
    i = 0
    while True:
        i = buf.find(b"\x00\x00\x01", i)
        if i == -1:
            return
        i += 3
        nal_start = i
        i = buf.find(b"\x00\x00\x01", i)
        if i == -1:
            yield buf[nal_start:len(buf)]
            return
        elif buf[i - 1] == 0:
            yield buf[nal_start:i - 1]
        else:
            yield buf[nal_start:i]


def _fu_packets(nalu: bytes) -> list[bytes]:
    """Fragment one HEVC NAL into RFC 7798 Fragmentation Units (type 49)."""
    available_size = PACKET_MAX - HEVC_NAL_HEADER_SIZE - FU_HEADER_SIZE
    payload_size = len(nalu) - HEVC_NAL_HEADER_SIZE
    num_packets = math.ceil(payload_size / available_size)
    num_larger_packets = payload_size % num_packets
    package_size = payload_size // num_packets

    # PayloadHdr: keep F + LayerId(+Tid) from the original header, force
    # nal_unit_type to 49.
    hdr = bytes([(nalu[0] & 0x81) | (NAL_TYPE_FU << 1), nalu[1]])
    nal_type = (nalu[0] >> 1) & 0x3F

    fu_start = bytes([0x80 | nal_type])   # S=1
    fu_middle = bytes([nal_type])
    fu_end = bytes([0x40 | nal_type])     # E=1

    packages = []
    offset = HEVC_NAL_HEADER_SIZE
    fu_header = fu_start
    while offset < len(nalu):
        if num_larger_packets > 0:
            num_larger_packets -= 1
            payload = nalu[offset:offset + package_size + 1]
            offset += package_size + 1
        else:
            payload = nalu[offset:offset + package_size]
            offset += package_size
        if offset == len(nalu):
            fu_header = fu_end
        packages.append(hdr + fu_header + payload)
        fu_header = fu_middle
    assert offset == len(nalu), "incorrect fragment data"
    return packages


def packetize(nals: Iterator[bytes]) -> list[bytes]:
    """Turn Annex-B NAL units into RTP payloads: small NALs go out as
    single NAL unit packets, oversized ones as Fragmentation Units."""
    packages = []
    for nalu in nals:
        if len(nalu) > PACKET_MAX:
            packages.extend(_fu_packets(nalu))
        else:
            packages.append(nalu)
    return packages


def depayload(payload: bytes) -> bytes:
    """RFC 7798 payload → Annex-B bytes. Called once per RTP packet by
    aiortc's receiver; the jitter buffer concatenates the fragments."""
    if len(payload) < HEVC_NAL_HEADER_SIZE:
        raise ValueError("NAL unit is too short")
    nal_type = (payload[0] >> 1) & 0x3F
    if nal_type == NAL_TYPE_FU:
        if len(payload) < HEVC_NAL_HEADER_SIZE + FU_HEADER_SIZE:
            raise ValueError("FU header is truncated")
        fu_header = payload[2]
        fu_type = fu_header & 0x3F
        out = b""
        if fu_header & 0x80:  # S=1 → reconstruct the original NAL header
            out += b"\x00\x00\x00\x01"
            out += bytes([(payload[0] & 0x81) | (fu_type << 1), payload[1]])
        elif not (fu_header & 0x7F):
            raise ValueError("FU packet with neither S nor a NAL type")
        out += payload[3:]
        return out
    elif nal_type == NAL_TYPE_AP:
        # aggregation packet: [2-byte size][NALU]... → Annex-B
        pos, out = HEVC_NAL_HEADER_SIZE, b""
        while pos < len(payload):
            if len(payload) < pos + 2:
                raise ValueError("AP length field is truncated")
            nalu_size = int.from_bytes(payload[pos:pos + 2], "big")
            pos += 2
            if len(payload) < pos + nalu_size:
                raise ValueError("AP data is truncated")
            out += b"\x00\x00\x00\x01" + payload[pos:pos + nalu_size]
            pos += nalu_size
        return out
    else:
        # single NAL unit packet
        if nal_type > 40:
            raise ValueError(f"NAL unit type {nal_type} is out of range")
        return b"\x00\x00\x00\x01" + payload


# ───────────────────────── encoder / decoder ────────────────────────────


class H265Decoder(Decoder):
    def __init__(self) -> None:
        self.codec = av.CodecContext.create("hevc", "r")

    def decode(self, encoded_frame: JitterFrame) -> list[Frame]:
        try:
            packet = av.Packet(encoded_frame.data)
            packet.pts = encoded_frame.timestamp
            packet.time_base = VIDEO_TIME_BASE
            return list(self.codec.decode(packet))
        except av.FFmpegError as e:
            logger.warning("H265Decoder() failed to decode, skipping: %s", e)
            return []


class H265Encoder(Encoder):
    def __init__(self) -> None:
        self.buffer_data = b""
        self.buffer_pts: Optional[int] = None
        self.codec: Optional[VideoCodecContext] = None
        self.__target_bitrate = DEFAULT_BITRATE

    def _encode_frame(self, frame: av.VideoFrame,
                      force_keyframe: bool) -> Iterator[bytes]:
        if self.codec and (
            frame.width != self.codec.width
            or frame.height != self.codec.height
            # re-key only when the target moves by more than 10%
            or abs(self.target_bitrate - self.codec.bit_rate) / self.codec.bit_rate
            > 0.1
        ):
            self.buffer_data = b""
            self.buffer_pts = None
            self.codec = None

        if force_keyframe:
            frame.pict_type = av.video.frame.PictureType.I
        else:
            # reset the picture type, otherwise no B-frames are produced
            frame.pict_type = av.video.frame.PictureType.NONE

        if self.codec is None:
            # libx265 requires even dimensions for yuv420p (libx264 pads
            # internally; x265 raises) — crop defensively, the agent's
            # ScreenTrack already guarantees even sizes.
            w = frame.width - frame.width % 2
            h = frame.height - frame.height % 2
            if (w, h) != (frame.width, frame.height):
                frame = frame.reformat(width=w, height=h)
            self.codec = av.CodecContext.create("libx265", "w")
            self.codec.width = w
            self.codec.height = h
            self.codec.bit_rate = self.target_bitrate
            self.codec.pix_fmt = "yuv420p"
            self.codec.framerate = fractions.Fraction(MAX_FRAME_RATE, 1)
            self.codec.time_base = fractions.Fraction(1, MAX_FRAME_RATE)
            self.codec.options = {
                "preset": "ultrafast",
                "tune": "zerolatency",
                # Bounded GOP: x265's default keyint is 250 (~8s at 30 fps),
                # so a viewer that misses a PLI (lossy path) or joins without
                # one would stare at macroblock garbage for up to 8 seconds.
                # keyint=60 bounds the worst case to 2 s at 30 fps / 1 s at
                # 60 fps while costing <3% bitrate on screen content.
                # Also keeps the agent console clean (x265 logs a banner
                # per re-key).
                "x265-params": "log-level=error:keyint=60",
            }

        data_to_send = b""
        for package in self.codec.encode(frame):
            data_to_send += bytes(package)

        if data_to_send:
            yield from _split_bitstream(data_to_send)

    def encode(
        self, frame: Frame, force_keyframe: bool = False
    ) -> tuple[list[bytes], int]:
        assert isinstance(frame, av.VideoFrame)
        packages = self._encode_frame(frame, force_keyframe)
        timestamp = convert_timebase(frame.pts, frame.time_base, VIDEO_TIME_BASE)
        return packetize(packages), timestamp

    def pack(self, packet: Packet) -> tuple[list[bytes], int]:
        assert isinstance(packet, av.Packet)
        packages = _split_bitstream(bytes(packet))
        timestamp = convert_timebase(packet.pts, packet.time_base, VIDEO_TIME_BASE)
        return packetize(packages), timestamp

    @property
    def target_bitrate(self) -> int:
        """Target bitrate in bits per second."""
        return self.__target_bitrate

    @target_bitrate.setter
    def target_bitrate(self, bitrate: int) -> None:
        bitrate = max(MIN_BITRATE, min(bitrate, MAX_BITRATE))
        self.__target_bitrate = bitrate


# ───────────────────────── aiortc registration ──────────────────────────

_INSTALLED = False


def install() -> bool:
    """Register video/H265 with aiortc and route it to this module's
    encoder/decoder. Idempotent; False when libx265 is unavailable."""
    global _INSTALLED
    if _INSTALLED:
        return True
    if not available():
        logger.warning("H.265 requested but libx265 is unavailable — staying on H.264")
        return False

    import aiortc.codecs as ac
    import aiortc.rtcrtpreceiver as arr
    import aiortc.rtcrtpsender as ars

    # next free dynamic payload type in the video registry
    used = {c.payloadType for c in ac.CODECS["video"]}
    pt = 96
    while pt in used:
        pt += 1
    ac.CODECS["video"].append(
        ac.RTCRtpCodecParameters(
            mimeType="video/H265",
            clockRate=90000,
            payloadType=pt,
            rtcpFeedback=[
                RTCRtcpFeedback(type="nack"),
                RTCRtcpFeedback(type="nack", parameter="pli"),
                RTCRtcpFeedback(type="goog-remb"),
            ],
        )
    )
    ac.CODECS["video"].append(
        ac.RTCRtpCodecParameters(
            mimeType="video/rtx",
            clockRate=90000,
            payloadType=pt + 1,
            parameters={"apt": pt},
        )
    )
    logger.info("H.265 registered (payload type %d)", pt)

    # dispatchers: aiortc resolves these at call time from each module's
    # namespace, so patch both the defining module and the importers.
    _orig_get_encoder = ac.get_encoder
    _orig_get_decoder = ac.get_decoder
    _orig_depayload = ac.depayload

    def get_encoder(codec):
        if codec.name.lower() == "h265":
            return H265Encoder()
        return _orig_get_encoder(codec)

    def get_decoder(codec):
        if codec.name.lower() == "h265":
            return H265Decoder()
        return _orig_get_decoder(codec)

    def depayload_codec(codec, payload):
        if codec.name.lower() == "h265":
            return depayload(payload)
        return _orig_depayload(codec, payload)

    ac.get_encoder = get_encoder
    ac.get_decoder = get_decoder
    ac.depayload = depayload_codec
    ars.get_encoder = get_encoder
    arr.get_decoder = get_decoder
    arr.depayload = depayload_codec

    _INSTALLED = True
    return True


def prefer_h265(pc) -> bool:
    """Reorder every video transceiver's negotiated codec list so H265
    (with its rtx partner) comes first — the answer will advertise HEVC
    and the sender will encode with it. Call after setRemoteDescription
    and before createAnswer. Returns True when H265 is actually usable."""
    from aiortc.codecs import is_rtx

    used = False
    for t in pc.getTransceivers():
        if t.kind != "video":
            continue
        codecs = list(getattr(t, "_codecs", []) or [])
        base = next((c for c in codecs if c.name.lower() == "h265"), None)
        if base is None:
            continue
        block, rest = [], []
        for c in codecs:
            if c is base or (is_rtx(c)
                             and c.parameters.get("apt") == base.payloadType):
                block.append(c)
            else:
                rest.append(c)
        t._codecs = block + rest
        used = True
    return used
