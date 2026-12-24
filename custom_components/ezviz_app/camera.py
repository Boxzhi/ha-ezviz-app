"""Native HA live camera entity with optional RTP AAC-hbr / G.711 audio."""
from __future__ import annotations

from homeassistant.components.camera import Camera as HACamera
from homeassistant.components.camera.const import CameraEntityFeature
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.core import callback
from .const import INTEGRATION_VERSION, DOMAIN,CONF_SERIAL,CONF_CHANNEL

PARALLEL_UPDATES = 0


async def async_setup_entry(hass,entry,async_add_entities):
    async_add_entities([EzvizAppCamera(session.entry, session) for session in hass.data[DOMAIN].values() if session.entry.account_entry_id == entry.entry_id])


class EzvizAppCamera(HACamera):
    _attr_supported_features=CameraEntityFeature.STREAM
    _attr_should_poll=False
    _attr_has_entity_name=True
    _attr_name="实时画面"

    def __init__(self,entry,session):
        super().__init__()
        self.entry=entry
        self.session=session
        self.session.camera_entity = self
        serial=entry.data[CONF_SERIAL]
        channel=entry.data[CONF_CHANNEL]
        self._attr_unique_id=f"{serial}_{channel}_live"
        self._attr_device_info=DeviceInfo(
            identifiers={(DOMAIN,f"{serial}_{channel}")},
            name=entry.title,
            manufacturer="EZVIZ",
            **{k: entry.data[k] for k in ("model", "sw_version") if entry.data.get(k)},
            serial_number=serial,
        )

    @property
    def extra_state_attributes(self):
        # Non-secret video bootstrap diagnostics; share these attributes, never
        # full HA error traces or request headers with authentication values.
        return {
            "ezviz_app_integration_version": INTEGRATION_VERSION,
            "ezviz_app_device_serial": self.entry.data[CONF_SERIAL],
            "ezviz_app_device_name": self.entry.title,
            "ezviz_app_device_model": self.entry.data.get("model"),
            "ezviz_app_product_image": self.entry.data.get("product_image"),
            "ezviz_app_device_channel": int(self.entry.data[CONF_CHANNEL]),
            "ezviz_app_ptz_directions": list(self.entry.data.get("ptz_directions", [])),
            "ezviz_app_talk_supported": bool(self.entry.data.get("talk_supported", False)),
            "ezviz_app_talk_mode": str(self.entry.data.get("talk_mode", "none")),
            "ezviz_app_talk_state": getattr(getattr(self.session, "talk", None), "state", "idle"),
            "ezviz_app_talk_codec": getattr(getattr(self.session, "talk", None), "active_codec", "none"),
            "ezviz_app_talk_error": getattr(getattr(self.session, "talk", None), "last_error", "none"),
            "ezviz_app_video_stage": self.session.stage,
            "ezviz_app_video_error": self.session.error_code or "none",
            "ezviz_app_cloud_bootstrap_step": self.session.cloud_bootstrap_step,
            "ezviz_app_cloud_http_status": self.session.cloud_http_status,
            "ezviz_app_cloud_http_error_kind": self.session.cloud_http_error_kind,
            "ezviz_app_cloud_probe_state": self.session.cloud_probe_state,
            "ezviz_app_cloud_probe_selected": self.session.cloud_probe_selected,
            "ezviz_app_cloud_probe_results": list(self.session.cloud_probe_results),
            "ezviz_app_last_cloud_probe_results": list(self.session.last_cloud_probe_results),
            "ezviz_app_cloud_session_check": dict(self.session.cloud_session_flags),
            "ezviz_app_auth_refresh_state": self.session.auth_refresh_state,
            "ezviz_app_received_keyframe": self.session._got_video,
            "ezviz_app_mpegts_output": self.session._got_mpegts,
            "ezviz_app_image_encrypted": self.session.video_image_encryption,
            "ezviz_app_rtp_decrypt_active": self.session.rtp_decrypt_active,
            "ezviz_app_rtp_decrypted_nals": self.session.rtp_decrypted_nals,
            "ezviz_app_output_codec": self.session.output_codec,
            "ezviz_app_configured_video_mode": self.entry.options.get("video_output_mode", "h264_compatible"),
            "ezviz_app_configured_audio_mode": self.entry.options.get("audio_delivery_mode", "auto"),
            "ezviz_app_quality_revision": self.session.quality_revision,
            "ezviz_app_configured_stream_index": self.entry.options.get("stream_index", 1),
            "ezviz_app_camera_quality_state": self.session.cloud_quality_snapshot["state"],
            "ezviz_app_camera_quality_source": self.session.cloud_quality_snapshot["source"],
            "ezviz_app_camera_current_video_level": self.session.cloud_quality_snapshot["current_video_level"],
            "ezviz_app_camera_quality_options": [dict(x) for x in self.session.cloud_quality_snapshot["quality_options"]],
            "ezviz_app_camera_quality_observed_at_utc": self.session.cloud_quality_snapshot.get("observed_at_utc"),
            "ezviz_app_camera_quality_read_only": False,
            "ezviz_app_camera_quality_switch_control": "app_session",
            "ezviz_app_output_mode": self.session.output_mode,
            "ezviz_app_output_max_width": self.session.output_max_width,
            "ezviz_app_output_fps_cap": self.session.output_fps_cap,
            "ezviz_app_output_bitrate_kbps": self.session.output_bitrate_kbps,
            "ezviz_app_ffmpeg_encoding_speed": self.session.ffmpeg_encoding_speed,
            "ezviz_app_ffmpeg_frames": self.session.ffmpeg_decoded_frames,
            "ezviz_app_ffmpeg_return_code": self.session.ffmpeg_return_code,
            "ezviz_app_audio_codec": self.session.audio_codec,
            "ezviz_app_audio_payload_type": self.session.audio_payload_type,
            "ezviz_app_audio_sample_rate": self.session.audio_sample_rate,
            "ezviz_app_audio_channels": self.session.audio_channels,
            "ezviz_app_audio_rtp_packets": self.session.audio_rtp_packets,
            "ezviz_app_audio_access_units": self.session.audio_access_units,
            "ezviz_app_audio_adts_bytes": self.session.audio_adts_bytes,
            "ezviz_app_audio_invalid_packets": self.session.audio_invalid_packets,
            "ezviz_app_audio_output_enabled": self.session.audio_output_enabled,
            "ezviz_app_audio_output_bytes": self.session.audio_output_bytes,
            "ezviz_app_audio_queue_drops": self.session.audio_queue_drops,
            "ezviz_app_audio_input_ended": self.session.audio_input_ended,
            "ezviz_app_audio_input_end_reason": self.session.audio_input_end_reason,
            "ezviz_app_audio_delivery_mode": self.session.audio_delivery_mode,
            "ezviz_app_audio_decode_probe": self.session.audio_decode_probe,
            "ezviz_app_audio_decode_probe_units": self.session.audio_decode_probe_units,
            "ezviz_app_audio_probe_mono": self.session.audio_probe_mono,
            "ezviz_app_audio_probe_stereo": self.session.audio_probe_stereo,
            "ezviz_app_audio_probe_error_category": self.session.audio_probe_error_category,
            "ezviz_app_audio_probe_queue_wait_ms": self.session.audio_probe_queue_wait_ms,
            "ezviz_app_audio_probe_retry_count": self.session.audio_probe_retry_count,
            "ezviz_app_audio_probe_elapsed_ms": self.session.audio_probe_elapsed_ms,
            "ezviz_app_audio_probe_attempt_history": list(self.session.audio_probe_attempt_history),
            "ezviz_app_audio_verified_channels": self.session.audio_verified_channels,
            "ezviz_app_audio_crypto_probe_mode": self.session.audio_crypto_probe_mode,
            "ezviz_app_audio_decrypt_active": self.session.audio_decrypt_active,
            "ezviz_app_audio_decrypted_aus": self.session.audio_decrypted_aus,
            "ezviz_app_audio_probe_encrypted_mono": self.session.audio_probe_encrypted_mono,
            "ezviz_app_audio_probe_encrypted_stereo": self.session.audio_probe_encrypted_stereo,
            "ezviz_app_av_input_timeline": self.session.av_input_timeline,
            "ezviz_app_av_video_pes": self.session.av_video_pes,
            "ezviz_app_av_audio_pes": self.session.av_audio_pes,
            "ezviz_app_output_container": self.session.output_container,
            "ezviz_app_media_output_bytes": self.session.media_output_bytes,
            "ezviz_app_audio_auto_fallback": self.session.audio_auto_fallback,
            "ezviz_app_audio_auto_fallback_reason": self.session.audio_auto_fallback_reason,
            "ezviz_app_active_http_views": self.session.active_http_views,
            "ezviz_app_peak_http_views": self.session.peak_http_views,
            "ezviz_app_http_total_requests": self.session.total_http_requests,
            "ezviz_app_stream_source_calls": self.session.stream_source_calls,
            "ezviz_app_stream_source_recent": list(self.session.stream_source_recent),
            "ezviz_app_http_last_cancel_context": self.session.last_http_cancel_context,
            "ezviz_app_active_ffmpeg_processes": self.session.active_ffmpeg_processes,
            "ezviz_app_peak_ffmpeg_processes": self.session.peak_ffmpeg_processes,
            "ezviz_app_http_active_details": self.session.http_active_diagnostics(),
            "ezviz_app_http_recent_details": list(self.session.recent_http_views),
            "ezviz_app_http_last_close_reason": self.session.last_http_close_reason,
            "ezviz_app_ffmpeg_last_stop_method": self.session.last_ffmpeg_stop_method,
            "ezviz_app_http_single_view_bytes": self.session.http_single_view_bytes,
            "ezviz_app_http_single_view_first_output_ms": self.session.http_single_view_first_output_ms,
            "ezviz_app_http_single_view_rate_kib_s": self.session.http_single_view_rate_kib_s,
            "ezviz_app_http_last_close_at_utc": self.session.last_http_closed_at_utc,
            "ezviz_app_http_last_cleanup_ms": self.session.last_http_cleanup_ms,
            "ezviz_app_ffmpeg_output_fps": self.session.ffmpeg_current_fps,
            "ezviz_app_ffmpeg_recent_fps": self.session.ffmpeg_recent_fps,
            "ezviz_app_http_output_stalled": sum(v.stall_reason != "none" for v in self.session.http_views.values()),
            "ezviz_app_ffmpeg_stderr_category": self.session.ffmpeg_stderr_category,
            "ezviz_app_video_queue_highwater": self.session.audio_video_queue_highwater,
            "ezviz_app_rtp_other_payload_types": dict(self.session.media_other_rtp_types),
            "ezviz_app_media_transport": self.session.media_transport,
            "ezviz_app_media_codec": self.session.media_codec,
            "ezviz_app_source_video_codec": self.session.media_codec,
            "ezviz_app_source_video_width": self.session.source_video_width,
            "ezviz_app_source_video_height": self.session.source_video_height,
            "ezviz_app_source_video_fps": self.session.source_video_fps,
            "ezviz_app_source_video_bitrate_kbps": self.session.source_video_bitrate_kbps,
            "ezviz_app_media_ffmpeg_format": self.session.media_ffmpeg_format,
            "ezviz_app_rtp_video_packets": self.session.media_rtp_packets,
            "ezviz_app_rtp_dropped": self.session.media_rtp_dropped,
            "ezviz_app_rtp_drop_reasons": dict(self.session.media_rtp_drop_reasons),
            "ezviz_app_rtp_other_packets": self.session.media_rtp_other,
            "ezviz_app_rtp_video_payload_type": self.session.media_rtp_video_pt,
            "ezviz_app_ps_pack_start_codes": self.session.media_ps_start_codes,
            "ezviz_app_psm_start_codes": self.session.media_psm_start_codes,
            "ezviz_app_raw_chunks": self.session.raw_chunk_count,
            "ezviz_app_raw_bytes": self.session.raw_byte_count,
            "ezviz_app_mpegps_packs": self.session.mpegps_pack_count,
            "ezviz_app_mpegts_bytes": self.session.mpegts_byte_count,
            "ezviz_app_vtm_client_type": self.session.vtm_client_type,
            "ezviz_app_vtm_stream_index": self.session.vtm_stream_index,
            "ezviz_app_vtm_tcp_connected": bool(self.session.vtm_tcp_connected),
            "ezviz_app_vtm_response_received": bool(self.session.vtm_response_received),
            "ezviz_app_vtm_request_sent": bool(self.session.vtm_request_sent),
            "ezviz_app_vtm_response_bytes_received": self.session.vtm_response_bytes_received,
            "ezviz_app_video_code_configured": bool(
                self.entry.options.get("verify_code", self.entry.data.get("verify_code"))
            ),
        }

    @callback
    def _status_updated(self):
        self.async_write_ha_state()
        if self.session.stage == "stream_error" and (
            self.session.cloud_http_status in (401, 403)
            or self.session.cloud_probe_state == "needs_auth_verification"
        ) and self.session.auth_refresh_state in ("rejected", "unmanaged"):
            # Reauthenticate only after the cloud rejected a session refresh.
            account = self.entry.account_entry
            pending = self.hass.data.setdefault(DOMAIN + "_reauth_pending", set())
            if account.entry_id not in pending:
                pending.add(account.entry_id)
                try:
                    account.async_start_reauth(self.hass)
                except Exception:
                    pending.discard(account.entry_id)

    async def async_camera_image(self,width=None,height=None):
        # Never wake the battery camera for a dashboard thumbnail.
        return None

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.session.on_no_video=self._stop_worker
        self.session.on_status=self._status_updated

    async def async_will_remove_from_hass(self):
        self.session.camera_entity = None
        self.session.on_no_video=None
        self.session.on_status=None
        await super().async_will_remove_from_hass()

    @callback
    def _stop_worker(self):
        # Stop HA stream worker's automatic retry if camera refused to wake.
        if self.stream is not None:
            self.hass.async_create_task(self.stream.stop())

    async def stream_source(self):
        # Diagnostics only: retain the same stable URL so HA stream reuse is unchanged.
        self.session.note_stream_source()
        api=self.hass.config.api
        scheme="https" if api is not None and api.use_ssl else "http"
        port=api.port if api is not None else 8123
        return (
            f"{scheme}://127.0.0.1:{port}/api/{DOMAIN}/live/"
            f"{self.entry.entry_id}?auth={self.session.capability}"
        )
