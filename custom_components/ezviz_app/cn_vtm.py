"""China EZVIZ VTM session bootstrap and stream-profile adapter.

Important: this module does NOT claim to implement a new proprietary handshake.
The only exchange supported by the upstream transport is StreamInfoReq/Rsp.
This version can choose VTM server data from the camera resource response or
from the per-camera relay refresh endpoint. It never guesses addresses.
A CN substream (stream=2) is an opt-in transport-compatibility experiment.

Never log full ysproto URLs: they include cloud stream access tokens.
"""
from __future__ import annotations

import inspect
import re
import secrets
from urllib.parse import quote
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlsplit


class CNVTMProfileError(Exception):
    """Non-sensitive message safe for logging and diagnostic sensors."""


@dataclass(frozen=True, slots=True)
class CNVTMProfile:
    client_type: int
    stream_index: int
    channel: int
    metadata_source: str = "relay_refresh"
    token_source: str = "auth_service"
    sdk_profile: str = "legacy"
    ecdh_mode: str = "plain"
    terminal_profile: str = "android"

    def __post_init__(self) -> None:
        if self.metadata_source not in ("relay_refresh", "resource_vtm"):
            raise CNVTMProfileError("invalid_metadata_source")
        if self.token_source not in ("auth_service", "app_session"):
            raise CNVTMProfileError("invalid_token_source")
        if self.sdk_profile not in ("legacy", "android_2026"):
            raise CNVTMProfileError("invalid_sdk_profile")
        if self.ecdh_mode not in ("plain", "ecdh_auto"):
            raise CNVTMProfileError("invalid_ecdh_mode")
        if self.terminal_profile not in ("android", "login_ios"):
            raise CNVTMProfileError("invalid_terminal_profile")
        if self.terminal_profile == "login_ios" and not (
            self.client_type == 1 and self.token_source == "app_session"
            and self.sdk_profile == "android_2026" and self.metadata_source == "resource_vtm"
        ):
            raise CNVTMProfileError("login_ios_requires_native_profile")
        if self.client_type not in (1, 3, 9):
            raise CNVTMProfileError("invalid_client_type")
        if self.stream_index not in (1, 2):
            raise CNVTMProfileError("invalid_stream_index")
        if not 1 <= self.channel <= 255:
            raise CNVTMProfileError("invalid_channel")


def prepare_cn_stream_url(url: str, serial: str, profile: CNVTMProfile) -> str:
    """Validate upstream bootstrap and select cloud main/sub stream.

    Only changes the known 'stream' field in an already built ysproto URL.
    The opaque query parameters (including tokens/signatures) remain byte-exact.
    """
    try:
        parsed = urlsplit(url)
        params = parse_qsl(parsed.query, keep_blank_values=True)
        keys = [key for key, _value in params]
        mapping = dict(params)
        if parsed.scheme != "ysproto" or not parsed.hostname or not parsed.port:
            raise CNVTMProfileError("invalid_vtm_endpoint")
        if parsed.path != "/live":
            raise CNVTMProfileError("unexpected_stream_path")
        if any(keys.count(key) != 1 for key in ("dev", "chn", "stream", "cln", "ssn", "auth")):
            raise CNVTMProfileError("invalid_stream_parameters")
        if mapping["dev"] != serial or mapping["chn"] != str(profile.channel):
            raise CNVTMProfileError("resource_channel_mismatch")
        if mapping["cln"] != str(profile.client_type):
            raise CNVTMProfileError("client_type_mismatch")
        if not mapping["ssn"] or mapping["auth"] != "1":
            raise CNVTMProfileError("missing_stream_authorization")
        if mapping["stream"] not in ("1", "2"):
            raise CNVTMProfileError("unsupported_stream_type")
        if profile.stream_index == int(mapping["stream"]):
            return url
        # Avoid decoding/re-encoding any opaque vendor query value; replace
        # exactly one known ASCII field, preserving the rest of the URL.
        result, count = re.subn(
            r"(?<=[?&])stream=(?:1|2)(?=&|$)",
            f"stream={profile.stream_index}",
            url,
        )
        if count != 1:
            raise CNVTMProfileError("stream_parameter_rewrite_failed")
        return result
    except CNVTMProfileError:
        raise
    except (TypeError, ValueError) as exc:
        raise CNVTMProfileError("invalid_vtm_endpoint") from exc




