"""EZVIZ App production configuration."""
DOMAIN = "ezviz_app"
INTEGRATION_VERSION = "1.4.9"
NATIVE_PROFILE = {
    "stream_client_type": 1, "stream_index": 1,
    "vtm_metadata_source": "resource_vtm", "vtm_token_source": "app_session",
    "vtm_sdk_profile": "android_2026", "vtm_ecdh_mode": "ecdh_auto",
    "vtm_terminal_profile": "login_ios", "rtp_video_crypto": "auto",
    "video_output_mode": "h264_balanced", "audio_delivery_mode": "auto",
}
CONF_SERIAL = "serial"
CONF_CHANNEL = "channel"
CONF_VERIFY_CODE = "verify_code"
STREAM_LINGER_SECONDS = 3
STREAM_COOLDOWN_SECONDS = 30
STREAM_WAKE_TIMEOUT = 20.0
STREAM_IDLE_TIMEOUT = 15.0
