"""MPEG-PS framing and video decryption, adapted from bvis/ezviz-cloud-hass (MIT).

The encrypted codec packets cannot be handed straight to FFmpeg. This module
retains the stream framing and key-frame handling of the proven implementation.
"""
from __future__ import annotations

_IMKH_HEADER = 40
_CODECS = {0x1B: "h264", 0x24: "hevc"}


def _psm_video_codec(psm: bytes) -> str | None:
    if len(psm) < 6:
        return None
    j = 4 + int.from_bytes(psm[2:4], "big")
    if j + 2 > len(psm):
        return None
    end = j + 2 + int.from_bytes(psm[j:j+2], "big")
    j += 2
    while j + 4 <= min(end, len(psm)):
        stream_type, stream_id = psm[j], psm[j + 1]
        if stream_id == 0xE0:
            return _CODECS.get(stream_type)
        j += 4 + int.from_bytes(psm[j+2:j+4], "big")
    return None


class PackSplitter:
    """Incremental frame-aligned MPEG-PS pack splitter."""
    MAX_BUFFER = 8 * 1024 * 1024

    def __init__(self, *, skip_first_group: bool):
        self._buf = bytearray()
        self._header = True
        self._groups = 0
        self._skip = skip_first_group
        self._keyframe = False
        self.codec = "hevc"

    def feed(self, data: bytes) -> list[tuple[bytes, bool]]:
        self._buf += data
        if len(self._buf) > self.MAX_BUFFER:
            raise ValueError("MPEG-PS buffer exceeded bounded limit")
        if self._header:
            if len(self._buf) < 4:
                return []
            if self._buf[:4] == b"IMKH":
                if len(self._buf) < _IMKH_HEADER:
                    return []
                del self._buf[:_IMKH_HEADER]
            self._header = False
        ps = self._buf
        done: list[tuple[bytes,bool]] = []
        i, start = 0, None
        while i + 6 <= len(ps):
            if ps[i:i+3] != b"\x00\x00\x01":
                i = ps.find(b"\x00\x00\x01\xba", i + 1)
                if i < 0:
                    i = max(len(ps) - 3, 0)
                    start = None
                    break
                start = None
                continue
            stream_id = ps[i + 3]
            if stream_id == 0xBA:
                if i + 14 > len(ps) or i + 14 + (ps[i+13] & 7) > len(ps):
                    break
                if start is not None:
                    self._complete(bytes(ps[start:i]), done)
                start, self._keyframe = i, False
                i += 14 + (ps[i+13] & 7)
                continue
            end = i + 6 + int.from_bytes(ps[i+4:i+6], "big")
            if end > len(ps):
                break
            if stream_id == 0xBC:
                self.codec = _psm_video_codec(bytes(ps[i+6:end])) or self.codec
                self._keyframe = True
            i = end
        del ps[: start if start is not None else i]
        return done

    def _complete(self, pack:bytes, done:list[tuple[bytes,bool]]):
        if self._keyframe:
            self._groups += 1
        if self._skip and self._groups < 2:
            return
        done.append((pack,self._keyframe))


def decrypt_packs(packs:list[bytes],code:str|None,codec:str)->list[bytes]:
    if not code:
        return packs
    from pyezvizapi import decrypt_hikvision_ps_video
    clear = decrypt_hikvision_ps_video(
        b"".join(packs), code, nalu_header_size=1 if codec == "h264" else 2
    )
    out = []
    pos = 0
    for pack in packs:
        out.append(clear[pos:pos+len(pack)])
        pos += len(pack)
    return out
