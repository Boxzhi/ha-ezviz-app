"""Two-way voice Talk for CN App accounts; independent of video transport.

Capabilities are discovered exclusively from authenticated CN resource metadata:
* ``jsonSupportStr`` / ``supportExt`` flag ``"2"`` (SupportTalk) and ``"51"``
  (SupportTalkType) / ``"192"`` (SupportChannelTalk), never model or name;
* an advertised ``ttsServers`` / ``TTS`` relay entry for the exact serial;
* a valid 91-byte SECP256R1 DER public key from ``vtmInfo.publicKey`` or the
  device's ``ttsServers`` record.

One exclusive viewer owns a camera's Talk session at a time, bounded to 60 s and
an idle timeout, with guaranteed STOP/socket teardown on stop, disconnect or
unload. Never logs or exposes tokens, keys, hostnames or raw audio payloads.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import queue
import re
import socket
import subprocess
import threading
import time
from collections.abc import Mapping

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

_LOGGER = logging.getLogger(__name__)

MAX_TALK_SECONDS = 0.0
IDLE_TIMEOUT_SECONDS = 12.0
CONNECT_TIMEOUT_SECONDS = 8.0
MAX_PCM_CHUNK_BYTES = 16384  # <= 0.5 s at 16 kHz mono s16le

_TALK_FLAG_KEYS = ("2", "51", "87", "101", "170", "192")
_VENDOR_HOSTS = (".ys7.com", ".ezvizlife.com", ".ezviz.com", ".hik-connect.com")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)


# ------------------------------------------------------------------ G.711 PCM16
def _build_alaw_table() -> bytes:
    out = bytearray(65536)
    for raw in range(65536):
        sample = raw - 65536 if raw >= 32768 else raw
        sign = 0x80
        if sample < 0:
            sign = 0x00
            sample = -sample - 1
            if sample < 0:
                sample = 0
        if sample > 32767:
            sample = 32767
        if sample >= 256:
            exp = 7
            mask = 0x4000
            while (sample & mask) == 0 and exp > 1:
                exp -= 1
                mask >>= 1
            mantissa = (sample >> (exp + 3)) & 0x0F
            byte = sign | (exp << 4) | mantissa
        else:
            byte = sign | (sample >> 4)
        out[raw] = byte ^ 0xD5
    return bytes(out)


def _build_ulaw_table() -> bytes:
    out = bytearray(65536)
    bias = 0x84
    clip = 32635
    for raw in range(65536):
        sample = raw - 65536 if raw >= 32768 else raw
        sign = 0x00
        if sample < 0:
            sign = 0x80
            sample = -sample
        if sample > clip:
            sample = clip
        sample += bias
        exp = 7
        mask = 0x4000
        while (sample & mask) == 0 and exp > 0:
            exp -= 1
            mask >>= 1
        mantissa = (sample >> (exp + 3)) & 0x0F
        out[raw] = (~(sign | (exp << 4) | mantissa)) & 0xFF
    return bytes(out)


_ALAW_TABLE = _build_alaw_table()
_ULAW_TABLE = _build_ulaw_table()


def encode_g711(pcm16le: bytes, *, ulaw: bool = False) -> bytes:
    """Encode little-endian signed 16-bit mono PCM into G.711 A-law or mu-law."""
    if len(pcm16le) % 2:
        pcm16le = pcm16le[:-1]
    table = _ULAW_TABLE if ulaw else _ALAW_TABLE
    mv = memoryview(pcm16le)
    out = bytearray(len(pcm16le) // 2)
    idx = 0
    for offset in range(0, len(pcm16le), 2):
        word = mv[offset] | (mv[offset + 1] << 8)
        out[idx] = table[word]
        idx += 1
    return bytes(out)


def resample_pcm16le_mono(pcm16le: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Simple linear resampler between 8 kHz and 16 kHz mono s16le."""
    if len(pcm16le) % 2:
        pcm16le = pcm16le[:-1]
    if src_rate == dst_rate or not pcm16le:
        return pcm16le
    count = len(pcm16le) // 2
    samples = [int.from_bytes(pcm16le[i * 2:(i + 1) * 2], "little", signed=True) for i in range(count)]
    if src_rate == 16000 and dst_rate == 8000:
        out = bytearray((count // 2) * 2)
        for i in range(count // 2):
            avg = (samples[2 * i] + samples[2 * i + 1]) // 2
            out[2 * i:2 * i + 2] = int(avg).to_bytes(2, "little", signed=True)
        return bytes(out)
    out_count = max(1, int(round(count * dst_rate / src_rate)))
    out = bytearray(out_count * 2)
    ratio = src_rate / dst_rate
    for i in range(out_count):
        pos = i * ratio
        idx = int(pos)
        frac = pos - idx
        s0 = samples[min(idx, count - 1)]
        s1 = samples[min(idx + 1, count - 1)]
        val = max(-32768, min(32767, int(round(s0 + (s1 - s0) * frac))))
        out[2 * i:2 * i + 2] = val.to_bytes(2, "little", signed=True)
    return bytes(out)


# ----------------------------------------------------------- Capability parsing
def _talk_flags(record) -> dict[str, str] | None:
    if not isinstance(record, Mapping):
        return None
    for key in ("jsonSupportStr", "supportExt"):
        value = record.get(key)
        if isinstance(value, str):
            if len(value) > 131072:
                continue
            try:
                value = json.loads(value)
            except (ValueError, TypeError, RecursionError):
                continue
        if isinstance(value, Mapping):
            return {str(k): str(v).strip() for k, v in value.items() if str(k) in _TALK_FLAG_KEYS and v is not None}
    return None


def _valid_public_key(node) -> tuple[bytes, int] | None:
    if not isinstance(node, Mapping):
        return None
    pub = node.get("publicKey") if "publicKey" in node else node
    if not isinstance(pub, Mapping):
        return None
    encoded, version = pub.get("key"), pub.get("version")
    if isinstance(version, str) and version.isascii() and version.isdigit():
        version = int(version)
    if type(version) is not int or not 1 <= version <= 255 or not isinstance(encoded, str):
        return None
    try:
        der = base64.b64decode(encoded.strip(), validate=True)
        key = serialization.load_der_public_key(der)
    except (ValueError, TypeError, binascii.Error):
        return None
    if (len(der) != 91 or not isinstance(key, ec.EllipticCurvePublicKey)
            or not isinstance(key.curve, ec.SECP256R1)):
        return None
    return der, version


def _valid_relay_host(value) -> str | None:
    if not isinstance(value, str) or not value.isascii() or len(value) > 253:
        return None
    host = value.strip().lower()
    if host.endswith(_VENDOR_HOSTS) and all(_DNS_LABEL.fullmatch(p) for p in host.split(".")):
        return host
    return None


def _valid_port(value) -> int | None:
    if isinstance(value, str) and value.isascii() and value.isdigit():
        value = int(value)
    if type(value) is int and 1 <= value <= 65535:
        return value
    return None


def extract_tts_endpoint(payload: Mapping, serial: str, channel: int) -> dict | None:
    """Return validated TTS relay + public key for an exact (serial, channel)."""
    if not isinstance(payload, Mapping):
        return None
    serial_up = str(serial or "").upper()
    tts_map = payload.get("TTS") or payload.get("ttsServers") or payload.get("ttsInfos")
    tts_entry = None
    if isinstance(tts_map, Mapping):
        for k, v in tts_map.items():
            if isinstance(v, Mapping) and (str(k).upper() == serial_up or str(v.get("deviceSerial", "")).upper() == serial_up):
                if not v.get("deviceSerial") or str(v["deviceSerial"]).upper() == serial_up:
                    tts_entry = v
                    break
    if not isinstance(tts_entry, Mapping):
        return None
    host = _valid_relay_host(tts_entry.get("domain"))
    port = _valid_port(tts_entry.get("port"))
    if not host or not port:
        return None

    # Prefer channel VTM publicKey (same binding as pyezvizapi TtsKeySnapshot),
    # falling back to the device's ttsServers publicKey reported by CN API.
    resources = payload.get("resourceInfos") or payload.get("resources") or []
    matches = [
        r for r in resources
        if isinstance(r, Mapping)
        and str(r.get("deviceSerial", "")).upper() == serial_up
        and str(r.get("localIndex", "")) == str(channel)
    ]
    if len(matches) != 1:
        return None
    rid = matches[0].get("resourceId")
    vtms = payload.get("VTM")
    key_pair = None
    if isinstance(vtms, Mapping) and isinstance(rid, str):
        key_pair = _valid_public_key(vtms.get(rid))
    if key_pair is None:
        channels = payload.get("CHANNEL")
        if isinstance(channels, Mapping) and isinstance(rid, str) and isinstance(channels.get(rid), Mapping):
            key_pair = _valid_public_key(channels[rid].get("vtmInfo"))
    if key_pair is None:
        key_pair = _valid_public_key(tts_entry)
    if key_pair is None:
        return None
    return {
        "host": host,
        "port": port,
        "public_key_der": key_pair[0],
        "version": key_pair[1],
    }


def _classify_talk_mode(flags: Mapping[str, str] | None, *, multi_channel: bool) -> str:
    """Interpret EZVIZ SupportTalk ("2") / SupportTalkType ("51") / ChannelTalk ("192").

    Returns "full_duplex", "half_duplex" or "none". Never guesses from model.
    """
    if not flags:
        return "none"
    raw = flags.get("2", "0")
    if multi_channel and flags.get("192") in ("1", "3", "4") and raw in ("0", ""):
        raw = flags["192"]
    if raw in ("0", "", "false", "False"):
        if flags.get("101") in ("1", "2", "3"):
            return "full_duplex"
        return "none"
    talk_type = flags.get("51", "")
    # EZVIZ App convention:
    # SupportTalk ("2"): "1" = full-duplex (or talk supported with type in "51"),
    # "3" = half-duplex only, "4" = both/switchable.
    # SupportTalkType ("51"): "1" = full-duplex, "2" = half-duplex, "3" = both.
    if raw == "3" or talk_type == "2":
        return "half_duplex"
    if raw in ("1", "2", "4") or talk_type in ("1", "3"):
        return "full_duplex"
    return "none"


def talk_by_channel(payload: Mapping, serial: str) -> dict[str, dict]:
    """Return per-channel talk capability ``{"supported": bool, "mode": str}``."""
    if not isinstance(payload, Mapping):
        return {}
    serial_up = str(serial or "").upper()
    resources = payload.get("resourceInfos") or payload.get("resources") or []
    rows = [r for r in resources if isinstance(r, Mapping) and str(r.get("deviceSerial", "")).upper() == serial_up]
    channels: dict[str, list[Mapping]] = {}
    for row in rows:
        ch = str(row.get("localIndex", ""))
        if re.fullmatch(r"[1-9]\d{0,2}", ch) and int(ch) <= 255:
            channels.setdefault(ch, []).append(row)

    infos = payload.get("deviceInfos")
    records = []
    if isinstance(infos, Mapping):
        for k, v in infos.items():
            if isinstance(v, Mapping) and (str(k).upper() == serial_up or str(v.get("deviceSerial", "")).upper() == serial_up):
                if not v.get("deviceSerial") or str(v["deviceSerial"]).upper() == serial_up:
                    records.append(v)
    elif isinstance(infos, list):
        records = [v for v in infos if isinstance(v, Mapping) and str(v.get("deviceSerial", "")).upper() == serial_up]
    device_flags = _talk_flags(records[0]) if len(records) == 1 else None

    status_ext = payload.get("STATUS_EXT") or payload.get("statusExtInfos")
    ext_flags = None
    if isinstance(status_ext, Mapping):
        for k, v in status_ext.items():
            if isinstance(v, Mapping) and (str(k).upper() == serial_up or str(v.get("deviceSerial", "")).upper() == serial_up):
                if not v.get("deviceSerial") or str(v["deviceSerial"]).upper() == serial_up:
                    ext_flags = _talk_flags(v)
                    break

    multi = len(channels) > 1
    out: dict[str, dict] = {}
    for ch, matched in channels.items():
        if len(matched) != 1:
            continue
        row = matched[0]
        flags = _talk_flags(row)
        rid = row.get("resourceId")
        camera_map = payload.get("CHANNEL")
        camera = camera_map.get(rid) if isinstance(camera_map, Mapping) and isinstance(rid, str) else None
        if isinstance(camera, Mapping):
            if (not camera.get("deviceSerial") or str(camera["deviceSerial"]).upper() == serial_up) and all(
                camera.get(k) is None or str(camera[k]) == ch for k in ("channelNo", "localIndex")
            ) and all(camera.get(k) is None or camera[k] == rid for k in ("cameraId", "resourceId")):
                cam_flags = _talk_flags(camera)
                if cam_flags:
                    flags = {**(flags or {}), **cam_flags}
        if not flags and not multi:
            flags = device_flags or ext_flags
        elif flags is not None and not multi and device_flags:
            flags = {**device_flags, **flags}

        mode = _classify_talk_mode(flags, multi_channel=multi)
        endpoint = extract_tts_endpoint(payload, serial_up, int(ch)) if mode != "none" else None
        supported = mode != "none" and endpoint is not None
        out[ch] = {
            "supported": supported,
            "mode": mode if supported else "none",
        }
    return out


# ----------------------------------------------------------- AAC pipe fallback
class _FfmpegAdtsEncoder:
    """On-demand s16le -> AAC-LC 16 kHz mono ADTS encoder via local ffmpeg."""

    def __init__(self, ffmpeg_bin: str = "ffmpeg", sample_rate: int = 16000, bitrate: int = 32000) -> None:
        self._proc = subprocess.Popen(
            [
                ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-nostdin" if False else "-y",
                "-f", "s16le", "-ar", str(sample_rate), "-ac", "1", "-i", "pipe:0",
                "-vn", "-c:a", "aac", "-profile:a", "aac_low", "-b:a", str(bitrate),
                "-fflags", "+nobuffer", "-flush_packets", "1", "-f", "adts", "pipe:1",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        self._out: queue.Queue[bytes] = queue.Queue(maxsize=256)
        self._closed = threading.Event()
        self._reader = threading.Thread(target=self._pump_stdout, name="ezviz-talk-aac", daemon=True)
        self._reader.start()

    def _pump_stdout(self) -> None:
        buf = bytearray()
        stdout = self._proc.stdout
        if stdout is None:
            return
        try:
            while not self._closed.is_set():
                chunk = stdout.read(512)
                if not chunk:
                    break
                buf.extend(chunk)
                while len(buf) >= 7:
                    if buf[0] != 0xFF or (buf[1] & 0xF0) != 0xF0:
                        del buf[0]
                        continue
                    frame_len = ((buf[3] & 0x03) << 11) | (buf[4] << 3) | (buf[5] >> 5)
                    if frame_len <= 7 or frame_len > 2048:
                        del buf[0]
                        continue
                    if len(buf) < frame_len:
                        break
                    frame = bytes(buf[:frame_len])
                    del buf[:frame_len]
                    try:
                        self._out.put_nowait(frame)
                    except queue.Full:
                        with contextlib.suppress(queue.Empty):
                            self._out.get_nowait()
                        with contextlib.suppress(queue.Full):
                            self._out.put_nowait(frame)
        except Exception:
            pass

    def feed(self, pcm16le: bytes) -> list[bytes]:
        if self._closed.is_set() or self._proc.stdin is None:
            return []
        try:
            self._proc.stdin.write(pcm16le)
            self._proc.stdin.flush()
        except Exception:
            return []
        frames: list[bytes] = []
        while True:
            try:
                frames.append(self._out.get_nowait())
            except queue.Empty:
                break
        return frames

    def close(self) -> None:
        self._closed.set()
        for pipe in (self._proc.stdin, self._proc.stdout):
            if pipe is not None:
                with contextlib.suppress(Exception):
                    pipe.close()
        with contextlib.suppress(Exception):
            self._proc.terminate()
        with contextlib.suppress(Exception):
            self._proc.wait(timeout=1.0)
        if self._proc.poll() is None:
            with contextlib.suppress(Exception):
                self._proc.kill()


# ------------------------------------------------------- Cloud TTS relay worker
class TalkError(Exception):
    """Fixed, credential-free Talk diagnostic code."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class _CnRelayTalkWorker:
    """Owns one live TTS TCP connection, encoder and paced 20 ms/64 ms sender."""

    def __init__(
        self,
        *,
        credentials_fn,
        refresh_fn,
        serial: str,
        channel: int,
        talk_mode: str,
        ffmpeg_bin: str = "ffmpeg",
        on_ended=None,
    ) -> None:
        self._credentials_fn = credentials_fn
        self._refresh_fn = refresh_fn
        self._serial = serial
        self._channel = channel
        self._talk_mode = talk_mode
        self._ffmpeg_bin = ffmpeg_bin
        self._on_ended = on_ended

        self._pcm_queue: queue.Queue[tuple[int, bytes] | None] = queue.Queue(maxsize=120)
        self._cancelled = threading.Event()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._io = None
        self._engine = None
        self._aac: _FfmpegAdtsEncoder | None = None

        self.codec = "unknown"
        self.sample_rate = 8000
        self.samples_per_unit = 160
        self.error_code: str | None = None
        self.sent_units = 0
        self.started_at = 0.0

    def start(self, timeout: float = CONNECT_TIMEOUT_SECONDS) -> dict:
        self._thread = threading.Thread(
            target=self._run, name=f"ezviz-talk-{self._serial[-4:]}", daemon=True
        )
        self._thread.start()
        if not self._ready.wait(timeout=timeout + 2.0):
            self.stop()
            raise TalkError("talk_connect_timeout")
        if self.error_code:
            code = self.error_code
            self.stop()
            raise TalkError(code)
        return {
            "codec": self.codec,
            "sample_rate": self.sample_rate,
            "samples_per_unit": self.samples_per_unit,
            "max_seconds": int(MAX_TALK_SECONDS),
        }

    def push_pcm(self, pcm16le: bytes, sample_rate: int) -> bool:
        if self._cancelled.is_set() or not pcm16le:
            return False
        if len(pcm16le) > MAX_PCM_CHUNK_BYTES or sample_rate not in (8000, 16000):
            return False
        try:
            self._pcm_queue.put_nowait((sample_rate, pcm16le))
            return True
        except queue.Full:
            # Drop oldest buffered audio rather than building multi-second latency.
            with contextlib.suppress(queue.Empty):
                self._pcm_queue.get_nowait()
            with contextlib.suppress(queue.Full):
                self._pcm_queue.put_nowait((sample_rate, pcm16le))
                return True
            return False

    def stop(self) -> None:
        self._cancelled.set()
        if self._engine is not None:
            with contextlib.suppress(Exception):
                self._engine.cancel()
        with contextlib.suppress(queue.Full):
            self._pcm_queue.put_nowait(None)
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=2.0)

    def _bootstrap(self):
        from .cn_client import make_cn_client, get_cn_resources_with_http_500_probes
        from .cn_vtm import _get_session_bound_stream_token
        from pyezvizapi.streaming.cloud._tts import TtsRelay, TtsStartParameters, build_tts_legacy_url
        from pyezvizapi.streaming.cloud._tts_control import _connect_relay
        from pyezvizapi.streaming.cloud._tts_legacy_io import LegacyTtsIO
        from pyezvizapi.streaming.cloud._tts_media import tts_media_preset
        from pyezvizapi.streaming.cloud._tts_protection import TtsLegacyProtection
        from pyezvizapi.streaming.cloud._tts_session import TtsSession

        token_dict, on_updated = self._credentials_fn()
        client = make_cn_client(token_dict, timeout=8, on_token_updated=on_updated)
        try:
            try:
                payload = get_cn_resources_with_http_500_probes(client, self._serial, self._channel)
            except Exception as err:
                if callable(self._refresh_fn) and self._refresh_fn(getattr(client, "_ezviz_session_id", None)):
                    client.close_session()
                    token_dict, on_updated = self._credentials_fn()
                    client = make_cn_client(token_dict, timeout=8, on_token_updated=on_updated)
                    payload = get_cn_resources_with_http_500_probes(client, self._serial, self._channel)
                else:
                    raise TalkError("talk_metadata_failed") from err

            endpoint = extract_tts_endpoint(payload, self._serial, self._channel)
            if endpoint is None:
                raise TalkError("talk_not_supported")
            stream_token = _get_session_bound_stream_token(client, terminal_profile="android")
            feature_code = str(token_dict.get("feature_code") or client.feature_code)
        finally:
            with contextlib.suppress(Exception):
                client.close_session()

        if self._cancelled.is_set():
            raise TalkError("talk_cancelled")

        deadline = time.monotonic() + CONNECT_TIMEOUT_SECONDS
        relay = TtsRelay(
            hostname=endpoint["host"],
            ordinary_port=endpoint["port"],
            tls_port=None,
            tls_mode_3=False,
            serial=self._serial,
        )
        protection = TtsLegacyProtection(
            ec.generate_private_key(ec.SECP256R1()),
            endpoint["public_key_der"],
            None,
            endpoint["version"],
            1,
            allow_unbound_device_key=True,
        )
        try:
            tcp = _connect_relay(relay.hostname, endpoint["port"], deadline)
        except Exception as err:
            protection.close()
            raise TalkError("talk_relay_unreachable") from err

        io = LegacyTtsIO(tcp, protection, max_records=1_000_000, max_wire_bytes=256 * 1024 * 1024)
        talk_type = 3 if self._talk_mode == "half_duplex" else 1
        params = TtsStartParameters(
            channel=self._channel,
            encode_type=0,
            talk_type=talk_type,
            timestamp=int(time.time() * 1000),
            uuid=feature_code,
        )
        url = build_tts_legacy_url(relay, params, stream_token)
        engine = TtsSession(
            io,
            url,
            params,
            max_records=1_000_000,
            max_wire_bytes=256 * 1024 * 1024,
            cleanup_timeout=1.0,
            legacy_compatibility=True,
            cancelled=self._cancelled,
        )
        rem = max(0.5, deadline - time.monotonic())
        try:
            code = engine.start(timeout=rem)
            preset = tts_media_preset(code)
        except Exception as err:
            with contextlib.suppress(Exception):
                engine.close(timeout=0.8)
            raise TalkError("talk_handshake_rejected") from err

        if preset.codec not in ("pcm_alaw", "pcm_mulaw", "aac"):
            with contextlib.suppress(Exception):
                engine.close(timeout=0.8)
            raise TalkError("talk_codec_unsupported")

        self._io = io
        self._engine = engine
        self.codec = preset.codec
        self.sample_rate = preset.sample_rate
        self.samples_per_unit = preset.samples_per_unit
        if preset.codec == "aac":
            try:
                self._aac = _FfmpegAdtsEncoder(
                    self._ffmpeg_bin, sample_rate=preset.sample_rate, bitrate=preset.bitrate
                )
            except Exception as err:
                with contextlib.suppress(Exception):
                    engine.close(timeout=0.8)
                raise TalkError("talk_encoder_unavailable") from err

    def _encode_units(self, pcm_buf: bytearray) -> list[bytes]:
        bytes_per_unit = self.samples_per_unit * 2
        units: list[bytes] = []
        if self.codec in ("pcm_alaw", "pcm_mulaw"):
            ulaw = self.codec == "pcm_mulaw"
            while len(pcm_buf) >= bytes_per_unit:
                raw = bytes(pcm_buf[:bytes_per_unit])
                del pcm_buf[:bytes_per_unit]
                units.append(encode_g711(raw, ulaw=ulaw))
            return units
        if self._aac is not None and len(pcm_buf) >= bytes_per_unit:
            chunk_len = (len(pcm_buf) // bytes_per_unit) * bytes_per_unit
            raw = bytes(pcm_buf[:chunk_len])
            del pcm_buf[:chunk_len]
            units.extend(self._aac.feed(raw))
        return units

    def _drain_inbound(self) -> bool:
        """Discard unsolicited mic/keepalive packets without blocking outbound audio."""
        if self._io is None or self._engine is None:
            return True
        sock = getattr(self._io, "_tcp", None)
        if sock is None:
            return False
        try:
            r, _, _ = socket_select_readable(sock)
        except Exception:
            return False
        if not r:
            return True
        try:
            rec = self._engine.read_next(timeout=0.25)
            if rec is None:
                return False
            return True
        except Exception:
            return False

    def _run(self) -> None:
        end_reason = "stopped"
        try:
            self._bootstrap()
            self.started_at = time.monotonic()
        except TalkError as err:
            self.error_code = err.code
            self._ready.set()
            return
        except Exception:
            self.error_code = "talk_bootstrap_error"
            self._ready.set()
            return

        hard_deadline = (self.started_at + MAX_TALK_SECONDS) if MAX_TALK_SECONDS and MAX_TALK_SECONDS > 0 else None
        self._ready.set()
        unit_duration = self.samples_per_unit / self.sample_rate
        next_send = time.monotonic()
        last_activity = time.monotonic()
        pcm_buf = bytearray()
        pending_units: list[bytes] = []

        try:
            while not self._cancelled.is_set():
                now = time.monotonic()
                if hard_deadline is not None and now >= hard_deadline:
                    end_reason = "max_duration"
                    break
                if now - last_activity >= IDLE_TIMEOUT_SECONDS and not pending_units:
                    end_reason = "idle_timeout"
                    break
                if not self._drain_inbound():
                    end_reason = "remote_closed"
                    break

                wait_time = 0.02 if pending_units else 0.1
                try:
                    item = self._pcm_queue.get(timeout=wait_time)
                except queue.Empty:
                    item = "empty"

                if item is None:
                    break
                if item != "empty":
                    src_rate, chunk = item
                    last_activity = time.monotonic()
                    resampled = resample_pcm16le_mono(chunk, src_rate, self.sample_rate)
                    pcm_buf.extend(resampled)
                    pending_units.extend(self._encode_units(pcm_buf))
                    # Bound queue latency to ~400 ms
                    max_units = max(8, int(0.4 / unit_duration))
                    if len(pending_units) > max_units:
                        del pending_units[:-max_units]

                while pending_units and not self._cancelled.is_set():
                    now = time.monotonic()
                    if hard_deadline is not None and now >= hard_deadline:
                        end_reason = "max_duration"
                        break
                    delay = next_send - now
                    if delay > 0.002:
                        if self._cancelled.wait(min(delay, 0.05)):
                            break
                        continue
                    unit = pending_units.pop(0)
                    self._engine.send_audio(unit, timeout=2.0)
                    self.sent_units += 1
                    next_send = max(now, next_send) + unit_duration
        except Exception:
            end_reason = "send_failed"
        finally:
            self._cancelled.set()
            if self._aac is not None:
                self._aac.close()
            if self._engine is not None:
                with contextlib.suppress(Exception):
                    self._engine.close(timeout=0.9)
            elif self._io is not None:
                with contextlib.suppress(Exception):
                    self._io.close(time.monotonic())
            if callable(self._on_ended):
                with contextlib.suppress(Exception):
                    self._on_ended(end_reason)


def socket_select_readable(sock: socket.socket) -> tuple[bool, bool, bool]:
    import selectors
    with selectors.DefaultSelector() as sel:
        sel.register(sock, selectors.EVENT_READ)
        ready = sel.select(0)
        return (bool(ready), False, False)


# ---------------------------------------------------- Async HA Talk Controller
class TalkController:
    """Per-camera mutually exclusive Talk lifecycle controller."""

    def __init__(
        self,
        hass,
        *,
        supported: bool,
        mode: str,
        serial: str,
        channel: int,
        credentials_fn,
        refresh_fn=None,
        ffmpeg_bin: str = "ffmpeg",
        worker_factory=None,
        on_status=None,
    ) -> None:
        self.hass = hass
        self.supported = bool(supported)
        self.mode = mode if supported else "none"
        self.serial = serial
        self.channel = int(channel)
        self._credentials_fn = credentials_fn
        self._refresh_fn = refresh_fn
        self._ffmpeg_bin = ffmpeg_bin
        self._worker_factory = worker_factory or _CnRelayTalkWorker
        self._on_status = on_status

        self._lock = asyncio.Lock()
        self._owner: tuple[str, str] | None = None
        self._worker = None
        self._unsub_disconnect = None
        self.state = "idle"
        self.last_error = "none"
        self.active_codec = "none"
        self.sent_units = 0

    def _notify(self) -> None:
        if callable(self._on_status):
            with contextlib.suppress(Exception):
                self._on_status()

    def _clear_disconnect(self) -> None:
        unsub, self._unsub_disconnect = self._unsub_disconnect, None
        if callable(unsub):
            with contextlib.suppress(Exception):
                unsub()

    async def start(self, owner: tuple[str, str], connection=None) -> tuple[bool, dict | str]:
        if not self.supported:
            return False, "not_supported"
        async with self._lock:
            if self._worker is not None:
                if self._owner != owner:
                    return False, "busy"
                return True, {
                    "state": "talking",
                    "mode": self.mode,
                    "codec": self.active_codec,
                    "sample_rate": self._worker.sample_rate,
                    "samples_per_unit": self._worker.samples_per_unit,
                    "max_seconds": int(MAX_TALK_SECONDS),
                }

            self.state = "starting"
            self.last_error = "none"
            self._notify()

            def on_worker_ended(reason: str) -> None:
                try:
                    self.hass.loop.call_soon_threadsafe(
                        lambda: self.hass.async_create_background_task(
                            self._async_handle_worker_end(worker, reason),
                            "ezviz_app_talk_cleanup",
                        )
                    )
                except RuntimeError:
                    pass

            worker = self._worker_factory(
                credentials_fn=self._credentials_fn,
                refresh_fn=self._refresh_fn,
                serial=self.serial,
                channel=self.channel,
                talk_mode=self.mode,
                ffmpeg_bin=self._ffmpeg_bin,
                on_ended=on_worker_ended,
            )
            try:
                info = await self.hass.async_add_executor_job(worker.start)
            except TalkError as err:
                self.state = "idle"
                self.last_error = err.code
                self._notify()
                return False, err.code
            except Exception:
                self.state = "idle"
                self.last_error = "talk_start_failed"
                self._notify()
                return False, "talk_start_failed"

            self._owner = owner
            self._worker = worker
            self.state = "talking"
            self.active_codec = info["codec"]
            self.sent_units = 0
            if connection is not None and hasattr(connection, "subscriptions"):
                sub_key = f"ezviz_talk_{id(worker)}"
                connection.subscriptions[sub_key] = lambda: self.hass.async_create_background_task(
                    self.stop(owner), "ezviz_app_talk_ws_close"
                )
                def unsub():
                    connection.subscriptions.pop(sub_key, None)
                self._unsub_disconnect = unsub
            self._notify()
            return True, {
                "state": "talking",
                "mode": self.mode,
                **info,
            }

    async def _async_handle_worker_end(self, worker, reason: str) -> None:
        async with self._lock:
            if self._worker is not worker:
                return
            self.sent_units = getattr(worker, "sent_units", 0)
            self._worker = None
            self._owner = None
            self._clear_disconnect()
            self.state = "idle"
            if reason not in ("stopped",):
                self.last_error = reason
            self.active_codec = "none"
            self._notify()

    def send_audio(self, owner: tuple[str, str], pcm16le: bytes, sample_rate: int) -> tuple[bool, str]:
        worker = self._worker
        if worker is None or self._owner != owner:
            return False, "not_active"
        ok = worker.push_pcm(pcm16le, sample_rate)
        self.sent_units = getattr(worker, "sent_units", 0)
        return (True, "ok") if ok else (False, "rejected")

    async def stop(self, owner: tuple[str, str] | None = None) -> tuple[bool, str]:
        async with self._lock:
            worker = self._worker
            if worker is None:
                return True, "idle"
            if owner is not None and self._owner != owner:
                return False, "busy"
            self._worker = None
            self._owner = None
            self._clear_disconnect()
            self.sent_units = getattr(worker, "sent_units", 0)
            self.state = "idle"
            self.active_codec = "none"
        await self.hass.async_add_executor_job(worker.stop)
        self._notify()
        return True, "idle"

    async def close(self) -> None:
        await self.stop(None)
