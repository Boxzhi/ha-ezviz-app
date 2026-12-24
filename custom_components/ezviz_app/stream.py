"""On-demand EZVIZ app-account cloud stream, no Open Platform calls.

Inspired by bvis/ezviz-cloud-hass v0.13.0 (MIT). Independent from the
Home Assistant EZVIZ integration.
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import time
import socket
import os
import inspect
from importlib.metadata import version as dist_version, PackageNotFoundError
import secrets
import threading
from collections.abc import AsyncGenerator
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone

from aiohttp import web
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.components.http import HomeAssistantView
from homeassistant.helpers.http import KEY_HASS
from .const import (
    DOMAIN, CONF_SERIAL, CONF_CHANNEL, CONF_VERIFY_CODE,
    STREAM_LINGER_SECONDS, STREAM_COOLDOWN_SECONDS, STREAM_WAKE_TIMEOUT,
    STREAM_IDLE_TIMEOUT,
)
from .protocol import decrypt_packs
from .cn_media import MediaRouter, MediaFormatError
from .cn_av_mux import SingleInputTsMux, RtpTime
from .cn_video_profiles import get_video_profile
from .cn_source_video import TsOutputDimensions
from .cn_audio import reframe_adts_sample, reframe_one_adts
from .cn_vtm import CNVTMProfile, CNVTMProfileError, open_cn_vtm_stream, start_cn_vtm_stream
from .cn_ecdh import CNVtmCryptoError, read_public_key_from_resources, install_optional_ecdh
from .cn_app_transport import CNAppTransportError
from .cn_client import safe_cloud_http_status, safe_cloud_http_error_kind

LOGGER = logging.getLogger(__name__)


def _safe_http_client_family(user_agent: str) -> str:
    """Bounded allowlist classification; never persist raw request headers."""
    value = user_agent.lower()[:256]
    if not value:
        return "missing"
    if "lavf/" in value or "libavformat" in value:
        return "libavformat"
    if "ffmpeg" in value:
        return "ffmpeg"
    if "python-urllib" in value or "pythonrequests" in value or "python-requests" in value:
        return "python_http"
    if "aiohttp" in value:
        return "aiohttp"
    if "gstreamer" in value:
        return "gstreamer"
    if "go2rtc" in value:
        return "go2rtc"
    if "homeassistant" in value or "home assistant" in value:
        return "home_assistant"
    if any(item in value for item in ("mozilla/", "chrome/", "safari/", "firefox/")):
        return "browser"
    return "other"

_RAW_QUEUE_LIMIT = 12
_VIEWER_QUEUE_LIMIT = 128
_MAX_INPUT_CHUNK = 2 * 1024 * 1024
# Local HA relay requests should never block indefinitely after a consumer stops.
_HTTP_WRITE_TIMEOUT = 8.0
_FFMPEG_OUTPUT_STALL_TIMEOUT = 14.0
_FFMPEG_IDLE_INPUT_TIMEOUT = 45.0
# A bounded, same-response reopen for a confirmed cut of an established RTP AV source.
# fMP4 must never receive TS null packets or arbitrary bytes.
_SOURCE_REOPEN_TIMEOUT = 28.0
_SOURCE_REOPEN_DELAY = 1.0
_SOURCE_REOPEN_WINDOW = 600.0
_SOURCE_REOPEN_LIMIT = 3
# Allow the 24-AU encrypted AAC decoder probe to finish before choosing a
# container. The deadline is relative to the first video keyframe, not the
# full cloud handshake; never block cameras that truly have no audio forever.
_AUTO_AUDIO_READY_TIMEOUT = 5.5
# Only extend for an already-running verified-codec probe, never for silence.
_AUTO_AUDIO_PROBE_GRACE = 9.0
_AUTO_AUDIO_PREFIX_LIMIT = 512
_AUTO_AUDIO_PREFIX_BYTES = 16 * 1024 * 1024
# Bound the entire candidate series, including time waiting for the shared gate.
_AAC_CANDIDATE_TIMEOUT = 3.0
_AAC_HINT_TIMEOUT = 4.0
_AAC_PROBE_BUDGET = 12.0
_AAC_RETRY_LIMIT = 1
_AAC_PROBE_MIN_UNITS = 16
_AAC_PROBE_GATE = None
_AAC_PROBE_LOOP = None


def _aac_probe_gate() -> asyncio.Semaphore:
    """One decoder subprocess across all cameras on HA's event loop.

    Create lazily, so separate test loops/restarts never reuse a bound lock.
    The gate covers only subprocess work, not sample collection or streaming.
    """
    global _AAC_PROBE_GATE, _AAC_PROBE_LOOP
    loop = asyncio.get_running_loop()
    if _AAC_PROBE_LOOP is not loop:
        _AAC_PROBE_LOOP = loop
        _AAC_PROBE_GATE = asyncio.Semaphore(1)
    return _AAC_PROBE_GATE



def _ordered_aac_candidates(verify_code: str | None, hint: tuple[str, int] | None) -> list[tuple[str, int]]:
    """An earlier success or sample hint changes order; no unverified AAC."""
    choices = ([('encrypted', 1), ('encrypted', 2)] if verify_code else []) + [('clear', 1), ('clear', 2)]
    if hint in choices:
        choices.remove(hint)
        choices.insert(0, hint)
    return choices


def _aac_sample_layout_hint(data: bytes, verify_code: str | None) -> tuple[str, int] | None:
    """Vote on decrypted AAC raw element IDs; *never* substitute for PCM probe.

    AAC raw_data_block's first element is SCE=0 or CPE=1 for the usual
    camera AAC-LC. Some initial AUs contain FIL=6, so require a strong
    multi-AU majority instead of trusting the first frame or ADTS header.
    False/random ciphertext votes must not be allowed to select a codec.
    """
    for mode in ('encrypted', 'clear') if verify_code else ('clear',):
        try:
            frames = reframe_adts_sample(data, 1,
                decrypt_key=verify_code if mode == 'encrypted' else None)
        except ValueError:
            continue
        votes = {1: 0, 2: 0}
        total = 0
        off = 0
        while off + 8 <= len(frames):
            size = ((frames[off+3] & 3) << 11) | (frames[off+4] << 3) | (frames[off+5] >> 5)
            if size < 8 or off + size > len(frames):
                return None
            eid = frames[off+7] >> 5
            if eid in (0, 1):
                votes[eid+1] += 1
            total += 1
            off += size
        best = max(votes, key=votes.get)
        # Multiple independent AUs agreeing matters more than a single AAC
        # header. Keep this strictly a ranking/consistency signal.
        if total >= 12 and votes[best] >= max(8, int(total * .75)):
            return (mode, best)
    return None


class _TrackedSocket:
    """Count transport bytes, never retain response bodies, tickets or credentials."""

    def __init__(self, inner, session, loop):
        self._inner = inner
        self._session = session
        self._loop = loop

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def sendall(self, data, *args, **kwargs):
        result = self._inner.sendall(data, *args, **kwargs)
        self._session.vtm_request_bytes_sent += len(data)
        return result

    def recv(self, size, *args, **kwargs):
        data = self._inner.recv(size, *args, **kwargs)
        if data:
            self._session.vtm_response_bytes_received += len(data)
            if not self._session.vtm_any_response_bytes:
                self._session.vtm_any_response_bytes = True
                self._loop.call_soon_threadsafe(self._session._set_status, "vtm_response_bytes_seen")
        return data


class LiveError(Exception):
    """Sanitized live-view error; cloud credentials are never logged."""


def classify_live_feed_error(err: Exception) -> str:
    """Bounded, credential-free reason categories; never expose exception text."""
    if isinstance(err, LiveError):
        detail = str(err)
        if detail.startswith("vtm_streaminfo_rejected_"):
            return "vtm_streaminfo_rejected"
        known = {
            "Camera cooldown after failed stream": "source_cooldown",
            "Slow client exceeded video buffer": "client_video_queue_overflow",
            "Cloud stream stopped before playable video": "cloud_stream_stopped_early",
            "Cloud stream idle timeout": "cloud_stream_idle_timeout",
            "Cloud stream overwhelmed bounded queue": "source_queue_overflow",
            "Unable to decode or receive camera video": "source_media_error",
            "No keyframe received": "source_no_keyframe",
        }
        return known.get(detail, "live_error_unspecified")
    if isinstance(err, (BrokenPipeError, ConnectionError)):
        return "connection_closed"
    if isinstance(err, OSError):
        return "os_error"
    if isinstance(err, ValueError):
        return "media_value_error"
    return "unknown"


class _AudioMuxStartupTimeout(Exception):
    """No bytes from experimental AV mux: retry as the proven video-only pipeline."""


@dataclass(slots=True)
class HttpViewTrace:
    """One authenticated local HTTP request; no paths, secrets or stream bytes."""

    serial: int
    started_at: float
    phase: str = "waiting_keyframe"
    attempt: int = 0
    audio_enabled: bool = False
    ffmpeg_running: bool = False
    frames: int = 0
    speed: float | None = None
    ffmpeg_fps: float | None = None
    queue_highwater: int = 0
    output_bytes: int = 0
    first_output_ms: int | None = None
    output_probe: TsOutputDimensions | None = None
    ffmpeg_return_code: int | None = None
    ffmpeg_stop_method: str = "not_started"
    close_reason: str = "none"
    ffmpeg_error_category: str = "none"
    last_output_at: float | None = None
    ffmpeg_start_at: float | None = None
    fallback_count: int = 0
    client_route: str = "unknown"
    client_family: str = "unknown"
    http_range_requested: bool = False
    http_accept_media: bool = False
    source_calls_seen: int = 0
    source_last_age_s: float | None = None
    overlap_on_start: int = 0
    request_gap_s: float | None = None
    last_input_at: float | None = None
    last_stdin_at: float | None = None
    last_ffmpeg_output_at: float | None = None
    last_progress_at: float | None = None
    ffmpeg_output_bytes: int = 0
    queue_depth: int = 0
    output_write_pending: bool = False
    stall_reason: str = "none"
    frame_samples: deque[tuple[float, int]] = field(default_factory=lambda: deque(maxlen=24))
    # Startup milestones measured on the same monotonic event loop clock.
    attempt_offset_ms: int = 0
    prior_startup_attempts: list[dict] = field(default_factory=list)
    keyframe_ms: int | None = None
    audio_probe_ms: int | None = None
    audio_wait_ms: int | None = None
    audio_decision: str = "not_selected"
    audio_probe_at_decision: str = "not_checked"
    audio_candidate_at_decision: str = "not_checked"
    audio_probe_grace_ms: int = 0
    feed_end_reason: str = "pending"
    feed_error_category: str = "none"
    source_reopen_state: str = "idle"
    source_reopen_attempts: int = 0
    source_reopen_successes: int = 0
    source_reopen_started_at: float | None = None
    source_reopen_ms: int | None = None
    source_reopen_reason: str = "none"
    ffmpeg_spawn_ms: int | None = None
    encoder_first_byte_ms: int | None = None
    first_http_write_ms: int | None = None
    # Teardown timing distinguishes HA input disconnect lag from FFmpeg cleanup.
    close_started_at: float | None = None
    cleanup_ms: int | None = None
    ffmpeg_exit_ms: int | None = None
    closed_at_utc: str | None = None
    # Cancellation state is captured *before* teardown.  The caller of
    # asyncio.Task.cancel() is not exposed here; never invent its identity.
    cancel_context: dict | None = None
    # Rate sampling uses actual successful HTTP response writes, not browser
    # state refreshes (which can repeat without new bytes).
    output_samples: deque[tuple[float, int]] = field(default_factory=lambda: deque(maxlen=24))

    def output_rate_kib_s(self, now: float) -> float | None:
        samples = list(self.output_samples)
        if len(samples) < 2:
            return None
        if self.last_output_at is None:
            return None
        if now - self.last_output_at >= 6:
            return 0.0  # A verified six-second lack of HTTP output.
        window = [pair for pair in samples if pair[0] >= now - 6]
        if len(window) < 2:
            return None
        oldest, latest = window[0], window[-1]
        elapsed = latest[0] - oldest[0]
        if elapsed < 1.0:
            return None
        return round(max(0, latest[1] - oldest[1]) / elapsed / 1024, 2)

    def recent_fps(self, now: float) -> float | None:
        """Recent progress FPS, not the declining whole-process average."""
        if self.ffmpeg_start_at is None:
            return None
        samples = list(self.frame_samples)
        if not samples:
            return 0.0 if now - self.ffmpeg_start_at >= 5 else None
        if now - samples[-1][0] >= 5:
            return 0.0
        baseline = next((s for s in samples if s[0] >= now - 5), samples[-1])
        # Accurate windows require sufficient duration; startup remains N/A.
        elapsed = now - baseline[0]
        if elapsed < 1:
            return None
        return round(max(0, self.frames - baseline[1]) / elapsed, 2)

    def as_diagnostic(self, now: float) -> dict:
        return {
            "id": self.serial,
            "phase": self.phase,
            "age_s": round(max(0, now - self.started_at), 1),
            "attempt": self.attempt,
            "audio": self.audio_enabled,
            "ffmpeg_running": self.ffmpeg_running,
            "ffmpeg_frames": self.frames,
            "ffmpeg_fps": self.ffmpeg_fps,  # FFmpeg lifetime-average statistic
            "ffmpeg_fps_5s": self.recent_fps(now),
            "client_route": self.client_route,
            "client_family": self.client_family,
            "http_range_requested": self.http_range_requested,
            "http_accept_media": self.http_accept_media,
            "source_calls_seen": self.source_calls_seen,
            "source_last_age_s": self.source_last_age_s,
            "overlap_on_start": self.overlap_on_start,
            "request_gap_s": self.request_gap_s,
            "queue_current": self.queue_depth,
            "write_pending": self.output_write_pending,
            "input_age_s": round(now - self.last_input_at, 1) if self.last_input_at else None,
            "stdin_age_s": round(now - self.last_stdin_at, 1) if self.last_stdin_at else None,
            "ffmpeg_output_age_s": round(now - self.last_ffmpeg_output_at, 1) if self.last_ffmpeg_output_at else None,
            "progress_age_s": round(now - self.last_progress_at, 1) if self.last_progress_at else None,
            "ffmpeg_output_bytes": self.ffmpeg_output_bytes,
            "http_rate_kib_s": self.output_rate_kib_s(now),
            "attempt_offset_ms": self.attempt_offset_ms,
            "attempt_keyframe_ms": max(0, self.keyframe_ms - self.attempt_offset_ms) if self.keyframe_ms is not None else None,
            "attempt_first_http_write_ms": max(0, self.first_http_write_ms - self.attempt_offset_ms) if self.first_http_write_ms is not None else None,
            "prior_startup_attempts": list(self.prior_startup_attempts),
            "keyframe_ms": self.keyframe_ms,
            "audio_probe_ms": self.audio_probe_ms,
            "audio_wait_ms": self.audio_wait_ms,
            "audio_decision": self.audio_decision,
            "audio_probe_at_decision": self.audio_probe_at_decision,
            "audio_candidate_at_decision": self.audio_candidate_at_decision,
            "audio_probe_grace_ms": self.audio_probe_grace_ms,
            "feed_end_reason": self.feed_end_reason,
            "feed_error_category": self.feed_error_category,
            "source_reopen_state": self.source_reopen_state,
            "source_reopen_attempts": self.source_reopen_attempts,
            "source_reopen_successes": self.source_reopen_successes,
            "source_reopen_age_s": round(max(0, now - self.source_reopen_started_at), 2)
                if self.source_reopen_started_at is not None and self.source_reopen_state == "opening" else None,
            "source_reopen_ms": self.source_reopen_ms,
            "source_reopen_reason": self.source_reopen_reason,
            "ffmpeg_spawn_ms": self.ffmpeg_spawn_ms,
            "encoder_first_byte_ms": self.encoder_first_byte_ms,
            "first_http_write_ms": self.first_http_write_ms,
            "cleanup_ms": self.cleanup_ms,
            "ffmpeg_exit_ms": self.ffmpeg_exit_ms,
            "closed_at_utc": self.closed_at_utc,
            "stall_reason": self.stall_reason,
            "ffmpeg_speed": self.speed,
            "queue_peak": self.queue_highwater,
            "output_bytes": self.output_bytes,
            "first_output_ms": self.first_output_ms,
            "output_sps_width": self.output_probe.width if self.output_probe else None,
            "output_sps_height": self.output_probe.height if self.output_probe else None,
            "output_sps_changes": self.output_probe.changes if self.output_probe else None,
            "output_sps_count": self.output_probe.count if self.output_probe else None,
            "since_output_s": (round(max(0, now - self.last_output_at), 1)
                               if self.last_output_at is not None else None),
            "ffmpeg_stop": self.ffmpeg_stop_method,
            "close_reason": self.close_reason,
            "cancel_context": self.cancel_context,
            "ffmpeg_error": self.ffmpeg_error_category,
            "fallbacks": self.fallback_count,
        }


@dataclass
class CameraSession:
    hass: object
    entry: object
    capability: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    _readers: set[asyncio.Queue] = field(default_factory=set)
    _task: asyncio.Task | None = None
    _diagnostic_task: asyncio.Task | None = None
    _linger: asyncio.TimerHandle | None = None
    _cooldown_until: float = 0.0
    _got_video: bool = False
    _source_cut_count: int = 0
    _source_cut_reason: str = "none"
    _resume_readers: int = 0
    _reopen_times: deque[float] = field(default_factory=deque)
    _closing: bool = False
    quality_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    quality_pending: bool = False
    quality_switching: bool = False
    quality_revision: int = 0
    on_no_video: object | None = None
    on_status: object | None = None
    stage: str = "idle"
    error_code: str = ""
    # Diagnostic metadata ONLY: no cloud URLs, tokens, headers, or response body.
    cloud_bootstrap_step: str = "not_started"
    cloud_http_status: int | None = None
    cloud_http_error_kind: str = "none"
    cloud_probe_state: str = "not_needed"
    # not_needed | refreshed (auto-recovered) | rejected (needs reauth) |
    # temporary | recent | unmanaged. Only rejected/unmanaged request reauth.
    auth_refresh_state: str = "not_needed"
    cloud_probe_selected: str = "original"
    cloud_probe_results: list[dict] = field(default_factory=list)
    cloud_session_flags: dict[str, bool] = field(default_factory=dict)
    last_cloud_probe_results: list[dict] = field(default_factory=list)
    _cloud_probe_until: float = 0.0
    _cloud_probe_lock: threading.Lock = field(default_factory=threading.Lock)
    _got_mpegts: bool = False
    status_listeners: set = field(default_factory=set)
    stage_history: list = field(default_factory=list)
    raw_chunk_count: int = 0
    raw_byte_count: int = 0
    mpegps_pack_count: int = 0
    mpegts_byte_count: int = 0
    last_stage_at: str = ""
    vtm_tcp_connected: bool = False
    vtm_response_received: bool = False
    vtm_client_type: int = 9
    vtm_stream_index: int = 1
    preferred_video_level: int | None = None
    cloud_quality_snapshot: dict = field(default_factory=lambda: {
        "state": "not_probed", "source": "none", "current_video_level": None,
        "quality_options": [], "read_only": True, "switch_control": "not_verified",
    })
    vtm_metadata_source: str = "relay_refresh"
    vtm_profile_prepared: bool = False
    vtm_request_sent: bool = False
    vtm_request_bytes_sent: int = 0
    vtm_response_bytes_received: int = 0
    vtm_any_response_bytes: bool = False
    vtm_control_packet_count: int = 0
    vtm_first_control_code: int | None = None
    vtm_first_control_channel: int | None = None
    vtm_handshake_ms: int = 0
    vtm_socket_metered: bool = False
    vtm_client_library_version: str = "unknown"
    vtm_results: list[int] = field(default_factory=list)
    vtm_redirect_hops: int = 0
    vtm_redirect_auth_original: str = "not_seen"
    vtm_redirect_auth_corrected: bool = False
    vtm_token_source: str = "auth_service"
    vtm_sdk_profile: str = "legacy"
    vtm_ecdh_mode: str = "plain"
    vtm_ecdh_key_available: bool = False
    vtm_ecdh_enabled: bool = False
    vtm_ecdh_control_packets: int = 0
    vtm_ecdh_media_packets: int = 0
    vtm_wire_profile: str = "upstream"
    vtm_terminal_profile: str = "android"
    vtm_stream_biz_source: str = "not_checked"
    vtm_stream_biz_present: bool = False
    media_transport: str = "not_detected"
    media_codec: str = "unknown"
    media_ffmpeg_format: str = "mpeg"
    media_rtp_packets: int = 0
    media_rtp_dropped: int = 0
    media_rtp_drop_reasons: dict[str, int] = field(default_factory=dict)
    media_rtp_other: int = 0
    media_rtp_video_pt: int | None = None
    source_video_width: int | None = None
    source_video_height: int | None = None
    source_video_fps: float | None = None
    source_video_bitrate_kbps: float | None = None
    source_video_sps_state: str = "not_seen"
    source_video_dimension_changes: int = 0
    source_video_sps_count: int = 0
    source_video_sps_age_s: float | None = None
    source_video_measurement_age_s: float | None = None
    media_ps_start_codes: int = 0
    media_psm_start_codes: int = 0
    video_image_encryption: str = "unknown"
    rtp_decrypt_active: bool = False
    rtp_decrypted_nals: int = 0
    output_mode: str = "h264_compatible"
    output_max_width: int | None = 640
    output_fps_cap: int | None = 10
    output_bitrate_kbps: int | None = 750
    ffmpeg_encoding_speed: float | None = None
    output_codec: str = "unknown"
    ffmpeg_decoded_frames: int = 0
    ffmpeg_return_code: int | None = None
    audio_codec: str = "not_detected"
    audio_payload_type: int | None = None
    audio_sample_rate: int | None = None
    audio_channels: int | None = None
    audio_rtp_packets: int = 0
    audio_access_units: int = 0
    audio_adts_bytes: int = 0
    audio_invalid_packets: int = 0
    audio_output_enabled: bool = False
    audio_output_bytes: int = 0
    audio_queue_drops: int = 0
    audio_input_ended: bool = False
    audio_input_end_reason: str = "none"
    audio_delivery_mode: str = "auto"
    audio_video_queue_highwater: int = 0
    output_container: str = "mpegts"
    media_output_bytes: int = 0
    audio_auto_fallback: bool = False
    audio_auto_fallback_reason: str = "none"
    audio_decode_probe: str = "not_checked"
    audio_decode_probe_units: int = 0
    audio_probe_mono: str = "not_checked"
    audio_probe_stereo: str = "not_checked"
    audio_probe_error_category: str = "none"
    audio_verified_channels: int | None = None
    audio_crypto_probe_mode: str = "not_checked"
    audio_decrypt_active: bool = False
    audio_decrypted_aus: int = 0
    audio_probe_encrypted_mono: str = "not_checked"
    audio_probe_encrypted_stereo: str = "not_checked"
    # Only a hint for the next probe. It is NOT used to admit audio.
    _audio_probe_hint: tuple[str, int] | None = None
    audio_probe_candidate: str = "not_checked"
    audio_probe_attempts_ms: dict[str, int] = field(default_factory=dict)
    audio_probe_layout_hint: str = "not_checked"
    audio_probe_queue_wait_ms: int = 0
    audio_probe_retry_count: int = 0
    audio_probe_elapsed_ms: int = 0
    audio_probe_attempt_history: list[dict] = field(default_factory=list)
    av_input_timeline: str = "not_started"
    av_video_pes: int = 0
    av_audio_pes: int = 0
    active_http_views: int = 0
    peak_http_views: int = 0
    total_http_requests: int = 0
    stream_source_calls: int = 0
    stream_source_recent: list[dict] = field(default_factory=list)
    last_http_closed_mono: float | None = None
    last_http_cancel_context: dict | None = None
    last_stream_source_call_at: float | None = None
    last_http_started_at: float | None = None
    active_ffmpeg_processes: int = 0
    peak_ffmpeg_processes: int = 0
    http_view_sequence: int = 0
    http_views: dict[int, HttpViewTrace] = field(default_factory=dict)
    http_tasks: dict[int, asyncio.Task] = field(default_factory=dict)
    recent_http_views: list[dict] = field(default_factory=list)
    last_http_close_reason: str = "none"
    last_ffmpeg_stop_method: str = "none"
    ffmpeg_current_fps: float | None = None
    http_single_view_bytes: int | None = None
    http_single_view_first_output_ms: int | None = None
    http_single_view_rate_kib_s: float | None = None
    last_http_closed_at_utc: str | None = None
    last_http_cleanup_ms: int | None = None
    ffmpeg_stderr_category: str = "none"
    media_other_rtp_types: dict = field(default_factory=dict)

    def note_stream_source(self) -> None:
        """Count HA camera source requests without changing their URL/cache key."""
        now = asyncio.get_running_loop().time()
        self.stream_source_calls += 1
        self.stream_source_recent.append({
            "at_utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "call": self.stream_source_calls,
            "active_http": len(self.http_views),
            "last_http_close_reason": self.last_http_close_reason,
            "since_previous_source_s": round(now - self.last_stream_source_call_at, 2)
                if self.last_stream_source_call_at is not None else None,
            "since_http_close_s": round(now - self.last_http_closed_mono, 2)
                if self.last_http_closed_mono is not None else None,
        })
        del self.stream_source_recent[:-8]
        self.last_stream_source_call_at = now
        # The next HTTP trace/periodic tick will publish this: emitting a camera
        # state update from stream_source could itself trigger extra UI refreshes.

    def _begin_http_view(self) -> HttpViewTrace:
        now = asyncio.get_running_loop().time()
        self.http_view_sequence += 1
        view = HttpViewTrace(self.http_view_sequence, now)
        view.overlap_on_start = len(self.http_views)
        view.source_calls_seen = self.stream_source_calls
        if self.last_stream_source_call_at is not None:
            view.source_last_age_s = round(max(0, now - self.last_stream_source_call_at), 2)
        if self.last_http_started_at is not None:
            view.request_gap_s = round(max(0, now - self.last_http_started_at), 2)
        self.last_http_started_at = now
        self.http_views[view.serial] = view
        current = asyncio.current_task()
        if current is not None:
            self.http_tasks[view.serial] = current
        self.total_http_requests += 1
        self._refresh_http_metrics()
        self._notify_diagnostics()
        return view

    def _notify_diagnostics(self) -> None:
        if callable(self.on_status):
            self.on_status()
        for listener in tuple(self.status_listeners):
            listener()

    def refresh_quality_observation(self) -> None:
        if self.cloud_quality_snapshot.get("state") == "available":
            self.cloud_quality_snapshot = {
                **self.cloud_quality_snapshot,
                "observed_at_utc": datetime.now(timezone.utc).isoformat(),
            }
            self._notify_diagnostics()

    def _refresh_http_metrics(self) -> None:
        """Do not confuse concurrent encoders with a single encoder's speed."""
        self.active_http_views = len(self.http_views)
        self.peak_http_views = max(self.peak_http_views, self.active_http_views)
        self.active_ffmpeg_processes = sum(v.ffmpeg_running for v in self.http_views.values())
        self.peak_ffmpeg_processes = max(
            self.peak_ffmpeg_processes, self.active_ffmpeg_processes
        )
        # Legacy fields are trustworthy only when one HTTP view is alive.
        if len(self.http_views) == 1:
            view = next(iter(self.http_views.values()))
            self.ffmpeg_encoding_speed = view.speed
            self.ffmpeg_current_fps = view.ffmpeg_fps
            self.ffmpeg_decoded_frames = view.frames
            self.http_single_view_bytes = view.output_bytes
            self.http_single_view_first_output_ms = view.first_output_ms
            self.http_single_view_rate_kib_s = view.output_rate_kib_s(asyncio.get_running_loop().time())
        else:
            self.ffmpeg_encoding_speed = None
            self.ffmpeg_current_fps = None
            self.ffmpeg_decoded_frames = 0
            self.http_single_view_bytes = None
            self.http_single_view_first_output_ms = None
            self.http_single_view_rate_kib_s = None

    def _end_http_view(self, view: HttpViewTrace) -> None:
        self.http_views.pop(view.serial, None)
        self.http_tasks.pop(view.serial, None)
        now = asyncio.get_running_loop().time()
        self.last_http_close_reason = view.close_reason
        self.last_http_closed_mono = now
        if view.close_reason == "request_cancelled":
            self.last_http_cancel_context = view.cancel_context
        self.last_ffmpeg_stop_method = view.ffmpeg_stop_method
        view.closed_at_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        self.last_http_closed_at_utc = view.closed_at_utc
        self.last_http_cleanup_ms = view.cleanup_ms
        result = view.as_diagnostic(now)
        result["phase"] = "closed"
        self.recent_http_views.append(result)
        del self.recent_http_views[:-6]
        self._refresh_http_metrics()
        self._notify_diagnostics()

    @property
    def ffmpeg_recent_fps(self) -> float | None:
        if len(self.http_views) != 1:
            return None
        return next(iter(self.http_views.values())).recent_fps(asyncio.get_running_loop().time())

    def http_active_diagnostics(self) -> list[dict]:
        now = asyncio.get_running_loop().time()
        return [v.as_diagnostic(now) for v in self.http_views.values()]

    def _set_status(self, stage: str, error_code: str = "") -> None:
        """Expose credential-free diagnostic stages in camera entity attributes."""
        # A late keepalive/transport callback must not overwrite a terminal
        # failure, e.g. the HTTP first-keyframe timeout.
        if self.stage == "stream_error" and stage not in ("stream_error", "connecting"):
            return
        if stage == "vtm_control_packet_received" and self.stage in (
            "keyframe_ready", "ffmpeg_starting", "mpegts_output_ready", "media_output_ready", "streaming"
        ):
            return
        if stage == self.stage and error_code == self.error_code:
            return
        self.stage = stage
        self.error_code = error_code
        self.last_stage_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.stage_history.append(stage if not error_code else f"{stage} ({error_code})")
        del self.stage_history[:-10]
        if error_code:
            LOGGER.warning("EZVIZ App: stage=%s; error=%s", stage, error_code)
        else:
            LOGGER.debug("EZVIZ App: stage=%s", stage)
        if callable(self.on_status):
            self.on_status()
        for listener in tuple(self.status_listeners):
            listener()

    async def _publish_diagnostics(self):
        """Publish live counters every two seconds while cloud input is active.

        Do not recreate the camera, Lovelace card or stream on a state update.
        """
        try:
            while True:
                await asyncio.sleep(2)
                if (self._task is None or self._task.done()) and not self.http_views:
                    break
                self._refresh_http_metrics()
                self._notify_diagnostics()
        except asyncio.CancelledError:
            pass

    def _record_cloud_probe(self, client) -> None:
        state = getattr(client, "_ezviz_probe_state", "not_needed")
        results = list(getattr(client, "_ezviz_probe_results", []))
        self.cloud_session_flags = dict(getattr(client, "_ezviz_probe_session_flags", {}))
        # A cooldown retry only repeats the baseline. It cannot disprove two
        # independent authorization denials from the preceding comparison.
        if state == "cooldown" and self.cloud_probe_state == "needs_auth_verification":
            return
        if state in ("failed", "recovered", "needs_auth_verification", "halted_rate_limit"):
            self.last_cloud_probe_results = results.copy()
        self.cloud_probe_state = state
        self.cloud_probe_selected = getattr(client, "_ezviz_probe_selected", "original")
        self.cloud_probe_results = results

    def _acquire_cloud_probe(self) -> bool:
        """One comparison burst per config-entry camera per ten minutes.

        The HA Stream worker may independently reopen the HTTP source many
        times. This lock is deliberately shared across those request workers.
        """
        from .cn_client import RESOURCE_PROBE_COOLDOWN_SECONDS
        with self._cloud_probe_lock:
            now = time.monotonic()
            if now < self._cloud_probe_until:
                return False
            self._cloud_probe_until = now + RESOURCE_PROBE_COOLDOWN_SECONDS
            return True

    def _native_client(self):
        """Use the account's shared, self-refreshing App session."""
        from .cn_client import make_cn_client
        account = getattr(self.entry, "account_session", None)
        client = account.client() if account is not None else make_cn_client(self.entry.data["token"])
        client._ezviz_probe_permit = self._acquire_cloud_probe
        client._ezviz_auto_quality_stream = True
        client._ezviz_prefer_max_quality = self.preferred_video_level is None
        return client

    def _refresh_after_auth_failure(self, client, err):
        """Blocking: refresh an expired App session once; return a retry client.

        The CN resource API answers an expired session with HTTP 500 (and the
        comparison probes with 401), which pyezvizapi never treats as expiry.
        Only a refresh rejected by the cloud keeps the reauth-required state.
        """
        status = getattr(client, "_ezviz_bootstrap_http_status", None)
        if status is None:
            status = safe_cloud_http_status(err)
        probe = getattr(client, "_ezviz_probe_state", None)
        auth_like = (probe == "needs_auth_verification" or status in (401, 403)
                     or type(err).__name__ in ("EzvizAuthTokenExpired", "EzvizAuthVerificationCode"))
        if not auth_like and status != 500:
            return None
        account = getattr(self.entry, "account_session", None)
        if account is None:
            if auth_like:
                self.auth_refresh_state = "unmanaged"
            return None
        from .session_manager import REFRESHED, REJECTED
        result = account.refresh(getattr(client, "_ezviz_session_id", None), auth_evidence=auth_like)
        if result == REFRESHED:
            self.auth_refresh_state = "refreshed"
            self.cloud_probe_state = "not_needed"
            return self._native_client()
        if auth_like:
            self.auth_refresh_state = result
            if result != REJECTED and probe == "needs_auth_verification":
                # Not proven: do not make the card demand reauthentication.
                client._ezviz_probe_state = f"session_refresh_{result}"
        return None

    async def frames(self) -> AsyncGenerator[bytes,None]:
        """Each new reader starts at the next keyframe; closes on disconnect."""
        loop=asyncio.get_running_loop()
        if self._closing or self.quality_switching:
            raise LiveError("Session is closing or switching quality")
        if loop.time() < self._cooldown_until:
            raise LiveError("Camera cooldown after failed stream")
        q = asyncio.Queue(maxsize=_VIEWER_QUEUE_LIMIT)
        self._readers.add(q)
        if self._linger:
            self._linger.cancel()
            self._linger = None
        if self._task is None:
            self._set_status("connecting")
            self._task = self.hass.async_create_background_task(
                self._produce(), f"{DOMAIN} cloud stream"
            )
            if self._diagnostic_task is None or self._diagnostic_task.done():
                self._diagnostic_task = self.hass.async_create_background_task(
                    self._publish_diagnostics(), f"{DOMAIN} diagnostics"
                )
        started = False
        try:
            while True:
                item = await q.get()
                if item is None:
                    break
                if isinstance(item, Exception):
                    raise item
                payload, keyframe, media_kind, stamp = item
                if media_kind == "audio":
                    if started:
                        yield ("audio", payload, stamp)
                    continue
                started = started or keyframe
                if started:
                    yield ("video", payload, stamp)
        finally:
            self._readers.discard(q)
            if not self._readers and self._task and not self._linger:
                self._linger = loop.call_later(STREAM_LINGER_SECONDS,self._stop_if_idle)

    def _stop_if_idle(self):
        self._linger = None
        if self._task and not self._readers:
            if not self.quality_switching:
                self.preferred_video_level = None
            self._task.cancel()

    def _broadcast(self, item):
        for q in tuple(self._readers):
            if q.full():
                self._readers.discard(q)
                # Make space for the terminal error without unbounded memory.
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
                q.put_nowait(LiveError("Slow client exceeded video buffer"))
            else:
                q.put_nowait(item)

    async def reset_quality_source(self):
        """Drain only this camera's outputs and producer; keep entity/session alive."""
        if self._linger:
            self._linger.cancel()
            self._linger = None
        camera = getattr(self, "camera_entity", None)
        worker = getattr(camera, "stream", None)
        if worker is not None:
            await worker.stop()
        tasks = [t for t in self.http_tasks.values() if t is not asyncio.current_task() and not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._linger:
            self._linger.cancel()
            self._linger = None
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._task = None
        self._readers.clear()
        self._cooldown_until = 0.
        self._got_video = False
        self._got_mpegts = False

    async def close(self):
        self._closing = True
        # Config-entry reload/unload must also stop locally served HTTP relays.
        # The cloud producer is separate and only stops after these readers exit.
        current = asyncio.current_task()
        tasks = [t for t in self.http_tasks.values() if t is not current and not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._diagnostic_task:
            self._diagnostic_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._diagnostic_task
            self._diagnostic_task = None
        if self._linger:
            self._linger.cancel()
            self._linger = None
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        for q in self._readers:
            if not q.full():
                q.put_nowait(None)
        self._readers.clear()

    async def _raw(self) -> AsyncGenerator[bytes,None]:
        """Read synchronous cloud VTM transport into a bounded async queue."""
        try:
            client = self._native_client()
        except Exception as err:
            self.cloud_bootstrap_step = "bootstrap_other"
            self.cloud_http_error_kind = safe_cloud_http_error_kind(err)
            self._set_status("stream_error", f"bootstrap:{type(err).__name__}")
            raise LiveError("Unable to initialize cloud client") from None
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue(maxsize=_RAW_QUEUE_LIMIT)
        done = threading.Event()
        client._ezviz_probe_cancelled = done.is_set
        holder = []

        def send(chunk):
            """Thread-side bounded handoff: never enqueue unlimited loop callbacks."""
            if done.is_set():
                return False
            try:
                future = asyncio.run_coroutine_threadsafe(queue.put(chunk), loop)
                try:
                    future.result(timeout=3)
                    return True
                except Exception:
                    future.cancel()
                    done.set()
                    return False
            except RuntimeError:
                done.set()  # event loop stopped
                return False

        def reader():
            nonlocal client
            stream = None
            stage = "bootstrap"
            try:
                try:
                    self.vtm_client_library_version = dist_version("pyezvizapi")
                except PackageNotFoundError:
                    self.vtm_client_library_version = "unknown"
                serial = self.entry.data[CONF_SERIAL]
                channel = int(self.entry.data[CONF_CHANNEL])
                profile = CNVTMProfile(
                    client_type=int(self.entry.options.get("stream_client_type", 9)),
                    stream_index=int(self.entry.options.get("stream_index", 1)),
                    channel=channel,
                    metadata_source=str(self.entry.options.get("vtm_metadata_source", "relay_refresh")),
                    token_source=str(self.entry.options.get("vtm_token_source", "auth_service")),
                    sdk_profile=str(self.entry.options.get("vtm_sdk_profile", "legacy")),
                    ecdh_mode=str(self.entry.options.get("vtm_ecdh_mode", "plain")),
                    terminal_profile=str(self.entry.options.get("vtm_terminal_profile", "android")),
                )
                self.vtm_client_type = profile.client_type
                self.vtm_stream_index = profile.stream_index
                self.vtm_metadata_source = profile.metadata_source
                self.vtm_token_source = profile.token_source
                self.vtm_sdk_profile = profile.sdk_profile
                self.vtm_ecdh_mode = profile.ecdh_mode
                self.vtm_terminal_profile = profile.terminal_profile
                # A metering proxy measures only byte counts, never wire payloads.
                def metered_factory(address, timeout):
                    raw_socket = socket.create_connection(address, timeout)
                    self.vtm_socket_metered = True
                    return _TrackedSocket(raw_socket, self, loop)
                # Record the selected bootstrap route before opening it, so a
                # failure in constructor/metadata never masquerades as an
                # attempt through the upstream auth-service path.
                if (profile.token_source == "app_session"
                        and profile.sdk_profile == "android_2026"
                        and profile.metadata_source == "resource_vtm"
                        and profile.client_type in (1, 3)):
                    self.vtm_wire_profile = "native_app_login_ios_pending" if profile.terminal_profile == "login_ios" else "native_app_android_pending"
                try:
                    stream = open_cn_vtm_stream(
                        client, serial, profile, timeout=STREAM_WAKE_TIMEOUT,
                        socket_factory=metered_factory,
                    )
                except Exception as bootstrap_error:
                    if done.is_set():
                        raise
                    retry = self._refresh_after_auth_failure(client, bootstrap_error)
                    if retry is None:
                        raise
                    with contextlib.suppress(Exception):
                        client.close_session()
                    client = retry
                    client._ezviz_probe_cancelled = done.is_set
                    stream = open_cn_vtm_stream(
                        client, serial, profile, timeout=STREAM_WAKE_TIMEOUT,
                        socket_factory=metered_factory,
                    )
                if self.auth_refresh_state not in ("refreshed", "not_needed"):
                    self.auth_refresh_state = "not_needed"
                # A cancelled bootstrap must not leave a newly opened socket alive.
                holder.append(stream)
                if done.is_set():
                    with contextlib.suppress(Exception):
                        stream.close()
                    return
                self.cloud_bootstrap_step = getattr(client, "_ezviz_bootstrap_step", "complete")
                self._record_cloud_probe(client)
                self.vtm_profile_prepared = True
                self.vtm_wire_profile = getattr(stream, "ezviz_wire_profile", "upstream")
                self.vtm_stream_biz_source = getattr(stream, "ezviz_stream_biz_source", "not_checked")
                self.vtm_stream_biz_present = bool(getattr(stream, "ezviz_stream_biz_present", False))
                self.vtm_stream_index = getattr(stream, "ezviz_stream_index", profile.stream_index)
                quality = getattr(stream, "ezviz_quality_snapshot", None)
                if isinstance(quality, dict):
                    self.cloud_quality_snapshot = {
                        **quality, "observed_at_utc": datetime.now(timezone.utc).isoformat(),
                    }
                self.video_image_encryption = getattr(stream, "ezviz_image_encryption", "unknown")
                def on_decrypted(kind):
                    if kind == "control":
                        self.vtm_ecdh_control_packets += 1
                    elif kind == "media":
                        self.vtm_ecdh_media_packets += 1
                if getattr(stream, "ezviz_native_transport", False):
                    self.vtm_ecdh_key_available = stream.server_key is not None
                    self.vtm_ecdh_enabled = bool(stream.ecdh)
                    stream.on_decrypted = on_decrypted
                elif profile.ecdh_mode == "ecdh_auto":
                    # Legacy fallback only; independent native route carries
                    # encryption and media on its own complete transport.
                    public_key = read_public_key_from_resources(client, serial, channel)
                    self.vtm_ecdh_key_available = public_key is not None
                    if public_key is None:
                        raise CNVtmCryptoError("ecdh_server_key_missing")
                    install_optional_ecdh(stream, public_key[0], public_key[1], on_decrypted=on_decrypted)
                    self.vtm_ecdh_enabled = True
                # These hooks distinguish successful request transmission from
                # blocking in sendall and full vs partial response packets.
                original_send = stream.send_packet
                def tracked_send(*args, **kwargs):
                    number = original_send(*args, **kwargs)
                    if not self.vtm_request_sent:
                        self.vtm_request_sent = True
                        loop.call_soon_threadsafe(self._set_status, "vtm_request_sent")
                    return number
                stream.send_packet = tracked_send
                original_read = stream.read_packet
                def tracked_read(*args, **kwargs):
                    packet = original_read(*args, **kwargs)
                    # read_packet() also returns every media packet. Prior
                    # versions counted all 3,000+ video packets as "control"
                    # and repeatedly hid the actual parser/timeout stage.
                    if int(packet.channel) == 0:
                        self.vtm_control_packet_count += 1
                        if self.vtm_first_control_code is None:
                            self.vtm_first_control_code = int(packet.message_code)
                            self.vtm_first_control_channel = int(packet.channel)
                        loop.call_soon_threadsafe(self._set_status, "vtm_control_packet_received")
                    return packet
                stream.read_packet = tracked_read
                loop.call_soon_threadsafe(self._set_status, "vtm_metadata_ready")
                stage = "tcp_connect"
                stream.connect()
                self.vtm_tcp_connected = True
                loop.call_soon_threadsafe(self._set_status, "vtm_tcp_connected")
                with stream:
                    stage = "transport_start"
                    loop.call_soon_threadsafe(self._set_status, "vtm_streaminfo_waiting")
                    started_at = time.monotonic()
                    def on_handshake(result=None, hop=0, redirect_auth=None,
                                     redirect_auth_corrected=False):
                        # Only integer statuses and auth mode; never store URLs,
                        # server keys, session IDs, media bytes or access tokens.
                        if redirect_auth is not None:
                            self.vtm_redirect_hops = max(self.vtm_redirect_hops, hop + 1)
                            self.vtm_redirect_auth_original = redirect_auth
                            self.vtm_redirect_auth_corrected = bool(redirect_auth_corrected)
                        elif isinstance(result, int):
                            self.vtm_results.append(result)
                            del self.vtm_results[:-5]
                    try:
                        info = start_cn_vtm_stream(stream, on_response=on_handshake)
                    finally:
                        self.vtm_handshake_ms = round((time.monotonic() - started_at) * 1000)
                    self.vtm_response_received = True
                    result = getattr(info, "result", None)
                    if result not in (None, 0, "0"):
                        # Only expose a numeric status, never the server response.
                        code = str(result)
                        if not code.isdigit() or len(code) > 8:
                            code = "other"
                        raise LiveError(f"vtm_streaminfo_rejected_{code}")
                    loop.call_soon_threadsafe(self._set_status, "vtm_streaminfo_ok")
                    stage = "transport_read"
                    loop.call_soon_threadsafe(self._set_status, "waiting_packets")
                    first_packet = True
                    for body in stream.iter_payloads():
                        if done.is_set():
                            break
                        if body:
                            if first_packet:
                                loop.call_soon_threadsafe(self._set_status, "packets_received")
                                first_packet = False
                            if len(body) > _MAX_INPUT_CHUNK:
                                raise LiveError("Cloud chunk exceeded size limit")
                            if not send(body):
                                break
            except Exception as err:
                if not done.is_set():
                    step = getattr(client, "_ezviz_bootstrap_step", None)
                    if isinstance(step, str) and step in (
                        "resource_pagelist", "resource_metadata", "session_token",
                        "native_url", "complete",
                    ):
                        self.cloud_bootstrap_step = step
                    elif stage == "bootstrap":
                        self.cloud_bootstrap_step = "bootstrap_other"
                    self.cloud_http_status = getattr(client, "_ezviz_bootstrap_http_status", None)
                    if self.cloud_http_status is None:
                        self.cloud_http_status = safe_cloud_http_status(err)
                    self.cloud_http_error_kind = getattr(client, "_ezviz_bootstrap_error_kind", None) or safe_cloud_http_error_kind(err)
                    self._record_cloud_probe(client)
                    # No raw exception text: it might contain sensitive stream tickets.
                    # Vendor exception messages may embed URLs or tickets;
                    # classify only recognized, fixed failure signatures.
                    description = str(err).lower()
                    if isinstance(err, CNVTMProfileError):
                        error_code = f"cn_profile:{str(err)}"
                    elif isinstance(err, CNVtmCryptoError):
                        error_code = f"ecdh:{str(err)}"
                    elif isinstance(err, CNAppTransportError):
                        error_code = f"native:{str(err)}"
                    elif isinstance(err, LiveError) and description.startswith("vtm_streaminfo_rejected_"):
                        error_code = description
                    elif stage == "transport_start" and type(err).__name__ == "DeviceException" and "timed out" in description:
                        error_code = "vtm_streaminfo_timeout"
                    else:
                        error_code = f"{stage}:{type(err).__name__}"
                    loop.call_soon_threadsafe(self._set_status, "stream_error", error_code)
                    send(LiveError("Cloud stream stopped before playable video"))
            finally:
                send(None)
                with contextlib.suppress(Exception):
                    client.close_session()

        thread = threading.Thread(target=reader,name=f"ezviz-app-{self.entry.entry_id[:8]}",daemon=True)
        thread.start()
        first_packet_wait = True
        try:
            while True:
                try:
                    # Starting a sleeping camera can take longer than the per-packet
                    # idle timeout. The v0.1.2 first-packet wait was incorrectly 15s.
                    timeout = STREAM_WAKE_TIMEOUT + 25 if first_packet_wait else STREAM_IDLE_TIMEOUT
                    item = await asyncio.wait_for(queue.get(), timeout=timeout)
                except TimeoutError as exc:
                    self._set_status("stream_error", "first_packet_timeout" if first_packet_wait else "packet_idle_timeout")
                    raise LiveError("Cloud stream idle timeout") from exc
                if item is None:
                    break
                if isinstance(item,Exception):
                    raise item
                first_packet_wait = False
                self.raw_chunk_count += 1
                self.raw_byte_count += len(item)
                yield item
            if done.is_set():
                raise LiveError("Cloud stream overwhelmed bounded queue")
        finally:
            done.set()
            for stream in holder:
                with contextlib.suppress(Exception):
                    stream.close()
            # Thread closes its own requests session. Never block the HA loop.
            # Keep the thread daemonized so a stuck vendor socket cannot stop HA.


    @staticmethod
    def _aac_error_category(message: bytes) -> str:
        """Never expose decoder stderr or audio bytes in entity attributes."""
        lower = message.lower()
        if b"channel element" in lower or b"channel config" in lower or b"channels" in lower:
            return "channel_layout_mismatch"
        if b"input buffer exhausted" in lower or b"number of bands" in lower or b"invalid data" in lower:
            return "aac_raw_data_invalid"
        if b"header" in lower or b"syncword" in lower or b"sample rate" in lower:
            return "aac_header_invalid"
        if b"unsupported" in lower or b"not implemented" in lower:
            return "aac_codec_unsupported"
        return "unknown_decoder_failure" if lower else "no_decoder_detail"

    async def _check_aac_sample(self, data: bytes, verify_code: str | None = None) -> None:
        """Determine whether the camera's AAC is encrypted before admitting audio.

        The official-app IDMX path may encrypt whole AES blocks of *each*
        AAC access unit separately from video. The structure of the RTP/AU
        header does not tell us whether its AAC body is clear. Only real PCM
        output from a correctly decoded sample enables audio; never guess.
        All media and the verification code remain in memory and off logs.
        """
        self.audio_decode_probe = "checking"
        ffmpeg = get_ffmpeg_manager(self.hass).binary
        results: dict[tuple[str, int], tuple[str, str]] = {}
        self.audio_probe_attempts_ms = {}
        self.audio_probe_queue_wait_ms = 0
        self.audio_probe_retry_count = 0
        self.audio_probe_elapsed_ms = 0
        self.audio_probe_attempt_history = []
        loop = asyncio.get_running_loop()
        probe_started = loop.time()
        deadline = probe_started + _AAC_PROBE_BUDGET
        layout_hint = _aac_sample_layout_hint(data, verify_code)
        self.audio_probe_layout_hint = (
            f"{layout_hint[0]}_{'mono' if layout_hint[1] == 1 else 'stereo'}"
            if layout_hint else "inconclusive"
        )
        candidates = _ordered_aac_candidates(verify_code, layout_hint or self._audio_probe_hint)

        async def attempt(mode: str, channels: int, timeout_s: float) -> tuple[str, str]:
            try:
                payload = reframe_adts_sample(
                    data, channels,
                    decrypt_key=verify_code if mode == "encrypted" else None,
                )
            except ValueError:
                return "invalid_adts_sample", "aac_header_invalid"
            proc = None
            gate = _aac_probe_gate()
            queued_at = loop.time()
            acquired = False
            try:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return "timeout", "probe_budget_exhausted"
                try:
                    async with asyncio.timeout(remaining):
                        await gate.acquire()
                        acquired = True
                except TimeoutError:
                    return "timeout", "probe_queue_timeout"
                finally:
                    self.audio_probe_queue_wait_ms += int((loop.time() - queued_at) * 1000)
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return "timeout", "probe_budget_exhausted"
                try:
                    async with asyncio.timeout(min(timeout_s, remaining)):
                        proc = await asyncio.create_subprocess_exec(
                            ffmpeg, "-hide_banner", "-nostats", "-v", "error",
                            "-threads", "1", "-filter_threads", "1",
                            "-f", "aac", "-i", "pipe:0", "-frames:a", "8",
                            "-f", "s16le", "-acodec", "pcm_s16le", "-threads", "1", "pipe:1",
                            stdin=asyncio.subprocess.PIPE,
                            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                        )
                        pcm, errors = await proc.communicate(payload)
                except TimeoutError:
                    return "timeout", "probe_timeout"
                if proc.returncode == 0 and len(pcm) >= 8192:
                    return "decoded", "none"
                return "rejected", self._aac_error_category(errors)
            except (OSError, ValueError):
                return "unavailable", "probe_unavailable"
            finally:
                # Also runs on cancellation: no process may retain the gate.
                try:
                    if proc is not None and proc.returncode is None:
                        with contextlib.suppress(ProcessLookupError):
                            proc.kill()
                        # Reap the killed child with a bounded cleanup interval.
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(proc.wait(), timeout=2)
                finally:
                    if acquired:
                        gate.release()

        try:
            # Probe one candidate at a time: avoids CPU spikes on a 2-vCPU VM.
            # A previously decoded candidate goes first, but is revalidated
            # with real PCM every time; there is no unverified codec reuse.
            accepted = None
            for mode, channels in candidates:
                name = f"{mode}_{'mono' if channels == 1 else 'stereo'}"
                self.audio_probe_candidate = name
                timeout_s = _AAC_HINT_TIMEOUT if (mode, channels) in (self._audio_probe_hint, layout_hint) else _AAC_CANDIDATE_TIMEOUT
                while True:
                    started = loop.time()
                    result = await attempt(mode, channels, timeout_s)
                    # A strong fresh layout vote outranks a cached layout.
                    if result[0] == "decoded" and layout_hint and (mode, channels) != layout_hint:
                        result = ("layout_mismatch", "channel_layout_mismatch")
                    elapsed = int((loop.time() - started) * 1000)
                    results[mode, channels] = result
                    self.audio_probe_attempts_ms[name] = self.audio_probe_attempts_ms.get(name, 0) + elapsed
                    self.audio_probe_attempt_history.append({"candidate": name, "result": result[0],
                        "category": result[1], "elapsed_ms": elapsed})
                    # Retry a transient decoder timeout once per sample. Never
                    # retry invalid ADTS, rejected PCM, or expired queue budget.
                    if (result == ("timeout", "probe_timeout")
                            and self.audio_probe_retry_count < _AAC_RETRY_LIMIT
                            and deadline - loop.time() >= 0.5):
                        self.audio_probe_retry_count += 1
                        continue
                    break
                if result[0] == "decoded":
                    accepted = (mode, channels)
                    break
                if loop.time() >= deadline:
                    break
            self.audio_probe_mono = results.get(('clear',1),('not_checked','none'))[0]
            self.audio_probe_stereo = results.get(('clear',2),('not_checked','none'))[0]
            self.audio_probe_encrypted_mono = results.get(('encrypted',1),('not_checked','none'))[0]
            self.audio_probe_encrypted_stereo = results.get(('encrypted',2),('not_checked','none'))[0]
            if accepted is not None:
                mode, channels = accepted
                self.audio_verified_channels = channels
                self.audio_channels = channels
                self.audio_crypto_probe_mode = f"{mode}_{'mono' if channels == 1 else 'stereo'}"
                self.audio_decrypt_active = mode == "encrypted"
                self.audio_decode_probe = "passed"
                self.audio_probe_error_category = "none"
                self._audio_probe_hint = accepted
            elif any(v[0] == 'timeout' for v in results.values()):
                self.audio_decode_probe = "timeout"
                self.audio_probe_error_category = next(
                    (v[1] for v in results.values() if v[1] in ("probe_queue_timeout", "probe_budget_exhausted")),
                    "probe_timeout")
                self.audio_crypto_probe_mode = "rejected"
            elif any(v[0] == 'unavailable' for v in results.values()):
                self.audio_decode_probe = "unavailable"
                self.audio_probe_error_category = "probe_unavailable"
                self.audio_crypto_probe_mode = "rejected"
            else:
                self.audio_decode_probe = "decoder_rejected"
                self.audio_crypto_probe_mode = "rejected"
                self.audio_probe_error_category = next(
                    (category for _, category in results.values() if category not in ("none", "no_decoder_detail")),
                    "unknown_decoder_failure",
                )
        finally:
            self.audio_probe_elapsed_ms = int((loop.time() - probe_started) * 1000)
            self.audio_probe_candidate = "complete"
            if callable(self.on_status):
                self.on_status()
            for listener in tuple(self.status_listeners):
                listener()

    async def _produce(self):
        self.cloud_bootstrap_step = "not_started"
        self.cloud_http_status = None
        self.cloud_http_error_kind = "none"
        if self.cloud_probe_state != "needs_auth_verification":
            self.cloud_probe_state = "not_needed"
            self.cloud_probe_selected = "original"
            self.cloud_probe_results = []
        self.cloud_session_flags = {}
        self._got_video = False
        self._got_mpegts = False
        self.vtm_tcp_connected = False
        self.vtm_response_received = False
        self.vtm_profile_prepared = False
        self.vtm_request_sent = False
        self.vtm_request_bytes_sent = 0
        self.vtm_response_bytes_received = 0
        self.vtm_any_response_bytes = False
        self.vtm_control_packet_count = 0
        self.vtm_first_control_code = None
        self.vtm_first_control_channel = None
        self.vtm_handshake_ms = 0
        self.vtm_socket_metered = False
        self.vtm_results.clear()
        self.vtm_redirect_hops = 0
        self.vtm_redirect_auth_original = "not_seen"
        self.vtm_redirect_auth_corrected = False
        self.vtm_ecdh_key_available = False
        self.vtm_ecdh_enabled = False
        self.vtm_ecdh_control_packets = 0
        self.vtm_ecdh_media_packets = 0
        self.vtm_wire_profile = "upstream"
        self.vtm_stream_biz_source = "not_checked"
        self.vtm_stream_biz_present = False
        self.media_transport = "not_detected"
        self.media_codec = "unknown"
        self.media_ffmpeg_format = "mpeg"
        self.media_rtp_packets = 0
        self.media_rtp_dropped = 0
        self.media_rtp_drop_reasons = {}
        self.media_rtp_other = 0
        self.media_rtp_video_pt = None
        self.cloud_quality_snapshot = {
            "state": "not_probed", "source": "none", "current_video_level": None,
            "quality_options": [], "read_only": True, "switch_control": "not_verified",
        }
        self.source_video_width = None
        self.source_video_height = None
        self.source_video_fps = None
        self.source_video_bitrate_kbps = None
        self.source_video_sps_state = "not_seen"
        self.source_video_dimension_changes = 0
        self.source_video_sps_count = 0
        self.source_video_sps_age_s = None
        self.source_video_measurement_age_s = None
        self.media_ps_start_codes = 0
        self.media_psm_start_codes = 0
        self.raw_chunk_count = 0
        self.raw_byte_count = 0
        self.mpegps_pack_count = 0
        self.mpegts_byte_count = 0
        self.video_image_encryption = "unknown"
        self.rtp_decrypt_active = False
        self.rtp_decrypted_nals = 0
        self.output_mode = self.entry.options.get("video_output_mode", "h264_compatible")
        self.output_max_width = 640
        self.output_fps_cap = 10
        self.output_bitrate_kbps = 750
        self.ffmpeg_encoding_speed = None
        self.output_codec = "unknown"
        self.ffmpeg_decoded_frames = 0
        self.ffmpeg_return_code = None
        self.audio_codec = "not_detected"
        self.audio_payload_type = None
        self.audio_sample_rate = None
        self.audio_channels = None
        self.audio_rtp_packets = 0
        self.audio_access_units = 0
        self.audio_adts_bytes = 0
        self.audio_invalid_packets = 0
        self.audio_output_enabled = False
        self.audio_output_bytes = 0
        self.audio_queue_drops = 0
        self.audio_input_ended = False
        self.audio_input_end_reason = "none"
        self.audio_delivery_mode = "auto"
        self.audio_video_queue_highwater = 0
        self.output_container = "mpegts"
        self.media_output_bytes = 0
        self.audio_auto_fallback = False
        self.audio_auto_fallback_reason = "none"
        self.audio_decode_probe = "not_checked"
        self.audio_decode_probe_units = 0
        self.audio_probe_mono = "not_checked"
        self.audio_probe_stereo = "not_checked"
        self.audio_probe_error_category = "none"
        self.audio_verified_channels = None
        self.audio_crypto_probe_mode = "not_checked"
        self.audio_decrypt_active = False
        self.audio_decrypted_aus = 0
        self.audio_probe_encrypted_mono = "not_checked"
        self.audio_probe_encrypted_stereo = "not_checked"
        self.audio_probe_candidate = "not_checked"
        self.audio_probe_attempts_ms = {}
        self.audio_probe_layout_hint = "not_checked"
        self.audio_probe_queue_wait_ms = 0
        self.audio_probe_retry_count = 0
        self.audio_probe_elapsed_ms = 0
        self.audio_probe_attempt_history = []
        self.av_input_timeline = "not_started"
        self.av_video_pes = 0
        self.av_audio_pes = 0
        # HTTP request counters are managed by get(), not the shared VTM worker.
        self.ffmpeg_stderr_category = "none"
        self.media_other_rtp_types = {}
        ending = None
        cancelled = False
        retryable_cut = True
        cut_reason = "source_eof"
        aac_probe_task = None
        stage = "waiting_packets"
        try:
            code = self.entry.options.get(
                CONF_VERIFY_CODE, self.entry.data.get(CONF_VERIFY_CODE)
            ) or None
            crypto_mode = self.entry.options.get("rtp_video_crypto", "auto")
            # Before network bootstrap, cloud encryption status is still unknown.
            # Feed router only after metadata/stream gives a deterministic flag.
            router = MediaRouter(has_video_code=bool(code))
            rtp_crypto_decided = False
            aac_probe_frames: list[bytes] = []
            async with contextlib.aclosing(self._raw()) as source:
                async for body in source:
                    stage = "media_detect_and_unpack"
                    previous_transport = router.transport
                    # The native metadata is populated by the producer thread before
                    # any media reaches this queue. Never mistake ECDH transport
                    # encryption for device-level video image encryption.
                    if not rtp_crypto_decided:
                        decrypt = crypto_mode == "on" or (
                            crypto_mode == "auto" and self.video_image_encryption == "on")
                        self.rtp_decrypt_active = bool(decrypt and code)
                        router._verify_code = code if self.rtp_decrypt_active else None
                        rtp_crypto_decided = True
                    batch = router.feed(body)
                    # AAC-hbr requires strict AU-length validation on a separate
                    # RTP payload type. Unknown nonvideo packets remain ignored.
                    audio_frames = router.take_audio()
                    audio = router.audio
                    if audio.payload_type is not None:
                        self.audio_codec = audio.codec
                        self.audio_payload_type = audio.payload_type
                        self.audio_sample_rate = audio.sample_rate
                        self.audio_channels = self.audio_verified_channels or audio.channels
                    self.audio_rtp_packets = audio.rtp_packets
                    self.audio_access_units = audio.access_units
                    self.audio_adts_bytes = audio.adts_bytes
                    self.audio_invalid_packets = audio.invalid_packets
                    if audio_frames:
                        for audio_frame, audio_rtp_ts in audio_frames:
                            stamp = RtpTime(audio_rtp_ts, audio.sample_rate,
                                            time.monotonic_ns()) if audio.codec == "aac_hbr" else None
                            self._broadcast((audio_frame, False, "audio", stamp))
                            if audio.codec == "aac_hbr" and len(aac_probe_frames) < _AAC_PROBE_MIN_UNITS:
                                aac_probe_frames.append(audio_frame)
                        if (len(aac_probe_frames) >= _AAC_PROBE_MIN_UNITS and aac_probe_task is None):
                            self.audio_decode_probe_units = len(aac_probe_frames)
                            aac_probe_task = self.hass.async_create_background_task(
                                self._check_aac_sample(
                                    b"".join(aac_probe_frames),
                                    code if self.rtp_decrypt_active else None,
                                ),
                                f"{DOMAIN} AAC decode self-check"
                            )
                    if router.rtp is not None:
                        self.rtp_decrypted_nals = router.rtp.decrypt_count
                        source_metrics = router.rtp.source_probe.metrics()
                        self.source_video_width = source_metrics["width"]
                        self.source_video_height = source_metrics["height"]
                        self.source_video_fps = source_metrics["fps"]
                        self.source_video_bitrate_kbps = source_metrics["bitrate_kbps"]
                        self.source_video_sps_state = source_metrics["sps_state"]
                        self.source_video_dimension_changes = source_metrics["dimension_changes"]
                        self.source_video_sps_count = source_metrics["sps_count"]
                        self.source_video_sps_age_s = source_metrics["sps_age_s"]
                        self.source_video_measurement_age_s = source_metrics["measurement_age_s"]
                    self.media_transport = router.transport
                    self.media_codec = router.codec if router.codec != "unknown" else router.ps.codec if router.transport == "mpeg_ps" else "unknown"
                    self.media_ffmpeg_format = router.ffmpeg_format
                    self.media_rtp_packets = router.rtp_packet_count
                    self.media_rtp_dropped = router.rtp_dropped
                    self.media_rtp_drop_reasons = dict(router.rtp_drop_reasons)
                    self.media_rtp_other = router.rtp_other
                    self.media_other_rtp_types = dict(router.other_rtp_types)
                    self.media_rtp_video_pt = router.rtp_video_pt
                    self.media_ps_start_codes = router.ps_pack_signatures
                    self.media_psm_start_codes = router.psm_signatures
                    if router.transport != previous_transport:
                        self._set_status("media_format_identified")
                    if not batch:
                        continue
                    if router.transport == "mpeg_ps":
                        self.mpegps_pack_count += len(batch)
                        if not self._got_video:
                            self._set_status("mpegps_parsed")
                        stage = "decrypt_mpegps"
                        clear = await self.hass.async_add_executor_job(
                            decrypt_packs, [packet for packet, _ in batch], code, router.ps.codec
                        )
                        self.media_codec = router.ps.codec
                        decoded = zip(clear, batch, strict=True)
                        if not self._got_video:
                            self._set_status("decrypted" if code else "unencrypted_input")
                        produced = ((payload, metadata[1], None) for payload, metadata in decoded)
                    else:
                        # RTP has been reassembled into codec Annex-B NALs;
                        # MPEG-TS is already a container and needs no PS parser.
                        produced = iter(batch)
                    for item in produced:
                        payload, keyframe = item[:2]
                        stamp = (RtpTime(item[2], 90000, time.monotonic_ns())
                                 if len(item) > 2 and item[2] is not None else None)
                        if keyframe and not self._got_video:
                            self._got_video = True
                            self._set_status("keyframe_ready")
                        self._broadcast((payload, keyframe, "video", stamp))
        except asyncio.CancelledError:
            cancelled=True
            raise
        except Exception as err:
            # Only an established transport cut is retryable; do not loop on
            # invalid media, wrong keys, queue overflows, or authentication.
            retryable_cut = isinstance(err, LiveError) and str(err) in (
                "Cloud stream stopped before playable video", "Cloud stream idle timeout")
            cut_reason = classify_live_feed_error(err)
            ending = LiveError("Unable to decode or receive camera video")
            if not self.error_code:
                reason = (f"media_format:{err}" if isinstance(err, MediaFormatError)
                          else f"{stage}:{type(err).__name__}")
                self._set_status("stream_error", reason)
        finally:
            if aac_probe_task is not None and not aac_probe_task.done():
                aac_probe_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await aac_probe_task
            if (self._got_video and not cancelled and retryable_cut
                    and not self._closing and self.cloud_http_status not in (401, 403)
                    and self.cloud_probe_state != "needs_auth_verification"):
                self._source_cut_count += 1
                self._source_cut_reason = cut_reason
            self._task = None
            if not self._got_video and not cancelled:
                self._cooldown_until=asyncio.get_running_loop().time()+STREAM_COOLDOWN_SECONDS
                if not self._resume_readers and callable(self.on_no_video):
                    self.on_no_video()
                if not self.error_code:
                    self._set_status("stream_error", "no_mpegps_keyframe")
                ending=ending or LiveError("No keyframe received")
            self._broadcast(ending)


def find_session(hass,entry_id):
    return hass.data.get(DOMAIN,{}).get(entry_id)




def _safe_cancel_context(request, session: CameraSession, trace: HttpViewTrace) -> dict:
    """Read-only, bounded snapshot *before* HTTP task cancellation tears down FFmpeg.

    A CancellationError in aiohttp does not identify its initiator; an open
    socket and active media output do not prove whether it was HA Stream,
    HTTP disconnect, or server task management. Never attribute a caller.
    """
    now = asyncio.get_running_loop().time()
    try:
        transport = request.transport
        transport_state = "missing" if transport is None else (
            "closing" if transport.is_closing() else "open")
    except (AttributeError, RuntimeError, OSError):
        transport_state = "unknown"
    def age(instant: float | None) -> float | None:
        return round(max(0, now - instant), 2) if instant is not None else None
    task = asyncio.current_task()
    return {
        "at_utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "at_request_ms": int((now - trace.started_at) * 1000),
        "phase_before_teardown": trace.phase,
        "request_transport_state": transport_state,
        "task_cancel_pending": bool(task and task.cancelling()),
        "request_output_age_s": age(trace.last_output_at),
        "ffmpeg_output_age_s": age(trace.last_ffmpeg_output_at),
        "input_age_s": age(trace.last_input_at),
        "ffmpeg_stdin_age_s": age(trace.last_stdin_at),
        "ffmpeg_progress_age_s": age(trace.last_progress_at),
        "last_source_call_age_s": age(session.last_stream_source_call_at),
        "source_calls_at_cancel": session.stream_source_calls,
        "output_bytes_before_teardown": trace.output_bytes,
        "ffmpeg_frames_before_teardown": trace.frames,
        "ffmpeg_running_before_teardown": trace.ffmpeg_running,
        "queue_depth_before_teardown": trace.queue_depth,
        "http_write_pending_before_teardown": trace.output_write_pending,
        "origin": "unknown_task_cancellation",
    }


def _reserve_source_reopen(session: CameraSession, trace: HttpViewTrace, cut_seen: int) -> bool:
    """Reserve one bounded reopen only for a new, confirmed producer cut."""
    if (session._closing or trace.phase != "streaming" or trace.first_http_write_ms is None
            or session._source_cut_count <= cut_seen or len(session.http_views) != 1
            or session._task is not None or session.cloud_http_status in (401, 403)
            or session.cloud_probe_state == "needs_auth_verification"):
        return False
    now = asyncio.get_running_loop().time()
    while session._reopen_times and now - session._reopen_times[0] >= _SOURCE_REOPEN_WINDOW:
        session._reopen_times.popleft()
    if len(session._reopen_times) >= _SOURCE_REOPEN_LIMIT:
        trace.source_reopen_state = "budget_exhausted"
        return False
    session._reopen_times.append(now)
    trace.source_reopen_attempts += 1
    trace.source_reopen_state = "opening"
    trace.source_reopen_started_at = now
    trace.source_reopen_reason = session._source_cut_reason
    return True


async def _prime_reopened_av(session: CameraSession, source, expected_channels: int,
                             expected_format: str, expected_dimensions: tuple) -> list[tuple]:
    """Read the new keyframe and verify the new AAC stream before reusing FFmpeg.

    Bound the prefix and wall time; never splice incompatible media parameters.
    ``frames`` guarantees that its first video item starts at a new keyframe.
    """
    prefix = []
    prefix_bytes = 0
    async with asyncio.timeout(_SOURCE_REOPEN_TIMEOUT):
        await asyncio.sleep(_SOURCE_REOPEN_DELAY)
        while len(prefix) < _AUTO_AUDIO_PREFIX_LIMIT and prefix_bytes < _AUTO_AUDIO_PREFIX_BYTES:
            item = await anext(source)
            prefix.append(item)
            prefix_bytes += len(item[1])
            if session.media_transport != "rtp" or session.media_ffmpeg_format != expected_format:
                raise LiveError("reopen_incompatible_video")
            dimensions = (session.source_video_width, session.source_video_height)
            if all(expected_dimensions) and all(dimensions) and dimensions != expected_dimensions:
                raise LiveError("reopen_incompatible_dimensions")
            if session.audio_decode_probe == "passed":
                if (session.audio_codec != "aac_hbr" or session.audio_verified_channels != expected_channels
                        or session.audio_sample_rate != 16000):
                    raise LiveError("reopen_incompatible_audio")
                return prefix
            if session.audio_decode_probe in ("timeout", "unavailable", "decoder_rejected"):
                raise LiveError("reopen_audio_unverified")
        raise LiveError("reopen_prefix_limit")


class EzvizAppLiveView(HomeAssistantView):
    go2rtc_transport = False
    compatibility_video = False
    url = "/api/ezviz_app/live/{entry_id}"
    name = "api:ezviz_app:live"
    requires_auth = False

    async def get(self, request: web.Request, entry_id: str) -> web.StreamResponse:
        """Never let a stalled audio mux prevent known-good video.

        The first attempt may use the camera's AAC audio. If FFmpeg cannot
        produce an initial fragment, fully tear it down and resubscribe to the
        next H8 video keyframe using video-only MPEG-TS. This remains the same
        HTTP request: the HA stream worker never observes a failed 503 first.
        """
        hass = request.app[KEY_HASS]
        if request.remote not in ("127.0.0.1", "::1"):
            raise web.HTTPNotFound
        transport = request.transport
        peer = transport.get_extra_info("peername") if transport is not None and hasattr(transport, "get_extra_info") else None
        if (peer and peer[0] not in ("127.0.0.1", "::1")) or any(
            k in request.headers for k in ("X-Forwarded-For", "Forwarded", "X-Real-IP")
        ):
            raise web.HTTPNotFound
        session = find_session(hass, entry_id)
        if session is None or session.quality_switching or not hmac.compare_digest(
            request.query.get("auth", "").encode(), session.capability.encode()
        ):
            raise web.HTTPNotFound
        # An HTTP stream may retry while the shared camera transport lingers.
        # Clear an earlier HTTP error even if _produce is still alive.
        if session.stage == "stream_error":
            session._set_status("connecting")
        if session._task is not None and not session._task.done():
            session.refresh_quality_observation()
        trace = session._begin_http_view()
        # Categorize only local loopback vs remote transport. Do not retain IPs,
        # User-Agent, Host, URL or bearer/capability secrets.
        trace.client_route = "ha_loopback" if request.remote in ("127.0.0.1", "::1") else "network_or_proxy"
        headers = request.headers
        trace.client_family = _safe_http_client_family(headers.get("User-Agent", ""))
        trace.http_range_requested = "Range" in headers
        accept = headers.get("Accept", "").lower()[:128]
        trace.http_accept_media = "video/" in accept or "application/vnd.apple.mpegurl" in accept
        try:
            try:
                result = await self._serve_once(request, session, trace=trace, force_video_only=False)
            except _AudioMuxStartupTimeout:
                trace.prior_startup_attempts.append({
                    "attempt": trace.attempt, "reason": "av_first_output_failed",
                    "elapsed_ms": int((asyncio.get_running_loop().time() - trace.started_at) * 1000),
                    "keyframe_ms": trace.keyframe_ms, "audio_probe_ms": trace.audio_probe_ms,
                    "ffmpeg_spawn_ms": trace.ffmpeg_spawn_ms, "audio_decision": trace.audio_decision,
                    "ffmpeg_error": trace.ffmpeg_error_category,
                })
                trace.fallback_count += 1
                session.audio_auto_fallback = True
                session.audio_auto_fallback_reason = "av_first_output_timeout"
                session._set_status("audio_fallback_to_video")
                result = await self._serve_once(request, session, trace=trace, force_video_only=True)
            if trace.close_reason == "none":
                trace.close_reason = "stream_ended"
            return result
        except asyncio.CancelledError:
            if trace.cancel_context is None:
                trace.cancel_context = _safe_cancel_context(request, session, trace)
            trace.close_reason = "request_cancelled"
            raise
        except (ConnectionError, BrokenPipeError, asyncio.IncompleteReadError):
            trace.close_reason = "client_disconnected"
            raise
        except web.HTTPException:
            trace.close_reason = "http_error"
            raise
        except Exception:
            trace.close_reason = "internal_error"
            raise
        finally:
            session._end_http_view(trace)


    async def _serve_once(
        self, request: web.Request, session: CameraSession, *,
        trace: HttpViewTrace, force_video_only: bool
    ) -> web.StreamResponse:
        """One FFmpeg stdin for AV, with RTP timestamps multiplexed before FFmpeg.

        This removes the competing HEVC+AAC pipe probes and their incompatible
        clock origins. Video-only retains the proven original input path.
        """
        hass = request.app[KEY_HASS]
        trace.attempt += 1
        trace.attempt_offset_ms = int((asyncio.get_running_loop().time() - trace.started_at) * 1000)
        trace.phase = "waiting_keyframe"
        trace.audio_enabled = False
        trace.frames = 0
        trace.speed = None
        trace.ffmpeg_fps = None
        trace.queue_highwater = 0
        trace.first_output_ms = None
        trace.output_probe = None
        trace.ffmpeg_start_at = None
        trace.ffmpeg_stop_method = "not_started"
        trace.ffmpeg_error_category = "none"
        trace.last_input_at = None
        trace.last_stdin_at = None
        trace.last_ffmpeg_output_at = None
        trace.last_progress_at = None
        trace.queue_depth = 0
        trace.output_write_pending = False
        trace.ffmpeg_output_bytes = 0
        trace.stall_reason = "none"
        trace.frame_samples.clear()
        trace.output_samples.clear()
        trace.keyframe_ms = None
        trace.audio_probe_ms = None
        trace.audio_wait_ms = None
        trace.audio_decision = "not_selected"
        trace.audio_probe_at_decision = "not_checked"
        trace.audio_candidate_at_decision = "not_checked"
        trace.audio_probe_grace_ms = 0
        trace.feed_end_reason = "pending"
        trace.feed_error_category = "none"
        trace.ffmpeg_spawn_ms = None
        trace.encoder_first_byte_ms = None
        trace.first_http_write_ms = None
        trace.close_started_at = None
        trace.cleanup_ms = None
        trace.ffmpeg_exit_ms = None
        # Probe reads must never cancel the live async generator on a short
        # timeout: wait_for(anext(frames)) can *close* that generator, turning
        # a temporary packet gap into a false FFmpeg EOF / HA Stream restart.
        async with contextlib.AsyncExitStack() as frame_stack:
            frames = await frame_stack.enter_async_context(contextlib.aclosing(session.frames()))
            pending_frame: asyncio.Task | None = None

            async def close_pending_frame() -> None:
                nonlocal pending_frame
                if pending_frame is not None:
                    if not pending_frame.done():
                        pending_frame.cancel()
                    with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration, LiveError):
                        await pending_frame
                    pending_frame = None

            frame_stack.push_async_callback(close_pending_frame)

            async def probe_next_frame() -> tuple | None:
                """Return None on a short gap, leaving one anext() alive."""
                nonlocal pending_frame
                if pending_frame is None:
                    pending_frame = asyncio.create_task(anext(frames))
                try:
                    item = await asyncio.wait_for(asyncio.shield(pending_frame), timeout=0.15)
                except TimeoutError:
                    return None
                pending_frame = None
                return item

            try:
                first = await asyncio.wait_for(anext(frames), timeout=STREAM_WAKE_TIMEOUT + 30)
            except (StopAsyncIteration, LiveError, TimeoutError) as err:
                if not session.error_code:
                    session._set_status("stream_error", "first_keyframe_timeout")
                raise web.HTTPServiceUnavailable from err
            trace.keyframe_ms = int((asyncio.get_running_loop().time() - trace.started_at) * 1000)
            session._set_status("ffmpeg_starting")
            trace.phase = "probing_audio"
            input_format = session.media_ffmpeg_format
            if input_format not in ("mpeg", "mpegts", "h264", "hevc"):
                session._set_status("stream_error", "unrecognized_input_demuxer")
                raise web.HTTPServiceUnavailable

            prefix = [first]
            prefix_bytes = len(first[1])
            configured_mode = str(session.entry.options.get("audio_delivery_mode", "auto"))
            session.audio_delivery_mode = configured_mode
            # v0.3.17: Do not pick video-only at the first keyframe simply
            # because the independent 24-AU AAC check has not finished yet.
            # In particular a short HA/libavformat preflight can otherwise
            # advertise MPEG-TS, then the real worker opens AAC/fMP4 seconds
            # later. Bound both time and prefetched frames, keeping video-only
            # compatibility for cameras without verified AAC.
            if (configured_mode == "auto" and not force_video_only
                    and session.media_transport == "rtp"):
                audio_wait_started = asyncio.get_running_loop().time()
                standard_deadline = audio_wait_started + _AUTO_AUDIO_READY_TIMEOUT
                extended_deadline = standard_deadline + _AUTO_AUDIO_PROBE_GRACE
                verify_until = standard_deadline
                while len(prefix) < _AUTO_AUDIO_PREFIX_LIMIT and prefix_bytes < _AUTO_AUDIO_PREFIX_BYTES:
                    # A probe that just passed exactly at the deadline is valid
                    # and must win over the time-budget fallback.
                    if (session.audio_codec == "aac_hbr"
                            and session.audio_access_units >= 2
                            and session.audio_decode_probe == "passed"
                            and session.audio_verified_channels in (1, 2)):
                        break
                    now = asyncio.get_running_loop().time()
                    if now >= verify_until:
                        # Never keep a camera with NO detected AAC waiting
                        # beyond the standard budget. A started decoder check
                        # receives bounded grace for queued decoding and a
                        # transient timeout retry. No-audio stays on the short budget.
                        if (verify_until == standard_deadline
                                and session.audio_codec == "aac_hbr"
                                and session.audio_decode_probe in ("not_checked", "checking")
                                and session._task is not None
                                and not session._task.done()):
                            verify_until = extended_deadline
                        else:
                            break
                    # Explicitly unsupported audio codecs cannot become AAC.
                    if session.audio_codec not in ("not_detected", "aac_hbr"):
                        break
                    # A hard probe failure is not cured by waiting longer;
                    # don't turn a broken AAC path into an indefinite hold.
                    if session.audio_decode_probe in ("timeout", "unavailable", "decoder_rejected"):
                        break
                    if session._task is None or session._task.done():
                        break
                    try:
                        item = await probe_next_frame()
                        if item is not None:
                            prefix.append(item)
                            prefix_bytes += len(item[1])
                    except TimeoutError:
                        continue
                    except StopAsyncIteration:
                        break
                    except LiveError as err:
                        # Do not turn an upstream bootstrap failure into HTTP 500.
                        if not session.error_code:
                            session._set_status("stream_error", "source_ended_during_audio_probe")
                        raise web.HTTPServiceUnavailable from err
                trace.audio_wait_ms = int((asyncio.get_running_loop().time() - audio_wait_started) * 1000)
                trace.audio_probe_grace_ms = max(0, trace.audio_wait_ms - int(_AUTO_AUDIO_READY_TIMEOUT * 1000))
            else:
                trace.audio_wait_ms = 0
            trace.audio_probe_ms = int((asyncio.get_running_loop().time() - trace.started_at) * 1000)
            # G.711 cannot be put into an AAC TS program without a separate
            # encoder. H8 has independently verified RFC3640 AAC-hbr PT=104.
            with_audio = (not force_video_only and configured_mode != "video_only"
                          and session.media_transport == "rtp"
                          and input_format in ("h264", "hevc")
                          and session.audio_codec == "aac_hbr"
                          and session.audio_access_units >= 2
                          and session.audio_decode_probe == "passed"
                          and session.audio_verified_channels in (1, 2))
            trace.audio_probe_at_decision = session.audio_decode_probe
            trace.audio_candidate_at_decision = session.audio_probe_candidate
            if force_video_only:
                trace.audio_decision = "forced_video_fallback"
                session.audio_delivery_mode = "auto_fallback_video_only"
            elif configured_mode == "video_only":
                trace.audio_decision = "configured_video_only"
            elif with_audio:
                trace.audio_decision = "verified_aac"
            elif session.media_transport != "rtp":
                trace.audio_decision = "non_rtp_source"
            elif session.audio_codec not in ("not_detected", "aac_hbr"):
                trace.audio_decision = "unsupported_audio_codec"
            elif session.audio_decode_probe in ("timeout", "unavailable", "decoder_rejected"):
                trace.audio_decision = "aac_probe_failed"
            elif len(prefix) >= _AUTO_AUDIO_PREFIX_LIMIT or prefix_bytes >= _AUTO_AUDIO_PREFIX_BYTES:
                trace.audio_decision = "audio_prefix_limit"
            else:
                trace.audio_decision = "aac_not_ready_at_deadline"
            session.audio_output_enabled = with_audio
            if with_audio:
                session.audio_auto_fallback = False
                session.audio_auto_fallback_reason = "none"
            session.av_input_timeline = "rtp_90khz_single_ts" if with_audio else "video_only"
            session.output_container = "fmp4" if with_audio and not self.go2rtc_transport else "mpegts"
            configured_video_mode = str(session.entry.options.get("video_output_mode", "h264_compatible"))
            effective_video_mode = configured_video_mode
            if configured_video_mode == "h264_fhd":
                cur_lvl = session.cloud_quality_snapshot.get("current_video_level")
                cur_names = {
                    q.get("name")
                    for q in session.cloud_quality_snapshot.get("quality_options", [])
                    if isinstance(q, dict) and q.get("video_level") == cur_lvl
                }
                if session.vtm_stream_index == 2 or cur_names & {"流畅", "均衡", "标清"}:
                    effective_video_mode = "h264_balanced"
                elif cur_names == {"高清"}:
                    effective_video_mode = "h264_hd"
            video_profile = None if self.go2rtc_transport and not self.compatibility_video else get_video_profile(effective_video_mode)
            transcode = input_format == "hevc" and video_profile is not None
            session.output_codec = "h264" if transcode else session.media_codec
            session.output_mode = video_profile.name if transcode else (f"{input_format}_copy" if input_format in ("h264", "hevc") else "container_copy")
            session.output_max_width = video_profile.max_width if transcode else None
            session.output_fps_cap = video_profile.fps if transcode else None
            session.output_bitrate_kbps = video_profile.bitrate_kbps if transcode else None
            if session.output_container == "mpegts" and session.output_codec in ("h264", "hevc"):
                trace.output_probe = TsOutputDimensions(session.output_codec)
            trace.audio_enabled = with_audio
            trace.phase = "ffmpeg_starting"
            session._refresh_http_metrics()
            session._notify_diagnostics()

            ffmpeg = get_ffmpeg_manager(hass).binary
            ffmpeg_args = [ffmpeg, "-hide_banner", "-nostats", "-loglevel", "error",
                           "-progress", "pipe:2", "-fflags", "+genpts",
                           "-analyzeduration", "2000000", "-probesize", "1000000",
                           "-f", "mpegts" if with_audio else input_format, "-i", "pipe:0",
                           "-map", "0:v:0"]
            if with_audio:
                # Remux-only AAC leaves the fragmented MP4 initialization segment
                # without a usable AAC AudioSpecificConfig on this stream. HA's
                # stream worker rejects audio streams whose profile is unknown.
                # Re-encoding 16-kHz AAC-LC (mono/stereo, as decode-probed)
                # makes the encoder supply a valid mp4a/esds config at startup.
                audio_channels = session.audio_verified_channels
                if audio_channels not in (1, 2):
                    raise ValueError("audio_channels_not_verified")
                ffmpeg_args += ["-map", "0:a:0", "-c:a", "aac",
                                "-ar", "16000", "-ac", str(audio_channels),
                                "-b:a", "32000" if audio_channels == 1 else "48000",
                                "-max_interleave_delta", "1000000"]
            else:
                ffmpeg_args += ["-an"]
            if transcode:
                # Leave known-good baseline unchanged. Optional profiles only
                # raise the maximum output size; never upscale a substream.
                assert video_profile is not None
                ffmpeg_args += ["-vf", video_profile.filtergraph,
                                "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                                "-threads", "1", "-b:v", f"{video_profile.bitrate_kbps}k",
                                "-maxrate", f"{video_profile.maxrate_kbps}k",
                                "-bufsize", f"{video_profile.buffer_kbps}k",
                                "-g", str(video_profile.gop), "-pix_fmt", "yuv420p"]
            else:
                ffmpeg_args += ["-c:v", "copy"]
            if with_audio and not self.go2rtc_transport:
                if input_format == "hevc" and not transcode:
                    ffmpeg_args += ["-tag:v", "hvc1"]
                # A single timestamped TS input avoids dual-pipe probing; fMP4
                # output supplies ASC instead of passing ADTS into HA's MP4 mux.
                # The AAC encoder emits AudioSpecificConfig directly; do not
                # apply the ADTS bitstream filter to encoder output.
                ffmpeg_args += ["-movflags",
                                "frag_keyframe+empty_moov+default_base_moof",
                                "-f", "mp4", "pipe:1"]
            else:
                ffmpeg_args += ["-muxdelay", "0", "-muxpreload", "0", "-f", "mpegts", "pipe:1"]
            try:
                proc = await asyncio.create_subprocess_exec(
                    *ffmpeg_args, stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
            except OSError as err:
                session._set_status("stream_error", f"ffmpeg_launch:{type(err).__name__}")
                raise web.HTTPServiceUnavailable from err
            trace.ffmpeg_running = True
            trace.ffmpeg_start_at = asyncio.get_running_loop().time()
            trace.ffmpeg_spawn_ms = int((trace.ffmpeg_start_at - trace.started_at) * 1000)
            session._refresh_http_metrics()

            async def stats():
                try:
                    while line := await proc.stderr.readline():
                        if line.startswith(b"frame="):
                            n = line.partition(b"=")[2].strip()
                            if n.isdigit():
                                next_frames = int(n)
                                if next_frames > trace.frames:
                                    trace.frames = next_frames
                                    t = asyncio.get_running_loop().time()
                                    trace.last_progress_at = t
                                    trace.frame_samples.append((t, next_frames))
                                session._refresh_http_metrics()
                        elif line.startswith(b"fps="):
                            try:
                                fps = float(line.partition(b"=")[2].strip())
                                if 0 <= fps < 1000:
                                    trace.ffmpeg_fps = round(fps, 2)
                            except (ValueError, OverflowError):
                                pass
                        elif line.startswith(b"speed="):
                            # The progress counter is a diagnostic, not an
                            # automatic load controller. x < 1 can suggest lag.
                            try:
                                value = line.partition(b"=")[2].strip().rstrip(b"x")
                                speed = float(value)
                                if 0 < speed < 1000:
                                    trace.speed = round(speed, 2)
                                    session._refresh_http_metrics()
                            except (ValueError, OverflowError):
                                pass
                        else:
                            lower = line.lower()
                            if b"error" in lower or b"invalid" in lower or b"failed" in lower:
                                if b"aac" in lower or b"channel" in lower:
                                    trace.ffmpeg_error_category = "aac_decoder_error"
                                elif b"hevc" in lower or b"video" in lower:
                                    trace.ffmpeg_error_category = "video_decoder_error"
                                elif b"mux" in lower or b"mp4" in lower:
                                    trace.ffmpeg_error_category = "muxer_error"
                                else:
                                    trace.ffmpeg_error_category = "other_ffmpeg_error"
                                session.ffmpeg_stderr_category = trace.ffmpeg_error_category
                except (OSError, ValueError):
                    pass
            stats_task = asyncio.create_task(stats())
            video_queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=256)
            mux = SingleInputTsMux(audio=with_audio, video_codec=input_format) if with_audio else None
            media_last_audio_at = asyncio.get_running_loop().time()
            audio_started = False
            original_dimensions = (session.source_video_width, session.source_video_height)
            original_channels = session.audio_verified_channels
            original_cut_count = session._source_cut_count

            async def writer():
                try:
                    while True:
                        chunk = await video_queue.get()
                        trace.queue_depth = video_queue.qsize()
                        if chunk is None:
                            break
                        proc.stdin.write(chunk)
                        await proc.stdin.drain()
                        trace.last_stdin_at = asyncio.get_running_loop().time()
                except (BrokenPipeError, ConnectionError, OSError):
                    return
                finally:
                    with contextlib.suppress(OSError):
                        proc.stdin.close()

            async def feed():
                nonlocal media_last_audio_at, audio_started, pending_frame
                try:
                    async def submit(kind: str, payload: bytes, stamp: RtpTime | None):
                        nonlocal media_last_audio_at, audio_started
                        if kind == "audio" and not with_audio:
                            return
                        if mux is not None:
                            if stamp is None:
                                return
                            if kind == "audio":
                                audio_started = True
                                media_last_audio_at = asyncio.get_running_loop().time()
                                if session.audio_input_ended:
                                    session.audio_input_ended = False
                                    session.audio_input_end_reason = "none"
                                    session._notify_diagnostics()
                                session.audio_output_bytes += len(payload)
                                if session.audio_verified_channels in (1, 2):
                                    decrypt_key = None
                                    if session.audio_decrypt_active:
                                        decrypt_key = (session.entry.options.get(
                                            CONF_VERIFY_CODE, session.entry.data.get(CONF_VERIFY_CODE)
                                        ) or None)
                                        if not decrypt_key:
                                            raise ValueError("missing_verified_aac_key")
                                    payload = reframe_one_adts(
                                        payload, session.audio_verified_channels, decrypt_key=decrypt_key
                                    )
                                    if decrypt_key:
                                        session.audio_decrypted_aus += 1
                            chunk = mux.feed(kind, payload, stamp)
                            session.av_video_pes = mux.video_pes_count
                            session.av_audio_pes = mux.audio_pes_count
                        else:
                            if kind != "video":
                                return
                            chunk = payload
                        if not chunk:
                            return
                        await video_queue.put(chunk)
                        trace.last_input_at = asyncio.get_running_loop().time()
                        trace.queue_depth = video_queue.qsize()
                        trace.queue_highwater = max(trace.queue_highwater, video_queue.qsize())
                        session.audio_video_queue_highwater = max(
                            session.audio_video_queue_highwater, trace.queue_highwater)
                        if with_audio and audio_started and not session.audio_input_ended and (asyncio.get_running_loop().time() - media_last_audio_at > 8):
                            session.audio_input_ended = True
                            session.audio_input_end_reason = "audio_inactivity_8s"
                            session._notify_diagnostics()
                    for item in prefix:
                        await submit(*item)
                    # The probe may have a shielded pending read when its
                    # deadline elapses. Consume exactly that read before
                    # iterating again; a second anext() would be concurrent.
                    cut_seen = original_cut_count
                    try:
                        if pending_frame is not None:
                            task = pending_frame
                            pending_frame = None
                            await submit(*(await task))
                        async for item in frames:
                            await submit(*item)
                    except StopAsyncIteration:
                        pass
                    except LiveError as err:
                        trace.feed_error_category = classify_live_feed_error(err)
                        if session._source_cut_count <= cut_seen:
                            raise
                    # Only an established RTP AV stream is timestamped and
                    # compatible with this splice. Other input formats retain
                    # the existing bounded client-side recovery path.
                    while mux is not None and _reserve_source_reopen(session, trace, cut_seen):
                        cut_seen = session._source_cut_count
                        session._resume_readers += 1
                        owns_resume = True
                        try:
                            session._notify_diagnostics()
                            async with contextlib.aclosing(session.frames()) as reopened:
                                reopened_prefix = await _prime_reopened_av(
                                    session, reopened, original_channels, input_format, original_dimensions)
                                # One TS program/one FFmpeg process, but a new RTP
                                # epoch. Do not manufacture frames or insert TS
                                # keepalives into the HTTP fMP4 output.
                                mux.rebase_source()
                                session.audio_output_enabled = True
                                session.audio_delivery_mode = configured_mode
                                session.av_input_timeline = "rtp_90khz_single_ts"
                                session.output_container = "mpegts" if self.go2rtc_transport else "fmp4"
                                session.output_codec = "h264" if transcode else session.media_codec
                                session.output_mode = video_profile.name if transcode else (f"{input_format}_copy" if input_format in ("h264", "hevc") else "container_copy")
                                session.output_max_width = video_profile.max_width if transcode else None
                                session.output_fps_cap = video_profile.fps if transcode else None
                                session.output_bitrate_kbps = video_profile.bitrate_kbps if transcode else None
                                session.media_output_bytes = trace.output_bytes
                                session._got_mpegts = True
                                trace.source_reopen_successes += 1
                                trace.source_reopen_ms = int((asyncio.get_running_loop().time() - trace.source_reopen_started_at) * 1000)
                                trace.source_reopen_state = "resumed"
                                trace.feed_error_category = "none"
                                session._set_status("media_output_ready")
                                session._notify_diagnostics()
                                session._resume_readers -= 1
                                owns_resume = False
                                audio_started = False
                                for item in reopened_prefix:
                                    await submit(*item)
                                async for item in reopened:
                                    await submit(*item)
                        except asyncio.CancelledError:
                            if trace.source_reopen_state == "opening":
                                trace.source_reopen_state = "cancelled"
                            raise
                        except (LiveError, StopAsyncIteration, TimeoutError, OSError, ValueError) as err:
                            if trace.source_reopen_state == "opening":
                                trace.source_reopen_state = "failed"
                                trace.source_reopen_reason = str(err) if isinstance(err, LiveError) and str(err).startswith("reopen_") else type(err).__name__
                                break
                            trace.feed_error_category = classify_live_feed_error(err)
                            if session._source_cut_count <= cut_seen:
                                raise
                        finally:
                            if owns_resume:
                                session._resume_readers -= 1
                            session._notify_diagnostics()
                    trace.feed_end_reason = "source_reopen_failed" if trace.source_reopen_state == "failed" else "source_exhausted"
                except asyncio.CancelledError:
                    trace.feed_end_reason = "cancelled_by_request_cleanup"
                    raise
                except (LiveError, ConnectionError, OSError, BrokenPipeError, ValueError) as err:
                    trace.feed_end_reason = f"source_or_mux_error:{type(err).__name__}"
                    trace.feed_error_category = classify_live_feed_error(err)
                finally:
                    if video_queue.full():
                        with contextlib.suppress(asyncio.QueueEmpty):
                            video_queue.get_nowait()
                    with contextlib.suppress(asyncio.QueueFull):
                        video_queue.put_nowait(None)
            writing = asyncio.create_task(writer())
            feeding = asyncio.create_task(feed())
            response = web.StreamResponse(headers={"Cache-Control": "no-store"})
            response.content_type = "video/mp4" if with_audio and not self.go2rtc_transport else "video/mp2t"

            async def send_http(chunk: bytes) -> None:
                """Bound the *write itself*: checking transport before write is insufficient."""
                trace.output_write_pending = True
                try:
                    await asyncio.wait_for(response.write(chunk), timeout=_HTTP_WRITE_TIMEOUT)
                except TimeoutError:
                    trace.close_reason = "http_write_timeout"
                    trace.stall_reason = "downstream_backpressure"
                    raise
                finally:
                    trace.output_write_pending = False
                now = asyncio.get_running_loop().time()
                trace.output_bytes += len(chunk)
                trace.last_output_at = now
                if trace.first_http_write_ms is None:
                    trace.first_http_write_ms = int((now - trace.started_at) * 1000)
                    # Seed first byte counter at zero so a later sample includes
                    # the entire first successful write in the rate window.
                    trace.output_samples.append((now, 0))
                if (not trace.output_samples or now - trace.output_samples[-1][0] >= 0.5):
                    trace.output_samples.append((now, trace.output_bytes))
                session.media_output_bytes += len(chunk)
                if not with_audio:
                    session.mpegts_byte_count += len(chunk)

            async def read_encoder_chunk(timeout: float) -> bytes:
                chunk = await asyncio.wait_for(proc.stdout.read(65536), timeout=timeout)
                if chunk:
                    if trace.output_probe is not None:
                        trace.output_probe.feed(chunk)
                    trace.ffmpeg_output_bytes += len(chunk)
                    trace.last_ffmpeg_output_at = asyncio.get_running_loop().time()
                return chunk

            try:
                try:
                    first_chunk = await read_encoder_chunk(12 if with_audio else 25)
                except TimeoutError:
                    if with_audio:
                        raise _AudioMuxStartupTimeout
                    session._set_status("stream_error", "ffmpeg_video_first_output_timeout")
                    raise web.HTTPServiceUnavailable
                if first_chunk:
                    trace.encoder_first_byte_ms = int((asyncio.get_running_loop().time() - trace.started_at) * 1000)
                if not first_chunk:
                    if with_audio:
                        raise _AudioMuxStartupTimeout
                    session._set_status("stream_error", "ffmpeg_no_output")
                    raise web.HTTPServiceUnavailable
                try:
                    await asyncio.wait_for(response.prepare(request), timeout=_HTTP_WRITE_TIMEOUT)
                except TimeoutError:
                    trace.close_reason = "http_prepare_timeout"
                    trace.stall_reason = "downstream_backpressure"
                    return response
                trace.phase = "streaming"
                trace.first_output_ms = int(
                    (asyncio.get_running_loop().time() - trace.started_at) * 1000
                )
                session._refresh_http_metrics()
                session._got_mpegts = True
                session._set_status("media_output_ready" if with_audio else "mpegts_output_ready")
                try:
                    await send_http(first_chunk)
                except TimeoutError:
                    return response
                while True:
                    transport = request.transport
                    if transport is None or transport.is_closing():
                        trace.close_reason = "client_disconnected"
                        break
                    try:
                        chunk = await read_encoder_chunk(2.0)
                    except TimeoutError:
                        now = asyncio.get_running_loop().time()
                        no_output_for = now - (trace.last_ffmpeg_output_at or trace.ffmpeg_start_at or now)
                        if trace.source_reopen_state == "opening":
                            continue  # bounded by _prime_reopened_av, not an encoder failure
                        # Escalate only when the input has been queued recently or
                        # the writer has a backlog. Cloud waking/idle is distinct.
                        pending_input = video_queue.qsize() > 0 or (
                            trace.last_input_at is not None and now - trace.last_input_at < 5)
                        if no_output_for >= _FFMPEG_OUTPUT_STALL_TIMEOUT and pending_input:
                            trace.stall_reason = "encoder_no_output_with_input"
                            trace.close_reason = "encoder_stalled"
                            break
                        if (no_output_for >= _FFMPEG_IDLE_INPUT_TIMEOUT and
                                (trace.last_input_at is None or now - trace.last_input_at >= _FFMPEG_IDLE_INPUT_TIMEOUT)):
                            trace.stall_reason = "cloud_input_idle"
                            trace.close_reason = "input_idle_timeout"
                            break
                        continue
                    if not chunk:
                        trace.close_reason = "ffmpeg_stdout_eof"
                        break
                    try:
                        await send_http(chunk)
                    except TimeoutError:
                        break
            except asyncio.CancelledError:
                # Capture state while FFmpeg and the response are STILL alive.
                # The outer view catches the same exception after cleanup.
                trace.cancel_context = _safe_cancel_context(request, session, trace)
                raise
            except (ConnectionError, RuntimeError) as err:
                if isinstance(err, ConnectionError):
                    trace.close_reason = "client_disconnected"
                else:
                    trace.close_reason = "output_runtime_error"
                if not session._got_mpegts:
                    session._set_status("stream_error", f"output:{type(err).__name__}")
            finally:
                trace.phase = "closing"
                cleanup_started = asyncio.get_running_loop().time()
                trace.close_started_at = cleanup_started
                feeding.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await feeding
                writing.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await writing
                # A stopped viewer should release its FFmpeg without forcing -9
                # on every normal close. Keep draining stdout while shutting
                # down: asyncio subprocess.wait() can deadlock when the child
                # is blocked on its full stdout pipe after the HTTP peer leaves.
                async def discard_stdout():
                    try:
                        while await proc.stdout.read(65536):
                            pass
                    except (OSError, ConnectionError):
                        pass

                draining = asyncio.create_task(discard_stdout())
                if proc.returncode is not None:
                    trace.ffmpeg_stop_method = "natural_exit"
                else:
                    if proc.stdin and not proc.stdin.is_closing():
                        proc.stdin.close()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=0.6)
                        trace.ffmpeg_stop_method = "stdin_eof"
                    except TimeoutError:
                        with contextlib.suppress(ProcessLookupError):
                            proc.terminate()
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=1.5)
                            trace.ffmpeg_stop_method = "terminated"
                        except TimeoutError:
                            with contextlib.suppress(ProcessLookupError):
                                proc.kill()
                            await asyncio.wait_for(proc.wait(), timeout=2.0)
                            trace.ffmpeg_stop_method = "killed_timeout"
                trace.ffmpeg_exit_ms = int((asyncio.get_running_loop().time() - cleanup_started) * 1000)
                try:
                    await asyncio.wait_for(draining, timeout=1.0)
                except TimeoutError:
                    draining.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await draining
                trace.ffmpeg_running = False
                trace.ffmpeg_return_code = proc.returncode
                session.ffmpeg_return_code = proc.returncode
                stats_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await stats_task
                trace.cleanup_ms = int((asyncio.get_running_loop().time() - cleanup_started) * 1000)
                session._refresh_http_metrics()
            return response