def _get_session_bound_stream_token(client, *, terminal_profile="android") -> str:
    """Request a live-view token bound to the signed-in EZVIZ App session.

    Based on the observed Android protocol in cceloto/ha-ezviz-live (MIT).
    One fresh token is obtained for each playback, never cached or logged.
    Nothing here bypasses MFA; a valid previously authenticated session is
    required. Refuse malformed responses and never put bodies in exceptions.
    """
    session_id = str(getattr(client, "_token", {}).get("session_id") or "")
    feature_code = str(getattr(client, "_token", {}).get("feature_code") or "")
    if not session_id or not feature_code:
        raise CNVTMProfileError("app_stream_session_missing")
    if terminal_profile not in ("android", "login_ios"):
        raise CNVTMProfileError("app_terminal_profile_invalid")
    android = terminal_profile == "android"
    client_type = "3" if android else "1"
    headers = {
        "featureCode": feature_code,
        "Content-Type": "application/x-www-form-urlencoded",
        "clientType": client_type,
        "clientVersion": "7.6.1.0824" if android else "",
        "netType": "WIFI",
        "customno": "1000001",
        "clientNo": "web_site" if android else "",
        "appId": "ys7",
        "language": "en_GB",
        "lang": "en",
        "User-Agent": ("okhttp/3.12.1" if android else
                       "VideoGo/7.7.3 (iPhone; iOS 26.5; Scale/3.00)"),
        "sessionId": session_id,
    }
    try:
        resp = client._session.post(
            "https://api.ys7.com/api/user/token/get",
            headers=headers,
            data={
                "count": "1", "sessionId": session_id,
                "featureCode": feature_code, "clientType": client_type,
            },
            timeout=15,
            allow_redirects=False,
        )
        if resp.status_code != 200:
            raise CNVTMProfileError("app_stream_token_http_error")
        data = resp.json()
    except CNVTMProfileError:
        raise
    except Exception as err:
        raise CNVTMProfileError("app_stream_token_request_failed") from err
    if not isinstance(data, dict):
        raise CNVTMProfileError("app_stream_token_invalid_response")
    code = data.get("meta", {}).get("code") if isinstance(data.get("meta"), dict) else None
    if code is not None and str(code) != "200":
        raise CNVTMProfileError("app_stream_token_denied")
    result_code = data.get("resultCode")
    if result_code is not None and str(result_code) != "0":
        raise CNVTMProfileError("app_stream_token_denied")
    tokens = data.get("tokenArray")
    if not isinstance(tokens, list) or not tokens or not isinstance(tokens[0], str) or not tokens[0]:
        raise CNVTMProfileError("app_stream_token_missing")
    token = tokens[0]
    if len(token) > 8192 or any(c.isspace() for c in token):
        raise CNVTMProfileError("app_stream_token_malformed")
    return token


def _substitute_url_field(url: str, field_name: str, value: str) -> str:
    """Replace precisely one query field without rewriting opaque vendor fields."""
    pattern = rf"(?<=[?&]){re.escape(field_name)}=[^&#]*(?=&|$)"
    candidate, count = re.subn(pattern, lambda _: f"{field_name}={quote(value, safe='')}", url)
    if count != 1:
        raise CNVTMProfileError("missing_required_stream_parameter")
    return candidate


def _apply_app_stream_profile(url: str, client, profile: CNVTMProfile) -> str:
    """Apply the user-selected independently testable auth/SDK profiles."""
    if profile.token_source == "app_session":
        token = _get_session_bound_stream_token(client)
        url = _substitute_url_field(url, "ssn", token)
    if profile.sdk_profile == "android_2026":
        # Exact Android-style URL fields observed in an independent camera
        # capture. This profile is opt-in, preserving the old implementation.
        url = _substitute_url_field(url, "cln", "3")
        # No need to overwrite opaque streamBizUrl fields or a vendor signature.
        parsed = urlsplit(url)
        names = {key for key, _ in parse_qsl(parsed.query, keep_blank_values=True)}
        if "tls" not in names:
            url += "&tls=0"
        if "rnd" not in names:
            url += "&rnd=" + str(secrets.randbelow(2**31))
    return url

