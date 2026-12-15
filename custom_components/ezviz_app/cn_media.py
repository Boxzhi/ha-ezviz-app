"""Bounded EZVIZ cloud media detection and RTP Annex-B reconstruction.

The VTM/VTDU ECDH layer carries different inner formats on different camera
families. MPEG-PS is not a universal payload; H.264/H.265 RTP (RFC 6184 / RFC
7798) and MPEG-TS are also supported here. No raw media is logged or stored.

RTP video supports camera verification-code decryption. Secondary RTP payloads
are inspected conservatively for RFC 3640 AAC-hbr or RFC 3551 static G.711.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from .protocol import PackSplitter
from .cn_audio import CloudRtpAudio
from .cn_source_video import SourceVideoProbe

_START = b"\x00\x00\x00\x01"
_PS = b"\x00\x00\x01\xba"
_H264_PROFILES = frozenset((44, 66, 77, 83, 86, 88, 100, 110, 118, 122, 128,
                            134, 135, 138, 139, 244))
_VIDEO_MAX_NAL = 4 * 1024 * 1024
_PREFIX_MAX = 2 * 1024 * 1024


class MediaFormatError(Exception):
    """Fixed, non-sensitive transport/codec failure reason."""


@dataclass(frozen=True)
class RtpPacket:
    pt: int
    sequence: int
    timestamp: int
    ssrc: int
    payload: bytes


def parse_rtp(data: bytes) -> RtpPacket | None:
    """Parse a single RTP frame incl. CSRC/extension/padding; never infer PT=video."""
    if len(data) < 12 or data[0] >> 6 != 2:
        return None
    offset = 12 + (data[0] & 15) * 4
    if offset > len(data):
        return None
    if data[0] & 0x10:
        if offset + 4 > len(data):
            return None
        n = int.from_bytes(data[offset+2:offset+4], "big") * 4
        offset += 4 + n
        if offset > len(data):
            return None
    stop = len(data)
    if data[0] & 0x20:
        padding = data[-1]
        if not padding or padding > stop - offset:
            return None
        stop -= padding
    return RtpPacket(data[1] & 0x7F, int.from_bytes(data[2:4], "big"),
                     int.from_bytes(data[4:8], "big"),
                     int.from_bytes(data[8:12], "big"), data[offset:stop])


def _nal_codec(nal: bytes) -> str | None:
    if len(nal) < 2 or nal[0] & 0x80:
        return None
    if (nal[0] & 1) == 0 and (nal[1] & 7) and (nal[0] >> 1) & 63 in (32, 33, 34):
        return "hevc"
    if (nal[0] & 31) == 7 and nal[1] in _H264_PROFILES:
        return "h264"
    return None


def detect_rtp_codec(packet: RtpPacket) -> str | None:
    p = packet.payload
    detected = _nal_codec(p)
    if detected:
        return detected
    if len(p) < 3:
        return None
    # H.264 STAP-A and HEVC aggregation packets contain length-prefixed NALs.
    offset, expected = (1, "h264") if (p[0] & 31) == 24 else (0, "")
    if p[0] == 0x60 and (p[1] & 7):
        offset, expected = 2, "hevc"
    if offset:
        while offset + 2 <= len(p):
            n = int.from_bytes(p[offset:offset+2], "big")
            offset += 2
            if n == 0 or offset + n > len(p):
                return None
            if _nal_codec(p[offset:offset+n]) == expected:
                return expected
            offset += n
    # Parameter-set fragments: FU-A (H264), FU (HEVC).
    if len(p) >= 4 and (p[0] & 31) == 28 and (p[1] & 0x80) and (p[1] & 31) == 7:
        return _nal_codec(bytes([(p[0] & 0xE0) | 7]) + p[2:])
    if len(p) >= 5 and (p[0] >> 1) & 63 == 49 and p[2] & 0x80 and (p[2] & 63) in (32, 33):
        return _nal_codec(bytes([(p[0] & 0x81) | ((p[2] & 63) << 1), p[1]]) + p[3:])
    return None


def decrypt_rtp_nal(nal: bytes, code: str, codec: str) -> bytes:
    """Decrypt the codec NAL AES-ECB prefix after RTP reassembly.

    Same verified Hikvision prefix scheme as pyezvizapi's PS decoder, but
    operates on an *entire* NAL instead of searching ciphertext for Annex-B
    markers (which could produce spurious boundaries). Only call this if the
    device is known to have video encryption enabled.
    """
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    header_size = 1 if codec == "h264" else 2
    if len(nal) <= header_size:
        return nal
    count = min(4096, len(nal) - header_size) // 16 * 16
    if not count:
        return nal
    aes_key = code.encode("utf-8").ljust(16, b"\0")[:16]
    decryptor = Cipher(algorithms.AES(aes_key), modes.ECB()).decryptor()
    clear = decryptor.update(nal[header_size:header_size + count]) + decryptor.finalize()
    return nal[:header_size] + clear + nal[header_size + count:]


class RtpVideo:
    """Reassemble a chosen RTP payload type, retaining only parameter sets and one FU."""
    def __init__(self, codec: str, payload_type: int, *, verify_code: str | None = None):
        if codec not in ("h264", "hevc"):
            raise ValueError(codec)
        self.codec, self.pt = codec, payload_type
        self.verify_code = verify_code
        self.decrypt_count = 0
        self.params: dict[int, bytes] = {}
        self.frag: bytearray | None = None
        self.frag_seq: int | None = None
        self.frag_stamp: int | None = None
        self.frag_ssrc: int | None = None
        self.packets = 0
        self.ignored = 0
        self.dropped = 0
        self.drop_reasons: dict[str, int] = {}
        self.keyframes = 0
        self.source_probe = SourceVideoProbe(codec)

    def _drop(self, reason: str) -> None:
        self.dropped += 1
        self.drop_reasons[reason] = self.drop_reasons.get(reason, 0) + 1

    def _nal_type(self, nal: bytes) -> int:
        return (nal[0] & 31) if self.codec == "h264" else ((nal[0] >> 1) & 63)

    def _units(self, p: RtpPacket) -> list[bytes]:
        data = p.payload
        if not data:
            return []
        tp = self._nal_type(data)
        h264 = self.codec == "h264"
        single_max = 23 if h264 else 47
        if (not h264 and 0 <= tp <= single_max) or (h264 and 1 <= tp <= single_max):
            self.frag = None
            return [data]
        if tp == (24 if h264 else 48):
            self.frag = None
            offset = 1 if h264 else 2
            out = []
            while offset + 2 <= len(data):
                n = int.from_bytes(data[offset:offset + 2], "big")
                offset += 2
                if not n or n > _VIDEO_MAX_NAL or offset + n > len(data):
                    self._drop("invalid_aggregation")
                    return []
                out.append(data[offset:offset+n]); offset += n
            if offset != len(data):
                self._drop("invalid_aggregation")
                return []
            return out
        if tp != (28 if h264 else 49):
            self.frag = None
            self._drop("unsupported_nal_packetization")
            return []
        header_len = 2 if h264 else 3
        if len(data) <= header_len:
            self._drop("short_fragment")
            self.frag = None
            return []
        flag = data[1] if h264 else data[2]
        begin, end, orig_type = bool(flag & 0x80), bool(flag & 0x40), flag & 63 if not h264 else flag & 31
        if begin:
            reconstructed = (bytes([(data[0] & 0xE0) | orig_type]) if h264 else
                             bytes([(data[0] & 0x81) | (orig_type << 1), data[1]]))
            self.frag = bytearray(reconstructed + data[header_len:])
            self.frag_seq, self.frag_stamp, self.frag_ssrc = p.sequence, p.timestamp, p.ssrc
        elif (self.frag is None or self.frag_seq is None or
              p.sequence != ((self.frag_seq + 1) & 0xFFFF) or
              p.timestamp != self.frag_stamp or p.ssrc != self.frag_ssrc):
            # Count each rejected packet once, distinguish orphan fragments
            # from gaps/changed timestamps/SSRC without relaxing reassembly.
            if self.frag is None or self.frag_seq is None:
                reason = "fragment_missing_start"
            elif p.ssrc != self.frag_ssrc:
                reason = "fragment_ssrc_mismatch"
            elif p.timestamp != self.frag_stamp:
                reason = "fragment_timestamp_mismatch"
            else:
                reason = "fragment_sequence_gap"
            self.frag = None
            self._drop(reason)
            return []
        else:
            self.frag.extend(data[header_len:])
            self.frag_seq = p.sequence
        if self.frag is None:
            return []
        if len(self.frag) > _VIDEO_MAX_NAL:
            self.frag = None; self._drop("oversized_nal")
            return []
        if end:
            nal = bytes(self.frag)
            self.frag = None
            return [nal]
        return []

    def feed(self, packet: bytes) -> list[tuple[bytes, bool]]:
        p = parse_rtp(packet)
        if p is None:
            self._drop("invalid_rtp_header")
            return []
        if p.pt != self.pt:
            self.ignored += 1
            return []
        self.packets += 1
        out = []
        for nal in self._units(p):
            if self.verify_code:
                nal = decrypt_rtp_nal(nal, self.verify_code, self.codec)
                self.decrypt_count += 1
            tp = self._nal_type(nal)
            self.source_probe.observe(nal, p.timestamp)
            if tp in ((7, 8) if self.codec == "h264" else (32, 33, 34)):
                self.params[tp] = nal
            is_key = tp == 5 if self.codec == "h264" else tp in (16, 17, 18, 19, 20, 21)
            payload = _START + nal
            if is_key:
                # Precede the first RAP/IDR with its codec parameter sets, so
                # late stream joins don't hand FFmpeg an undecodable slice.
                orders = (7, 8) if self.codec == "h264" else (32, 33, 34)
                payload = b"".join(_START+self.params[x] for x in orders if x in self.params) + payload
                self.keyframes += 1
            out.append((payload, is_key, p.timestamp))
        return out


def _has_ts_sync(data: bytes) -> bool:
    if len(data) < 564:
        return False
    for i in range(min(188, len(data)-563)):
        if data[i] == 0x47 and data[i+188] == 0x47 and data[i+376] == 0x47:
            return True
    return False


class MediaRouter:
    """Identify MPEG-PS/TS or RTP, and emit the container/Annex-B input for FFmpeg."""
    def __init__(self, *, has_video_code: bool, verify_code: str | None = None):
        self._verify_code = verify_code
        self.transport = "probing"
        self.codec = "unknown"
        self.ffmpeg_format = "mpeg"
        self.ps = PackSplitter(skip_first_group=has_video_code)
        self.rtp: RtpVideo | None = None
        self._pending: list[bytes] = []
        self._bytes_pending = 0
        self._probe_chunks = 0
        self._rtp_count = 0
        self.rtp_packet_count = 0
        self.rtp_dropped = 0
        self.rtp_invalid_headers = 0
        self.rtp_drop_reasons: dict[str, int] = {}
        self.rtp_other = 0
        self.ps_pack_signatures = 0
        self.psm_signatures = 0
        self.rtp_video_pt: int | None = None
        self.audio = CloudRtpAudio()
        self.other_rtp_types: dict[int, int] = {}
        self._audio_out: list[tuple[bytes, int]] = []

    def take_audio(self) -> list[bytes]:
        pending, self._audio_out = self._audio_out, []
        return pending

    def _choose(self, transport: str) -> None:
        self.transport = transport
        if transport == "mpeg_ps":
            self.ffmpeg_format = "mpeg"
        elif transport == "mpeg_ts":
            self.ffmpeg_format = "mpegts"
        elif transport == "rtp":
            self.ffmpeg_format = "unknown"

    def feed(self, data: bytes) -> list[tuple[bytes, bool]]:
        if not data:
            return []
        if self.transport == "probing":
            self._pending.append(data)
            self._bytes_pending += len(data)
            self._probe_chunks += 1
            combined = b"".join(self._pending)
            if _PS in combined:
                self._choose("mpeg_ps")
            elif _has_ts_sync(combined):
                self._choose("mpeg_ts")
            else:
                if parse_rtp(data):
                    self._rtp_count += 1
                if self._rtp_count >= 3:
                    self._choose("rtp")
            if self.transport == "probing":
                if self._probe_chunks > 48 or self._bytes_pending > _PREFIX_MAX:
                    raise MediaFormatError("unrecognized_inner_media_format")
                return []
            pending = self._pending
            self._pending = []
            self._bytes_pending = 0
            results = []
            for part in pending:
                results.extend(self._feed_chosen(part))
            return results
        return self._feed_chosen(data)

    def _feed_chosen(self, data: bytes) -> list[tuple[bytes, bool]]:
        if self.transport == "mpeg_ps":
            self.ps_pack_signatures += data.count(_PS)
            self.psm_signatures += data.count(b"\x00\x00\x01\xbc")
            return self.ps.feed(data)
        if self.transport == "mpeg_ts":
            return [(data, True)]
        p = parse_rtp(data)
        if p is None:
            self.rtp_invalid_headers += 1
            self.rtp_dropped += 1
            self.rtp_drop_reasons["invalid_rtp_header"] = self.rtp_invalid_headers
            return []
        if self.rtp is None:
            c = detect_rtp_codec(p)
            self._pending.append(data)
            self._bytes_pending += len(data)
            if c:
                self.codec = c
                self.ffmpeg_format = c
                self.rtp_video_pt = p.pt
                self.rtp = RtpVideo(c, p.pt, verify_code=self._verify_code)
                pending = self._pending
                self._pending = []
                self._bytes_pending = 0
                result = []
                for part in pending:
                    result.extend(self.rtp.feed(part))
                self._sync_rtp_counts()
                return result
            if self._bytes_pending > _PREFIX_MAX:
                self._pending.clear()
                self._bytes_pending = 0
                raise MediaFormatError("rtp_video_codec_not_detected")
            return []
        out = self.rtp.feed(data)
        if p.pt != self.rtp.pt:
            if len(self.other_rtp_types) < 8 or p.pt in self.other_rtp_types:
                self.other_rtp_types[p.pt] = self.other_rtp_types.get(p.pt, 0) + 1
            if p.payload:
                frames = self.audio.feed(p.pt, p.payload)
                if frames:
                    # RFC3640 AAC-LC uses one 1024-sample AU per 16kHz RTP tick.
                    # A newly detected PT may return the first two buffered AUs.
                    self._audio_out.extend((frame, (p.timestamp - (len(frames) - 1 - i) * 1024) & 0xffffffff)
                                           for i, frame in enumerate(frames))
        self._sync_rtp_counts()
        return out

    def _sync_rtp_counts(self) -> None:
        assert self.rtp is not None
        self.rtp_packet_count = self.rtp.packets
        self.rtp_dropped = self.rtp.dropped + self.rtp_invalid_headers
        self.rtp_drop_reasons = dict(self.rtp.drop_reasons)
        if self.rtp_invalid_headers:
            self.rtp_drop_reasons["invalid_rtp_header"] = self.rtp_drop_reasons.get("invalid_rtp_header", 0) + self.rtp_invalid_headers
        self.rtp_other = self.rtp.ignored
