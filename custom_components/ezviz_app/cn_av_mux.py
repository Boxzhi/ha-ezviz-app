"""Single-input MPEG-TS mux for timestamped EZVIZ RTP H.264/HEVC + AAC.

H8 cloud RTP uses separate video (90 kHz) and AAC (16 kHz) timestamp clocks.
We map each clock to a shared monotonic presentation timeline, then write one
MPEG-TS stream with PAT, PMT, PCR and individually timestamped PES. This lets
FFmpeg consume one input, rather than probing two mutually-blocking live pipes.
Nothing here records raw media, passwords or session tokens.
"""
from __future__ import annotations

from dataclasses import dataclass

TS_PACKET_SIZE = 188
VIDEO_PID = 0x101
AUDIO_PID = 0x102
PMT_PID = 0x100
TIMEBASE = 90000
PTS_START = TIMEBASE  # allow one second of timestamp headroom


@dataclass(frozen=True)
class RtpTime:
    """Timestamp and arrival time of one whole RTP NAL/AAC AU."""

    timestamp: int
    clock_rate: int
    observed_ns: int


class RtpClockMap:
    """Map distinct RTP clocks into a shared 90-kHz timeline, including wraparound."""

    def __init__(self) -> None:
        self.epoch_ns: int | None = None
        self._streams: dict[str, tuple[int, int, int, int]] = {}
        self._last: dict[str, int] = {}
        self._base = PTS_START

    def rebase(self) -> None:
        """Start a new RTP epoch without rewinding the existing MPEG-TS clock.

        Keep the gap compact: do not synthesize minutes of video for a cloud cut.
        The next track origins are anchored relative to their first arrivals.
        """
        self._base = max(self._last.values(), default=PTS_START) + 6000
        self.epoch_ns = None
        self._streams.clear()

    def pts(self, kind: str, stamp: RtpTime) -> int:
        if stamp.clock_rate not in (90000, 16000, 8000):
            raise ValueError("unsupported_rtp_clock")
        if self.epoch_ns is None:
            self.epoch_ns = stamp.observed_ns
        if kind not in self._streams:
            # A fixed anchor per stream uses the arrival difference once; for
            # later packets use their RTP ticks, not network jitter arrival.
            start_90k = self._base + round((stamp.observed_ns - self.epoch_ns) * 90_000 / 1_000_000_000)
            self._streams[kind] = (stamp.timestamp, stamp.clock_rate, start_90k, stamp.observed_ns)
        first_ts, rate, base, _ = self._streams[kind]
        if rate != stamp.clock_rate:
            raise ValueError("rtp_clock_rate_changed")
        delta = (stamp.timestamp - first_ts) & 0xffffffff
        # A backward jump must not advance almost 2^32 units.
        if delta >= 0x80000000:
            delta = 0
        pts = base + round(delta * TIMEBASE / rate)
        prev = self._last.get(kind)
        if prev is not None and pts < prev:
            # Do not let RTP timestamp jitter/reordering make PES nonmonotonic.
            pts = prev
        self._last[kind] = pts
        return pts


def mpeg_crc32(data: bytes) -> int:
    crc = 0xffffffff
    for octet in data:
        crc ^= octet << 24
        for _ in range(8):
            crc = ((crc << 1) ^ (0x04c11db7 if crc & 0x80000000 else 0)) & 0xffffffff
    return crc


def _section(body: bytes) -> bytes:
    return body + mpeg_crc32(body).to_bytes(4, "big")


def _pat() -> bytes:
    return _section(bytes.fromhex("00b00d0001c100000001e100"))


def _pmt(audio: bool, video_codec: str = "hevc") -> bytes:
    stream_type = {"h264": 0x1b, "hevc": 0x24}[video_codec]
    es = bytes((stream_type,)) + bytes.fromhex("e101f000")
    if audio:
        es += bytes.fromhex("0fe102f000")
    length = 9 + len(es) + 4
    body = bytes((0x02, 0xB0 | ((length >> 8) & 0x0F), length & 0xff))
    body += bytes.fromhex("0001c10000e101f000") + es
    return _section(body)