def open_cn_vtm_stream(client, serial: str, profile: CNVTMProfile, *, timeout: float,
                       socket_factory=None):
    """Bootstrap from authenticated CN metadata; return an unstarted VTM client.

    Keep upstream redirect and verified StreamInfoReq/Rsp behavior. No invented
    VTDU commands are sent. The new profile changes only stream selection.
    """
    # Android App native URL: avoid the unrelated authorization-service token
    # and reproduce the observed client URL field ordering and resource binding.
    if (profile.token_source == "app_session" and profile.sdk_profile == "android_2026"
            and profile.metadata_source == "resource_vtm" and profile.client_type in (1, 3)):
        if profile.terminal_profile == "android" and profile.client_type != 3:
            raise CNVTMProfileError("native_android_client_type_mismatch")
        from .cn_native_url import open_native_app_stream
        return open_native_app_stream(
            client, serial, profile, timeout=timeout, socket_factory=socket_factory
        )

    from pyezvizapi import open_cloud_stream

    kwargs = {"client_type": profile.client_type, "timeout": timeout}
    signature = inspect.signature(open_cloud_stream)
    # China resource discovery provides cameraInfos[].vtmInfo. The upstream
    # default instead refreshes from /v3/streaming/query/relay/<serial>/<channel>.
    # Both are genuine server-provided node candidates; this option lets us
    # isolate a potentially incorrect relay refresh without inventing wire data.
    if "refresh_vtm" in signature.parameters:
        kwargs["refresh_vtm"] = profile.metadata_source == "relay_refresh"
    elif profile.metadata_source == "resource_vtm":
        raise CNVTMProfileError("resource_metadata_not_supported_by_dependency")
    if "channel" in signature.parameters:
        kwargs["channel"] = profile.channel
    elif profile.channel != 1:
        raise CNVTMProfileError("channel_not_supported_by_dependency")
    if socket_factory is not None:
        if "socket_factory" not in signature.parameters:
            raise CNVTMProfileError("socket_factory_not_supported")
        kwargs["socket_factory"] = socket_factory
    stream = open_cloud_stream(client, serial, **kwargs)
    try:
        current = getattr(stream, "stream_url")
        adapted = prepare_cn_stream_url(current, serial, profile)
        adapted = _apply_app_stream_profile(adapted, client, profile)
        # Check the final URL again after token and SDK substitutions.
        normalized_profile = CNVTMProfile(
            client_type=profile.client_type,
            stream_index=profile.stream_index,
            channel=profile.channel,
            metadata_source=profile.metadata_source,
        )
        prepare_cn_stream_url(adapted, serial, normalized_profile)
        if profile.sdk_profile == "android_2026":
            stream.client_version = "v3.10.1.20260710"
            # Android SDK supplies this in the StreamInfoReq protobuf field 8.
            if hasattr(stream, "stream_info_timeout"):
                stream.stream_info_timeout = 10
        if adapted != current:
            stream.stream_url = adapted
        return stream
    except Exception:
        try:
            stream.close()
        except Exception:
            pass
        raise


# --- VTDU redirect authorization compatibility ---
# A real-camera independent trace (cceloto/ha-ezviz-live/docs/protocol.md)
# shows that the VTM returns 5302 with a VTDU URL and a stream key, and the
# VTDU returns 6001 to a request carrying auth=0.  The authenticated input URL
# already has auth=1, but the *server-supplied redirect URL* was previously
# used unchanged by the upstream start() implementation.  Preserve every opaque
# query field while normalizing only this documented VTDU authorization field.


