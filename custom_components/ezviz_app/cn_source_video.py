"""Read-only H.264/HEVC SPS and rolling compressed-input measurements.

Only already-decrypted RTP NALs are inspected. No frames or SPS bytes are
retained after processing, and no device settings/cloud operations occur.
"""
from __future__ import annotations

from collections import deque
from time import monotonic


class _Bits:
    def __init__(self, raw: bytes):
        self.data = raw
        self.offset = 0

    def read(self, n: int) -> int:
        if n < 0 or n > 64 or self.offset + n > len(self.data) * 8:
            raise ValueError("invalid_sps_bits")
        v = 0
        for _ in range(n):
            idx = self.offset >> 3
            v = (v << 1) | ((self.data[idx] >> (7 - (self.offset & 7))) & 1)
            self.offset += 1
        return v

    def ue(self) -> int:
        leading = 0
        while self.read(1) == 0:
            leading += 1
            if leading > 31:
                raise ValueError("invalid_sps_exp_golomb")
        return (1 << leading) - 1 + self.read(leading)


def parse_h264_sps_dimensions(nal: bytes) -> tuple[int, int] | None:
    """H.264 SPS display dimensions including interlace and cropping (7.3.2.1)."""
    if len(nal) < 5 or nal[0] & 0x80 or (nal[0] & 31) != 7:
        return None
    try:
        b = _Bits(_rbsp(nal[1:]))
        profile = b.read(8)
        b.read(16)  # constraints, level
        b.ue()  # SPS id
        chroma = 1
        separate = 0
        if profile in (44, 83, 86, 100, 110, 118, 122, 128, 134, 135, 138, 139, 144, 244):
            chroma = b.ue()
            if chroma > 3:
                return None
            separate = b.read(1) if chroma == 3 else 0
            b.ue(); b.ue(); b.read(1)
            if b.read(1):
                for i in range(8 if chroma != 3 else 12):
                    if b.read(1):
                        last = next_scale = 8
                        for _ in range(16 if i < 6 else 64):
                            if next_scale:
                                v = b.ue()
                                delta = (v + 1) // 2 if v & 1 else -(v // 2)
                                next_scale = (last + delta) % 256
                            last = next_scale or last
        b.ue()  # log2_max_frame_num_minus4
        poc = b.ue()
        if poc == 0:
            b.ue()
        elif poc == 1:
            b.read(1); b.ue(); b.ue()  # signed fields: same bit length
            count = b.ue()
            if count > 255:
                return None
            for _ in range(count):
                b.ue()
        elif poc != 2:
            return None
        b.ue(); b.read(1)  # reference frames, gaps allowed
        width = (b.ue() + 1) * 16
        map_units = b.ue() + 1
        frame_only = b.read(1)
        height = map_units * 16 * (2 - frame_only)
        if not frame_only:
            b.read(1)
        b.read(1)  # direct_8x8_inference_flag
        if b.read(1):
            left, right, top, bottom = (b.ue() for _ in range(4))
            cat = 0 if separate else chroma
            crop_x = 2 if cat in (1, 2) else 1
            crop_y = (2 if cat == 1 else 1) * (2 - frame_only)
            width -= (left + right) * crop_x
            height -= (top + bottom) * crop_y
        if 16 <= width <= 16384 and 16 <= height <= 16384:
            return width, height
    except (ValueError, IndexError, OverflowError):
        pass
    return None


def _rbsp(nal_payload: bytes) -> bytes:
    clean = bytearray()
    zeros = 0
    for byte in nal_payload:
        if zeros >= 2 and byte == 3:
            zeros = 0
            continue
        clean.append(byte)
        zeros = zeros + 1 if byte == 0 else 0
    return bytes(clean)


