"""Direct EZVIZ App-session VTM URL bootstrap for Chinese-region accounts.

The independent field order follows observed Android 7.6.1 live sessions in
cceloto/ha-ezviz-live (MIT), with no Open Platform credentials. Crucially, it
does not request a VTDU V2 auth-service token just to replace it afterwards.
This module does not modify the server-provided VTDU redirect or ECDH frames.
"""
from __future__ import annotations

import ipaddress
import secrets
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from .cn_vtm import CNVTMProfileError, prepare_cn_stream_url, _get_session_bound_stream_token
from .cn_quality import sanitized_quality_capabilities
from .cn_client import (safe_cloud_http_status, safe_cloud_http_error_kind,
                        get_cn_resources_with_http_500_probes)

_RESERVED = frozenset({"dev", "chn", "stream", "cln", "isp", "auth", "ssn", "tls", "rnd"})


def _server_host(vtm: dict) -> str:
    # Follow the Android pagelist implementation's preference for the VTM
    # domain. Its numeric externalIp is a fallback, not the default.
    host = vtm.get("domain") or vtm.get("externalIp") or vtm.get("internalIp")
    if not isinstance(host, str) or not host.strip():
        raise CNVTMProfileError("native_vtm_host_missing")
    host = host.strip()
    if any(ch in host for ch in "/?#@\\\r\n\t "):
        raise CNVTMProfileError("native_vtm_host_invalid")
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return host
    return f"[{address}]" if address.version == 6 else str(address)


def _biz_query(raw: str | None) -> str:
    if not raw:
        return ""
    if not isinstance(raw, str) or len(raw) > 4096:
        raise CNVTMProfileError("native_stream_biz_invalid")
    if "\r" in raw or "\n" in raw or "#" in raw:
        raise CNVTMProfileError("native_stream_biz_invalid")
    parsed = urlsplit(raw)
    query = parsed.query if parsed.scheme else raw.lstrip("?&")
    if not query:
        return ""
    values = parse_qsl(query, keep_blank_values=True)
    if len(values) > 32 or any(not key or key in _RESERVED for key, _ in values):
        raise CNVTMProfileError("native_stream_biz_conflict")
    return query  # Preserve vendor-supplied encoding exactly.


def build_native_stream_url(vtm: dict, serial: str, channel: int, stream_index: int,
                            token: str, biz: str | None, *, client_type: int = 3,
                            rnd: int | None = None) -> str:
    """Make the Android-observed ysproto URL; only validated inputs accepted."""
    if client_type not in (1, 3) or stream_index not in (1, 2) or not 1 <= channel <= 255:
        raise CNVTMProfileError("native_profile_incompatible")
    if not isinstance(serial, str) or not serial or any(not (s.isalnum() or s in "_-") for s in serial):
        raise CNVTMProfileError("native_serial_invalid")
    if not isinstance(token, str) or not token or len(token) > 8192 or any(ch.isspace() for ch in token):
        raise CNVTMProfileError("native_token_invalid")
    try:
        port = int(vtm.get("port"))
    except (TypeError, ValueError) as err:
        raise CNVTMProfileError("native_vtm_port_invalid") from err
    if port < 1 or port > 65535:
        raise CNVTMProfileError("native_vtm_port_invalid")
    host = _server_host(vtm)
    if rnd is None:
        rnd = secrets.randbelow(2**31)
    if not 0 <= rnd < 2**31:
        raise CNVTMProfileError("native_random_invalid")
    query = urlencode([
        ("dev", serial), ("chn", str(channel)), ("stream", str(stream_index)),
        ("cln", str(client_type)), ("isp", "0"), ("auth", "1"), ("ssn", token),
    ], quote_via=quote)
    vendor = _biz_query(biz)
    if vendor:
        query += "&" + vendor
    query += f"&tls=0&rnd={rnd}"
    return f"ysproto://{host}:{port}/live?{query}"