def normalize_vtdu_redirect(url: str) -> tuple[str, str, bool]:
    """Ensure a VTM-issued VTDU URL requests authorized media (auth=1).

    Returns (new_url, original_auth_label, changed). No URL is logged or exposed
    as a diagnostic attribute; it contains a bearer token and stream key.
    """
    try:
        parsed = urlsplit(url)
        if parsed.scheme != "ysproto" or not parsed.hostname or not parsed.port:
            raise CNVTMProfileError("invalid_vtdu_redirect_url")
        if parsed.path != "/live":
            raise CNVTMProfileError("invalid_vtdu_redirect_path")
        query = parse_qsl(parsed.query, keep_blank_values=True)
        values = [val for key, val in query if key == "auth"]
        if len(values) > 1:
            raise CNVTMProfileError("duplicate_vtdu_auth")
        original = values[0] if values else "missing"
        if original == "1":
            return url, "1", False
        if original not in ("missing", "0", "2"):
            raise CNVTMProfileError("unsupported_vtdu_auth_value")
        if original == "missing":
            # Do not rewrite the opaque query values or signed tokens.
            joiner = "&" if parsed.query else "?"
            return url + joiner + "auth=1", "missing", True
        new_url, matches = re.subn(r"(?<=[?&])auth=(?:0|2)(?=&|$)", "auth=1", url)
        if matches != 1:
            raise CNVTMProfileError("vtdu_auth_rewrite_failed")
        return new_url, original, True
    except CNVTMProfileError:
        raise
    except (TypeError, ValueError) as err:
        raise CNVTMProfileError("invalid_vtdu_redirect_url") from err


def start_cn_vtm_stream(stream, *, on_response=None, max_control_packets=20, max_redirects=3):
    """Start an upstream VTM client with a guarded VTDU redirect.

    The wire protocol is unchanged: StreamInfoReq -> StreamInfoRsp -> optional
    redirect -> StreamInfoReq -> StreamInfoRsp. Only a redirected auth=0/2 (or
    missing auth) is normalized to auth=1. The original library's media reader,
    keepalives and framing logic remain untouched.
    """
    # The complete App-account path uses our own VTM/VTDU implementation.
    # Legacy paths remain for comparison, but native mode is the preferred
    # test path and never calls pyezvizapi.VtmStreamClient.start().
    if getattr(stream, "ezviz_native_transport", False):
        return stream.start(on_response=on_response, max_redirects=max_redirects)
    try:
        try:
            from pyezvizapi import (
                VtmMessageCode, build_stream_info_request, parse_stream_info_response,
            )
        except ImportError:
            from pyezvizapi.stream import (
                VtmMessageCode, build_stream_info_request, parse_stream_info_response,
            )
    except ImportError as err:
        raise CNVTMProfileError("vtm_handshake_api_unavailable") from err
    redirects = 0
    redirect_key = None
    while True:
        stream.connect()
        params = {"vtm_stream_key": redirect_key, "client_version": stream.client_version}
        signature = inspect.signature(build_stream_info_request)
        if "stream_info_timeout" in signature.parameters:
            params["stream_info_timeout"] = getattr(stream, "stream_info_timeout", None)
        request = build_stream_info_request(stream.stream_url, **params)
        stream.send_packet(request)
        for _ in range(max_control_packets):
            packet = stream.read_packet()
            if packet.message_code != VtmMessageCode.STREAMINFO_RSP:
                continue
            info = parse_stream_info_response(packet.body)
            stream.stream_info = info
            result = info.result
            if callable(on_response):
                on_response(result=result, hop=redirects)
            if result and info.streamurl and info.vtmstreamkey and redirects < max_redirects:
                # Vendor provides the new endpoint; never invent IPs, ports or
                # stream tickets. Normalize only the auth field in that URL.
                url, previous_auth, corrected = normalize_vtdu_redirect(info.streamurl)
                if callable(on_response):
                    on_response(result=result, hop=redirects, redirect_auth=previous_auth,
                                redirect_auth_corrected=corrected)
                stream.close()
                stream.stream_url = url
                redirect_key = info.vtmstreamkey
                redirects += 1
                break
            return info
        else:
            raise CNVTMProfileError("vtm_no_streaminfo_response")