def parse_hevc_sps_dimensions(nal: bytes) -> tuple[int, int] | None:
    """Parse HEVC SPS cropped display dimensions per H.265 7.3.2.2.1.

    Handles generic profile_tier_level and sub-layer profile/level flags.
    Returns None on encrypted, malformed, or unsupported SPS, never guesses.
    """
    if len(nal) < 8 or ((nal[0] >> 1) & 63) != 33 or (nal[0] & 0x80):
        return None
    try:
        b = _Bits(_rbsp(nal[2:]))
        b.read(4)  # sps_video_parameter_set_id
        max_sub_layers = b.read(3)
        b.read(1)  # temporal_id_nesting_flag
        b.read(2 + 1 + 5 + 32)
        b.read(48)
        b.read(8)  # general profile and level
        profile_flags = [b.read(1) for _ in range(max_sub_layers)]
        level_flags = [b.read(1) for _ in range(max_sub_layers)]
        if max_sub_layers:
            b.read((8 - max_sub_layers) * 2)  # reserved_zero_2bits
        for i in range(max_sub_layers):
            if profile_flags[i]:
                b.read(2 + 1 + 5 + 32)
                b.read(48)  # sub-layer profile fields
            if level_flags[i]:
                b.read(8)
        b.ue()  # sps_seq_parameter_set_id
        chroma = b.ue()
        if chroma > 3:
            return None
        separate = b.read(1) if chroma == 3 else 0
        width = b.ue()
        height = b.ue()
        if b.read(1):  # conformance_window_flag
            crop_left, crop_right, crop_top, crop_bottom = [b.ue() for _ in range(4)]
            sub_width = 1 if chroma in (0, 3) else 2
            sub_height = 2 if chroma == 1 else 1
            if separate:
                sub_width = sub_height = 1
            width -= (crop_left + crop_right) * sub_width
            height -= (crop_top + crop_bottom) * sub_height
        if 16 <= width <= 16384 and 16 <= height <= 16384:
            return width, height
    except (ValueError, IndexError, OverflowError):
        pass
    return None


class SourceVideoProbe:
    """10-second wall-time window for distinct RTP frame timestamps and NAL bytes."""
    def __init__(self, codec: str, *, clock=monotonic):
        self.codec = codec
        self.clock = clock
        self.width: int | None = None
        self.height: int | None = None
        self._bytes: deque[tuple[float, int]] = deque()
        self._frames: deque[float] = deque()
        self._byte_sum = 0
        self._last_ts: int | None = None
        self._start: float | None = None
        self._last_input: float | None = None
        self._frame_total = 0
        self._sps_state = "not_seen"
        self.dimension_changes = 0
        self.sps_count = 0
        self._last_sps = None

    @property
    def sps_state(self) -> str:
        return self._sps_state

    def observe(self, nal: bytes, timestamp: int) -> None:
        if not nal:
            return
        now = self.clock()
        if self._start is None:
            self._start = now
        self._last_input = now
        self._bytes.append((now, len(nal)))
        self._byte_sum += len(nal)
        is_vcl = False
        if self.codec == "hevc":
            t = (nal[0] >> 1) & 63
            is_vcl = 0 <= t <= 31
            if t == 33:
                dims = parse_hevc_sps_dimensions(nal)
                self._update_dimensions(dims)
        elif self.codec == "h264":
            t = nal[0] & 31
            is_vcl = 1 <= t <= 5
            if t == 7:
                dims = parse_h264_sps_dimensions(nal)
                self._update_dimensions(dims)
        if is_vcl and timestamp != self._last_ts:
            self._last_ts = timestamp
            self._frames.append(now)
            self._frame_total += 1
        self._prune(now)

    def _update_dimensions(self, dims):
        if dims:
            self.sps_count += 1
            self._last_sps = self.clock()
            if self.width is not None and (self.width, self.height) != dims:
                self.dimension_changes += 1
            self.width, self.height = dims
            self._sps_state = "parsed"
        elif self.width is None:
            self._sps_state = "unavailable"

    def _prune(self, now: float) -> None:
        cutoff = now - 10.0
        while self._bytes and self._bytes[0][0] < cutoff:
            _, count = self._bytes.popleft()
            self._byte_sum -= count
        while self._frames and self._frames[0] < cutoff:
            self._frames.popleft()

    def metrics(self) -> dict:
        now = self.clock()
        self._prune(now)
        if self._start is None or self._last_input is None:
            return {"width":self.width,"height":self.height,"fps":None,"bitrate_kbps":None,
                    "measurement_age_s":None,"sps_state":self._sps_state,"dimension_changes":self.dimension_changes,"sps_count":self.sps_count,"sps_age_s":None}
        frame_duration = self._frames[-1] - self._frames[0] if len(self._frames) > 1 else 0
        fps = (len(self._frames)-1) / frame_duration if frame_duration >= 0.5 else None
        # Use at least 2 seconds of sampling. A burst is not a representative bitrate.
        duration = min(10.0, max(0.0, now - self._start))
        kbps = (self._byte_sum * 8 / duration / 1000) if duration >= 2 else None
        return {"width":self.width,"height":self.height,
                "fps":round(fps,2) if fps is not None else None,
                "bitrate_kbps":round(kbps,2) if kbps is not None else None,
                "measurement_age_s":round(now-self._last_input,2),"sps_state":self._sps_state,
                "dimension_changes":self.dimension_changes,"sps_count":self.sps_count,
                "sps_age_s":round(now-self._last_sps,2) if self._last_sps is not None else None}