def resolve_stream_biz_url(pagelist: dict, resource: dict, *, serial: str,
                           channel: int) -> tuple[str | None, str]:
    """Read channel-specific streamBizUrl from the original CN cameraInfos.

    Some EZVIZ responses place streamBizUrl inside cameraInfos[], *not* the
    separate resources[] array. The CN adapter retains cameraInfos in CHANNEL;
    the earlier bootstrap ignored that field. Never borrow data from another
    device or a different channel. No user-provided guess/default is added.
    """
    resource_id = resource.get("resourceId")
    if not isinstance(resource_id, str) or not resource_id:
        raise CNVTMProfileError("native_camera_resource_invalid")

    native = resource.get("streamBizUrl")
    if native is not None and not isinstance(native, str):
        raise CNVTMProfileError("native_stream_biz_invalid")

    channel_map = pagelist.get("CHANNEL") or {}
    if not isinstance(channel_map, dict):
        raise CNVTMProfileError("native_camera_map_invalid")
    camera = channel_map.get(resource_id)
    camera_biz = None
    if isinstance(camera, dict):
        if (camera.get("cameraId") or camera.get("resourceId")) != resource_id:
            raise CNVTMProfileError("native_camera_resource_mismatch")
        camera_serial = camera.get("deviceSerial")
        if camera_serial is not None and str(camera_serial) != serial:
            raise CNVTMProfileError("native_camera_serial_mismatch")
        camera_channel = camera.get("channelNo")
        if camera_channel is not None and str(camera_channel) != str(channel):
            raise CNVTMProfileError("native_camera_channel_mismatch")
        camera_biz = camera.get("streamBizUrl")
        if camera_biz is not None and not isinstance(camera_biz, str):
            raise CNVTMProfileError("native_stream_biz_invalid")

    if native and camera_biz and native != camera_biz:
        raise CNVTMProfileError("native_stream_biz_conflict")
    if camera_biz:
        _biz_query(camera_biz)  # validate without exposing the content
        return camera_biz, "camera_infos"
    if native:
        _biz_query(native)
        return native, "resource_infos"
    return None, "not_provided"

def detect_image_encryption(pagelist: dict, resource: dict, *, serial: str) -> str:
    """Return on/off/unknown from the authenticated channel/STATUS metadata.

    Never infer encryption from whether a verification code is stored: the code
    can remain configured after a user switches encryption off in the App.
    """
    rid = resource.get("resourceId")
    candidates = [resource]
    channels = pagelist.get("CHANNEL")
    if isinstance(channels, dict) and isinstance(channels.get(rid), dict):
        candidates.append(channels[rid])
    status = pagelist.get("STATUS")
    if isinstance(status, dict):
        for key in (rid, serial):
            item = status.get(key)
            if isinstance(item, dict):
                candidates.append(item)
        # Some responses nest status by serial under 'devices'.
        devices = status.get("devices")
        if isinstance(devices, dict) and isinstance(devices.get(serial), dict):
            candidates.append(devices[serial])
        values = status.get("statusInfos")
        if isinstance(values, list):
            candidates.extend(x for x in values if isinstance(x, dict) and
                              (x.get("deviceSerial") == serial or x.get("resourceId") == rid))
    if isinstance(status, list):
        candidates.extend(x for x in status if isinstance(x, dict) and
                          x.get("deviceSerial") == serial)
    values = {str(item["isEncrypt"]).lower() for item in candidates
              if isinstance(item, dict) and item.get("isEncrypt") is not None}
    if values == {"1"} or values == {"true"}:
        return "on"
    if values == {"0"} or values == {"false"}:
        return "off"
    return "unknown"