def _pts_bytes(value: int) -> bytes:
    v = value & ((1 << 33) - 1)
    return bytes((0x21 | (((v >> 30) & 7) << 1), (v >> 22) & 255,
                  (((v >> 15) & 127) << 1) | 1, (v >> 7) & 255,
                  ((v & 127) << 1) | 1))


def _pcr_bytes(pts: int) -> bytes:
    base = pts & ((1 << 33) - 1)
    return ((base << 15) | (0x3f << 9)).to_bytes(6, "big")


def _pes(kind: str, data: bytes, pts: int) -> bytes:
    video = kind == "video"
    if len(data) > 2**22:
        raise ValueError("oversized_pes_payload")
    # Video can use a zero PES_packet_length; audio PES includes all body bytes.
    length = 0 if video else len(data) + 8
    if not video and length > 65535:
        raise ValueError("oversized_audio_pes")
    return (b"\x00\x00\x01" + (b"\xe0" if video else b"\xc0")
            + length.to_bytes(2, "big") + b"\x80\x80\x05" + _pts_bytes(pts) + data)


class SingleInputTsMux:
    """Emit 188-byte TS packets with a consistent video/audio program clock."""

    def __init__(self, *, audio: bool = True, video_codec: str = "hevc") -> None:
        if video_codec not in ("h264", "hevc"):
            raise ValueError("unsupported_mux_video_codec")
        self.video_codec = video_codec
        self.has_audio = audio
        self.clock = RtpClockMap()
        self.counter: dict[int, int] = {}
        self.video_pes_count = 0
        self.audio_pes_count = 0
        self.last_video_pts: int | None = None
        self.last_audio_pts: int | None = None
        self._since_tables = 0

    def _packets(self, pid: int, data: bytes, *, pcr: int | None = None, psi: bool = False) -> bytes:
        if psi:
            data = b"\x00" + data  # pointer_field=0
        out = bytearray()
        first = True
        while data:
            cc = self.counter.get(pid, 0)
            self.counter[pid] = (cc + 1) & 15
            want_pcr = first and pcr is not None
            reserve = 8 if want_pcr else 0  # length byte, flags byte, 6 PCR bytes
            count = min(len(data), TS_PACKET_SIZE - 4 - reserve)
            adapt = TS_PACKET_SIZE - 4 - count
            header = bytes((0x47, ((pid >> 8) & 0x1f) | (0x40 if first else 0), pid & 255,
                            (0x30 if adapt else 0x10) | cc))
            if adapt:
                # adaptation_field_length excludes its own length byte
                flags = (0x10 if want_pcr else 0)
                af_len = adapt - 1
                af = bytes((af_len,))
                if af_len:
                    af += bytes((flags,))
                    if want_pcr:
                        af += _pcr_bytes(pcr)
                    af += b"\xff" * (adapt - len(af))
                out += header + af
            else:
                out += header
            out += data[:count]
            data = data[count:]
            first = False
        return bytes(out)

    def rebase_source(self) -> None:
        """Preserve TS continuity counters; repeat PAT/PMT for the new RTP epoch."""
        self.clock.rebase()
        self._since_tables = 0

    def tables(self) -> bytes:
        return self._packets(0, _pat(), psi=True) + self._packets(PMT_PID, _pmt(self.has_audio, self.video_codec), psi=True)

    def feed(self, kind: str, payload: bytes, stamp: RtpTime) -> bytes:
        if not payload:
            return b""
        if kind not in ("video", "audio"):
            raise ValueError("unknown_media_kind")
        if kind == "audio" and not self.has_audio:
            return b""
        pts = self.clock.pts(kind, stamp)
        ret = bytearray()
        if self._since_tables == 0 or self._since_tables >= 40:
            ret += self.tables()
            self._since_tables = 0
        pid = VIDEO_PID if kind == "video" else AUDIO_PID
        ret += self._packets(pid, _pes(kind, payload, pts), pcr=pts if kind == "video" else None)
        self._since_tables += 1
        if kind == "video":
            self.video_pes_count += 1
            self.last_video_pts = pts
        else:
            self.audio_pes_count += 1
            self.last_audio_pts = pts
        return bytes(ret)