class TsOutputDimensions:
    """Passive, bounded MPEG-TS video PES SPS observer. Never modifies output.

    Inspects at most 64 KiB of each video PES (parameter sets precede pictures).
    No audio or media data are exposed, and absent SPS stays unknown.
    """
    _LIMIT = 65536

    def __init__(self, codec: str):
        self.codec = codec
        self.width = self.height = None
        self.changes = 0
        self.count = 0
        self._pid = None
        self._tail = b""
        self._pes = bytearray()
        self._collect = False

    def _finish(self):
        if not self._pes:
            return
        import re
        raw = bytes(self._pes)
        self._pes.clear()
        self._collect = False
        if len(raw) < 9:
            return
        raw = raw[9 + raw[8]:]
        for nal in re.split(rb'\x00\x00(?:\x00)?\x01', raw)[1:]:
            if not nal:
                continue
            if self.codec == 'hevc':
                t = (nal[0] >> 1) & 63
                if t <= 31:
                    break
                dims = parse_hevc_sps_dimensions(nal) if t == 33 else None
            else:
                t = nal[0] & 31
                if 1 <= t <= 5:
                    break
                dims = parse_h264_sps_dimensions(nal) if t == 7 else None
            if dims:
                if self.width is not None and (self.width, self.height) != dims:
                    self.changes += 1
                self.width, self.height = dims
                self.count += 1

    def feed(self, chunk: bytes):
        raw = self._tail + chunk
        pos = 0
        while pos + 188 <= len(raw):
            if raw[pos] != 0x47:
                pos += 1
                continue
            p = raw[pos:pos+188]
            pos += 188
            if p[1] & 0x80 or p[3] & 0xc0 or not p[3] & 0x10:
                continue
            pid = ((p[1] & 31) << 8) | p[2]
            start = bool(p[1] & 0x40)
            off = 4 + (1 + p[4] if p[3] & 0x20 else 0)
            if off >= 188:
                continue
            payload = p[off:]
            if start:
                if self._pid == pid:
                    self._finish()
                    self._collect = False
                if payload[:3] == b'\x00\x00\x01' and len(payload) >= 4 and 0xe0 <= payload[3] <= 0xef:
                    self._pid = pid
                    self._collect = True
            if pid == self._pid and self._collect:
                self._pes.extend(payload[:self._LIMIT-len(self._pes)])
                if len(self._pes) >= self._LIMIT:
                    self._finish()
        self._tail = raw[pos:]
