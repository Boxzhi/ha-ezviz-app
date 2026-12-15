"""Conservative RFC 3640 AAC-hbr detection and ADTS framing for EZVIZ RTP.

Only a structurally valid AAC Access-Unit section, observed more than once on a
non-video payload type, may enable audio. Sample rate comes from the observed
EZVIZ AAC-hbr family convention (AAC-LC 16 kHz); it is not inferred from RTP.
No audio payloads, credentials, or microphone recordings are persisted.
"""
from __future__ import annotations

from dataclasses import dataclass, field

MAX_AU_BYTES = (1 << 13) - 8
MAX_AUS_PER_PACKET = 8


def parse_aac_hbr(payload: bytes) -> tuple[bytes, ...] | None:
    """AAC-hbr mode: 13-bit AU size + 3-bit AU-index per 16-bit header.

    Reject partial units, residual bytes, invalid bit lengths and oversized
    allocations rather than guessing an audio codec from the RTP payload type.
    """
    if len(payload) < 5:
        return None
    bits = int.from_bytes(payload[:2], 'big')
    if bits == 0 or bits % 16:
        return None
    count = bits // 16
    if count > MAX_AUS_PER_PACKET:
        return None
    offset = 2 + 2 * count
    if offset > len(payload):
        return None
    sizes = [int.from_bytes(payload[2 + i * 2:4 + i * 2], 'big') >> 3
             for i in range(count)]
    if any(s < 1 or s > MAX_AU_BYTES for s in sizes) or sum(sizes) != len(payload) - offset:
        return None
    units = []
    for size in sizes:
        units.append(payload[offset:offset + size])
        offset += size
    return tuple(units)


def aac_channels(units: tuple[bytes, ...]) -> int | None:
    """Raw AAC element ID 0=SCE(mono), 1=CPE(stereo); other IDs unknown."""
    for unit in units:
        element = unit[0] >> 5
        if element == 0:
            return 1
        if element == 1:
            return 2
    return None


def adts_frame(unit: bytes, *, rate_index: int = 8, channels: int = 1) -> bytes:
    """Build AAC-LC ADTS, default sampling-frequency index 8 = 16000 Hz."""
    size = len(unit) + 7
    if size > 8191 or not 0 <= rate_index <= 12 or channels not in (1, 2):
        raise ValueError('unsupported_aac_audio_config')
    return bytes((0xff, 0xf1,
                  (1 << 6) | (rate_index << 2) | (channels >> 2),
                  ((channels & 3) << 6) | (size >> 11),
                  (size >> 3) & 0xff,
                  ((size & 7) << 5) | 0x1f,
                  0xfc)) + unit


def decrypt_aac_access_unit(unit: bytes, verify_code: str) -> bytes:
    """Decode vendor encrypted AAC-LC AU with the video media key.

    Hikvision/EZVIZ IDMX may AES-ECB-encrypt entire 16-byte blocks of the
    AAC access unit, leaving its partial trailing block in place. This is
    camera-protocol compatibility, not a generic-purpose encryption mode.
    Do not call without a decoder-confirmed encrypted audio profile.
    """
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    if not isinstance(verify_code, str) or not verify_code:
        raise ValueError("missing_aac_media_key")
    size = len(unit) - len(unit) % 16
    if size == 0:
        return unit
    aes_key = verify_code.encode("utf-8").ljust(16, b"\0")[:16]
    decoder = Cipher(algorithms.AES(aes_key), modes.ECB()).decryptor()
    return decoder.update(unit[:size]) + decoder.finalize() + unit[size:]


def reframe_adts_sample(data: bytes, channels: int, *, decrypt_key: str | None = None) -> bytes:
    """Rebuild only the ADTS headers of a bounded in-memory AAC probe.

    Raw AAC Access Units are untouched. This permits independent mono/stereo
    decoder checks without persisting the user's microphone audio.
    """
    if channels not in (1, 2) or len(data) > 1_000_000:
        raise ValueError("invalid_audio_probe")
    out = bytearray()
    offset = 0
    frames = 0
    while offset + 7 <= len(data):
        head = data[offset:offset + 7]
        if head[0] != 0xff or (head[1] & 0xf6) != 0xf0 or head[1] & 1 != 1:
            raise ValueError("invalid_adts_header")
        size = ((head[3] & 3) << 11) | (head[4] << 3) | (head[5] >> 5)
        if size <= 7 or offset + size > len(data):
            raise ValueError("invalid_adts_size")
        rate_index = (head[2] >> 2) & 0x0f
        body = data[offset + 7:offset + size]
        if decrypt_key is not None:
            body = decrypt_aac_access_unit(body, decrypt_key)
        out += adts_frame(body, rate_index=rate_index, channels=channels)
        offset += size
        frames += 1
    if offset != len(data) or not frames:
        raise ValueError("incomplete_adts_sample")
    return bytes(out)