def open_native_app_stream(client, serial, profile, *, timeout, socket_factory=None):
    """Use direct CN App tokens and a fully independent VTM/VTDU transport.

    pyezvizapi is still used for authenticated CN resource discovery, *not* for
    VTM stream framing, StreamInfoReq or media decryption.
    """
    from .cn_app_transport import CNAppWireStream
    if not (profile.metadata_source == "resource_vtm" and profile.token_source == "app_session"
            and profile.sdk_profile == "android_2026"
            and profile.client_type == (1 if profile.terminal_profile == "login_ios" else 3)):
        raise CNVTMProfileError("native_profile_requires_app_session")
    # Store only fixed phase labels and numeric status. The underlying library
    # may wrap requests.HTTPError, so record the root status *before* returning
    # control to the caller. Do not change vendor retries, session or endpoints.
    client._ezviz_bootstrap_step = "resource_pagelist"
    try:
        pagelist = get_cn_resources_with_http_500_probes(client, serial, profile.channel)
    except Exception as err:
        client._ezviz_bootstrap_http_status = safe_cloud_http_status(err)
        client._ezviz_bootstrap_error_kind = safe_cloud_http_error_kind(err)
        raise
    client._ezviz_bootstrap_step = "resource_metadata"
    resources, vtms = pagelist.get("resourceInfos"), pagelist.get("VTM")
    if not isinstance(resources, list) or not isinstance(vtms, dict):
        raise CNVTMProfileError("native_vtm_metadata_missing")
    candidates = [r for r in resources if isinstance(r, dict) and r.get("deviceSerial") == serial
                  and str(r.get("localIndex")) == str(profile.channel)
                  and r.get("resourceId") in vtms]
    if len(candidates) != 1:
        raise CNVTMProfileError("native_camera_channel_ambiguous")
    resource = candidates[0]
    vtm = vtms[resource["resourceId"]]
    if not isinstance(vtm, dict):
        raise CNVTMProfileError("native_vtm_node_missing")
    # In CN /v3/devices/resources, streamBizUrl is normally in cameraInfos,
    # normalized by the adapter as CHANNEL[resourceId], not in resources[].
    stream_biz, stream_biz_source = resolve_stream_biz_url(
        pagelist, resource, serial=serial, channel=profile.channel,
    )
    # Reuse this already-fetched resource payload. Absolutely no write endpoint.
    read_only_quality = sanitized_quality_capabilities(
        pagelist, resource, serial=serial, channel=profile.channel,
    )
    # Production playback follows the fresh device mapping. Explicit diagnostic
    # profiles still retain their caller-specified stream.
    from .cn_quality import mapped_stream
    from dataclasses import replace
    if getattr(client, "_ezviz_auto_quality_stream", False):
        if getattr(client, "_ezviz_prefer_max_quality", False):
            from .cn_quality_control import promote_highest_quality_in_place
            read_only_quality = promote_highest_quality_in_place(
                client, pagelist, resource,
                serial=serial, channel=profile.channel, snapshot=read_only_quality,
            )
        selected = mapped_stream(read_only_quality)
        if selected is not None:
            profile = replace(profile, stream_index=selected)
    client._ezviz_bootstrap_step = "session_token"
    token = _get_session_bound_stream_token(client, terminal_profile=profile.terminal_profile)
    client._ezviz_bootstrap_step = "native_url"
    url = build_native_stream_url(vtm, serial, profile.channel, profile.stream_index,
                                  token, stream_biz, client_type=profile.client_type)
    prepare_cn_stream_url(url, serial, profile)

    public = vtm.get("publicKey")
    key = None
    version = 0
    if isinstance(public, dict) and public.get("key"):
        import base64
        import binascii
        try:
            key = base64.b64decode(public["key"], validate=True)
            version = int(public.get("version", 0))
            if not 0 <= version <= 255:
                raise ValueError("invalid version")
        except (ValueError, binascii.Error, TypeError) as err:
            raise CNVTMProfileError("native_vtm_public_key_invalid") from err
    if profile.ecdh_mode == "ecdh_auto" and not key:
        raise CNVTMProfileError("native_vtm_public_key_missing")

    kwargs = {"timeout": timeout, "ecdh": profile.ecdh_mode == "ecdh_auto",
              "server_key": key, "key_version": version}
    if socket_factory is not None:
        kwargs["socket_factory"] = socket_factory
    transport = CNAppWireStream(url, **kwargs)
    transport.ezviz_image_encryption = detect_image_encryption(
        pagelist, resource, serial=serial)
    transport.ezviz_stream_biz_source = stream_biz_source
    transport.ezviz_stream_biz_present = bool(stream_biz)
    transport.ezviz_quality_snapshot = read_only_quality
    transport.ezviz_stream_index = profile.stream_index
    client._ezviz_bootstrap_step = "complete"
    return transport