def reframe_one_adts(frame: bytes, channels: int, *, decrypt_key: str | None = None) -> bytes:
    """Apply only a decoder-verified AAC media profile to one complete AU."""
    return reframe_adts_sample(frame, channels, decrypt_key=decrypt_key)


@dataclass
class AacHbrAudio:
    """Detect an independent non-video RTP payload type without false positives."""

    payload_type: int | None = None
    sample_rate: int = 16000  # SDK-family SDP convention; verify on hardware if pitch is off.
    channels: int = 1
    rtp_packets: int = 0
    access_units: int = 0
    invalid_packets: int = 0
    adts_bytes: int = 0
    _candidates: dict[int, list[tuple[bytes, ...]]] = field(default_factory=dict)

    def feed(self, pt: int, payload: bytes) -> tuple[bytes, ...]:
        if self.payload_type is not None and pt != self.payload_type:
            return ()
        units = parse_aac_hbr(payload)
        if units is None:
            if self.payload_type == pt:
                self.invalid_packets += 1
            return ()
        if self.payload_type is None:
            matches = self._candidates.setdefault(pt, [])
            if len(self._candidates) > 8:
                self._candidates.pop(next(iter(self._candidates)))
            matches.append(units)
            if len(matches) < 2:
                return ()
            self.payload_type = pt
            all_units = tuple(x for candidate in matches for x in candidate)
            self._candidates.clear()
            configured = aac_channels(all_units)
            if configured:
                self.channels = configured
            return self._frame(all_units, packet_count=2)
        detected = aac_channels(units)
        if detected and self.access_units < 8:
            self.channels = detected
        return self._frame(units, packet_count=1)

    def _frame(self, units: tuple[bytes, ...], *, packet_count: int) -> tuple[bytes, ...]:
        self.rtp_packets += packet_count
        self.access_units += len(units)
        frames = tuple(adts_frame(unit, channels=self.channels) for unit in units)
        self.adts_bytes += sum(map(len, frames))
        return frames


class CloudRtpAudio:
    """Conservative AAC-hbr or RFC 3551 static G.711 audio detector.

    Dynamic RTP payload types cannot be labeled G.711 without an SDP/codec
    descriptor. Only standard static PT=0/8 are accepted for G.711.
    """

    def __init__(self) -> None:
        self.aac = AacHbrAudio()
        self.codec = "not_detected"
        self.payload_type: int | None = None
        self.sample_rate = 16000
        self.channels = 1
        self.rtp_packets = 0
        self.access_units = 0
        self.invalid_packets = 0
        self.adts_bytes = 0
        self._g711_pending: dict[int, list[bytes]] = {}

    def feed(self, pt: int, payload: bytes) -> tuple[bytes, ...]:
        if self.codec in ("g711_alaw", "g711_mulaw"):
            if pt != self.payload_type:
                return ()
            if not 20 <= len(payload) <= 4096:
                self.invalid_packets += 1
                return ()
            self.rtp_packets += 1
            self.access_units += 1
            return (payload,)
        if self.codec == "aac_hbr":
            out = self.aac.feed(pt, payload)
            self._update_aac_stats()
            return out
        if pt in (0, 8) and 20 <= len(payload) <= 4096:
            pending = self._g711_pending.setdefault(pt, [])
            pending.append(payload)
            if len(pending) < 2:
                return ()
            self.codec = "g711_mulaw" if pt == 0 else "g711_alaw"
            self.payload_type = pt
            self.sample_rate = 8000
            self.channels = 1
            self.rtp_packets = self.access_units = len(pending)
            self._g711_pending.clear()
            return tuple(pending)
        out = self.aac.feed(pt, payload)
        if self.aac.payload_type is not None:
            self.codec = "aac_hbr"
            self.payload_type = self.aac.payload_type
            self._update_aac_stats()
        return out

    def _update_aac_stats(self) -> None:
        self.sample_rate = self.aac.sample_rate
        self.channels = self.aac.channels
        self.rtp_packets = self.aac.rtp_packets
        self.access_units = self.aac.access_units
        self.adts_bytes = self.aac.adts_bytes
        self.invalid_packets = self.aac.invalid_packets
