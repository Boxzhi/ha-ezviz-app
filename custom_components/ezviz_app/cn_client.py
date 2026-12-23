"""China (api.ys7.com) EZVIZ App auth + protocol adapter.

Uses the normal Home Assistant pyezvizapi dependency without modifying its
modules or Home Assistant's official EZVIZ configuration. Only login and CN
endpoint mapping differ. No Open Platform AppKey/AppSecret is requested.

API path mapping and response normalisation based on the publicly documented
CN work in liuzexier/pyEzvizApiCN (see README). Video processing is isolated
in stream.py (adapted from bvis/ezviz-cloud-hass, MIT).
"""
from __future__ import annotations

import hashlib
import inspect
import re
import time
from contextlib import contextmanager
from collections.abc import Mapping
from typing import Any

from aiohttp import ClientSession, ClientTimeout

CN_HOST = "api.ys7.com"
CN_LOGIN = f"https://{CN_HOST}/v3/users/login/v3"
CN_MFA = f"https://{CN_HOST}/v3/sms/nologin/checkcode"
RESOURCE_FILTER = (
    "DEFENCE_V2,WEIXIN,CLOUD,OFFLINE,CONNECTION,SWITCH,STATUS,STATUS_EXT,"
    "WIFI,NODISTURB_2,SHARE,FACE,P2P_V2,SECRET_KEY,TTS,DORMANCY,UN_REMIND,"
    "SHADOW_STATUS,SPECIAL_DEVICE,SWITCH_TYPE,DUAL_VIDEO,TRUSTEE_STATUS,"
    "PRODUCTS_INFO,FEATURE_INFO,STREAM_STATUS,MULTI_UPGRADE_EXT,SIM_CARD,"
    "IPC_NVR,VAS_SERVICE"
)
# Diagnostic-only, one-variable-at-a-time alternative for the CN resource GET.
# It is NOT globally applied to successful original requests.
LEAN_RESOURCE_FILTER = (
    "CONNECTION,STATUS,STATUS_EXT,P2P_V2,DUAL_VIDEO,"
    "FEATURE_INFO,STREAM_STATUS"
)
# Prevent a failing HA Stream from sending a burst of resource probes.
RESOURCE_PROBE_COOLDOWN_SECONDS = 600
RESOURCE_PROBE_SPACING_SECONDS = 1.5


def safe_cloud_http_status(error: BaseException) -> int | None:
    """Read only a numeric HTTP status from a bounded exception cause chain.

    pyezvizapi wraps requests.HTTPError in its own HTTPError and drops the
    response object. The chained requests exception normally retains the HTTP
    status, so this extractor does not need any credentials or response body.
    """
    current: BaseException | None = error
    visited: set[int] = set()
    while isinstance(current, BaseException) and len(visited) < 8:
        if id(current) in visited:
            break
        visited.add(id(current))
        response = getattr(current, "response", None)
        status = getattr(response, "status_code", None)
        if type(status) is int and 100 <= status <= 599:
            return status
        # Root causes take priority over implicitly chained contexts.
        current = current.__cause__ or current.__context__
    return None


def safe_cloud_http_error_kind(error: BaseException) -> str:
    """Return a fixed label; exception text may contain secrets."""
    status = safe_cloud_http_status(error)
    if status is not None:
        return "http_status"
    current: BaseException | None = error
    visited: set[int] = set()
    while isinstance(current, BaseException) and len(visited) < 8:
        if id(current) in visited:
            break
        visited.add(id(current))
        name = type(current).__name__.lower()
        if isinstance(current, ImportError):
            return "dependency_import_error"
        if "http" in name and "error" in name:
            return "http_error_without_status"
        if "timeout" in name:
            return "timeout"
        if "connection" in name or "connect" in name:
            return "connection_error"
        current = current.__cause__ or current.__context__
    return "other_error"


def _cloud_probe_session_flags(client) -> dict[str, bool]:
    """Passive snapshot only. Never reveal credentials or validate by logging in."""
    token = getattr(client, "_token", {})
    token = token if isinstance(token, Mapping) else {}
    headers = getattr(getattr(client, "_session", None), "headers", {})
    session_id = token.get("session_id")
    return {
        "saved_session_present": bool(session_id),
        "refresh_session_present": bool(token.get("rf_session_id")),
        "request_session_matches_saved": bool(
            session_id and str(headers.get("sessionId", "")) == str(session_id)
        ),
        "cn_host_selected": token.get("api_url") == CN_HOST,
    }


@contextmanager
def _temporary_ios_resource_headers(client):
    """Scope request-header experiment to ONE GET, reverting each changed key.

    Do not touch sessionId, any cookie, credentials, auth state or host.
    """
    headers = client._session.headers
    profile = _headers(str(getattr(client, "_token", {}).get("feature_code") or _feature_code()))
    keys = ("Accept", "Content-Type", "User-Agent", "appId", "clientNo",
            "clientType", "clientVersion", "featureCode", "ssid")
    sentinel = object()
    original = {key: headers.get(key, sentinel) for key in keys}
    try:
        for key in keys:
            headers[key] = profile[key]
        yield
    finally:
        for key, old in original.items():
            if old is sentinel:
                headers.pop(key, None)
            else:
                headers[key] = old


def _safe_cloud_business_code(payload) -> int | None:
    """Extract an integer vendor result code, never echo server text or data."""
    if not isinstance(payload, Mapping):
        return None
    meta = payload.get("meta")
    if not isinstance(meta, Mapping):
        return None
    value = meta.get("code")
    if type(value) is int:
        code = value
    elif isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 8:
        code = int(value)
    else:
        return None
    return code if 0 <= code <= 99999999 else None


def _direct_resource_probe(client, *, resource_filter: str) -> tuple[int, dict | None]:
    """Single read-only CN resource GET with NO pagelist auto-login branch.

    The vendor pagelist helper calls client.login() after *business-level*
    failures, even when the HTTP response is 200. Using _http_request with
    retry_401=False obtains the real HTTP status and the meta.code separately
    without silently changing any token, session headers or configuration.

    Use the same client session, URL, 50-item page, and CN request profile as
    the existing path. Only the caller's temporary header OR filter differs.
    No pagination/relogin, no response text in diagnostics.
    """
    url = f"https://{CN_HOST}/v3/devices/resources"
    params = {"groupId": -1, "limit": 50, "offset": 0, "filter": resource_filter}
    request = getattr(client, "_http_request", None)
    if callable(request):
        # Current pyezvizapi API: performs request budgeting, raises for HTTP
        # errors, with 401 -> login explicitly disabled.
        response = request("GET", url, params=params, retry_401=False, max_retries=0)
    else:
        # Compatibility path if an older API lacks the private helper.
        response = client._session.get(url, params=params, timeout=client._timeout)
        response.raise_for_status()
    status = getattr(response, "status_code", None)
    if type(status) is not int or not 200 <= status <= 299:
        # Never claim a successful HTTP status without seeing one.
        raise ValueError("resource_probe_http_status_unknown")
    try:
        payload = response.json()
    except (ValueError, TypeError):
        return status, None
    if not isinstance(payload, dict):
        return status, None
    return status, normalize_resources(payload)



def _complete_native_resource_metadata(payload, serial: str, channel: int) -> bool:
    """Only return fallback data to playback if it covers this exact camera."""
    if not isinstance(payload, dict):
        return False
    resources, vtms = payload.get("resourceInfos"), payload.get("VTM")
    if not isinstance(resources, list) or not isinstance(vtms, dict):
        return False
    return any(
        isinstance(item, Mapping)
        and item.get("deviceSerial") == serial
        and str(item.get("localIndex")) == str(channel)
        and isinstance(vtms.get(item.get("resourceId")), Mapping)
        for item in resources
    )


def get_cn_vtm_page_list(client) -> dict:
    """Same VTM pagelist contract in pyezvizapi 1.x and 2.x.

    Both release families use client._api_get_pagelist(page_filter="VTM",
    limit=50). Keep the CN client's existing endpoint normalization and
    avoid the removed pyezvizapi.cloud_stream module entirely.
    """
    return client._api_get_pagelist(page_filter="VTM", limit=50)


def get_cn_resources_with_http_500_probes(client, serial: str, channel: int) -> dict:
    """Preserve baseline. After HTTP 500 test at most two independent safe GETs.

    Unlike v0.3.19, comparison GETs do NOT call the vendor pagelist wrapper:
    it can automatically call login on an HTTP 200/business error. Each probe
    records both the actual HTTP status and numeric business code, and the
    iOS-header outcome does not prevent the independent lean-filter check
    (except explicit HTTP 429 rate limiting or cancellation).
    """
    client._ezviz_probe_results = []
    client._ezviz_probe_selected = "original"
    client._ezviz_probe_state = "not_needed"
    client._ezviz_probe_session_flags = _cloud_probe_session_flags(client)
    baseline_error = None
    try:
        return get_cn_vtm_page_list(client)
    except Exception as error:
        baseline_error = error

    status = safe_cloud_http_status(baseline_error)
    client._ezviz_probe_results.append({
        "variant": "original", "http_status": status, "business_code": None,
        "result": "http_error" if status is not None else "other_error",
    })
    if status != 500:
        client._ezviz_probe_state = "skipped_non500"
        raise baseline_error
    permit = getattr(client, "_ezviz_probe_permit", None)
    if not callable(permit) or not permit():
        client._ezviz_probe_state = "cooldown"
        raise baseline_error

    client._ezviz_probe_state = "testing"
    auth_evidence = 0
    # Limit to two additional GETs, with spacing and cancellation checks.
    for variant in ("ios_headers", "lean_filter"):
        time.sleep(RESOURCE_PROBE_SPACING_SECONDS)
        cancelled = getattr(client, "_ezviz_probe_cancelled", None)
        if callable(cancelled) and cancelled():
            client._ezviz_probe_state = "cancelled"
            raise baseline_error
        try:
            if variant == "ios_headers":
                with _temporary_ios_resource_headers(client):
                    http_status, result = _direct_resource_probe(
                        client, resource_filter=RESOURCE_FILTER)
            else:
                http_status, result = _direct_resource_probe(
                    client, resource_filter=LEAN_RESOURCE_FILTER)
        except Exception as probe_error:
            probe_status = safe_cloud_http_status(probe_error)
            client._ezviz_probe_results.append({
                "variant": variant, "http_status": probe_status,
                "business_code": None,
                "result": "http_error" if probe_status is not None else "transport_error",
            })
            if probe_status in (401, 403):
                auth_evidence += 1
            if probe_status == 429:
                client._ezviz_probe_state = "halted_rate_limit"
                raise baseline_error
            # An iOS-header auth denial is evidence but not proof; the lean
            # filter probe must still run independently with original headers.
            continue

        business_code = _safe_cloud_business_code(result)
        if business_code != 200:
            if business_code in (401, 403):
                auth_evidence += 1
            client._ezviz_probe_results.append({
                "variant": variant, "http_status": http_status,
                "business_code": business_code,
                "result": "business_error" if business_code is not None else "invalid_response",
            })
            continue

        valid = _complete_native_resource_metadata(result, serial, channel)
        client._ezviz_probe_results.append({
            "variant": variant, "http_status": http_status,
            "business_code": business_code,
            "result": "metadata_ok" if valid else "metadata_incomplete",
        })
        if valid:
            client._ezviz_probe_selected = variant
            client._ezviz_probe_state = "recovered"
            return result

    client._ezviz_probe_state = (
        "needs_auth_verification" if auth_evidence >= 2 else "failed"
    )
    raise baseline_error


class CNResourceVerificationError(Exception):
    """A fixed, credential-free reason for refusing to commit a new session."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def verify_fresh_cn_session(token: dict, serial: str, channel: int) -> None:
    """Validate newly logged-in credentials against the ORIGINAL CN resource API.

    This never calls pagelist/login retry, refreshes credentials, or changes
    an existing HA config entry. A 200 HTTP response alone is insufficient:
    require a business success and VTM metadata for the configured camera.
    The caller runs this synchronous requests-based function in an executor.
    """
    client = make_cn_client(token)
    try:
        try:
            _http, payload = _direct_resource_probe(
                client, resource_filter=RESOURCE_FILTER
            )
        except Exception as error:
            status = safe_cloud_http_status(error)
            if status in (401, 403):
                reason = "resource_unauthorized"
            elif status == 429:
                reason = "resource_rate_limited"
            elif status is not None and 500 <= status <= 599:
                reason = "resource_server_error"
            else:
                reason = "resource_unavailable"
            raise CNResourceVerificationError(reason) from None

        code = _safe_cloud_business_code(payload)
        if code in (401, 403):
            raise CNResourceVerificationError("resource_unauthorized")
        if code != 200:
            raise CNResourceVerificationError(
                "resource_rejected" if code is not None else "resource_invalid_response"
            )
        if not _complete_native_resource_metadata(payload, serial, channel):
            raise CNResourceVerificationError("resource_incomplete")
    finally:
        client.close_session()


class CNAuthError(Exception):
    def __init__(self, reason: str, *, code: int | None = None):
        self.reason = reason
        self.code = code
        super().__init__(reason)


def _feature_code() -> str:
    from pyezvizapi.constants import FEATURE_CODE
    return str(FEATURE_CODE)


def _headers(feature: str) -> dict[str, str]:
    # Uses the CN iOS API request shape observed by pyEzvizApiCN.
    return {
        "Accept": "*/*",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "VideoGo/7.7.3 (iPhone; iOS 26.5; Scale/3.00)",
        "appId": "ys7",
        "clientNo": "",
        "clientType": "1",
        "clientVersion": "",
        "featureCode": feature,
        "sessionId": "",
        "ssid": "",
    }


async def _request(session: ClientSession, url: str, form: dict, feature: str) -> dict:
    try:
        async with session.post(
            url, data=form, headers=_headers(feature),
            timeout=ClientTimeout(total=18), allow_redirects=False,
        ) as resp:
            if resp.status != 200:
                raise CNAuthError("connection_failed")
            # Never include payloads or headers in user-visible failures/logs.
            data = await resp.json(content_type=None)
    except CNAuthError:
        raise
    except Exception as err:
        raise CNAuthError("connection_failed") from err
    if not isinstance(data, dict) or not isinstance(data.get("meta"), dict):
        raise CNAuthError("unexpected_response")
    return data


async def cn_login(
    session: ClientSession, account: str, password: str,
    sms_code: str | None = None,
) -> dict:
    """Log in to CN account and return normalized token (no password retained).

    Returns a specific 'mfa_required' error only after the CN endpoint signals
    that verification is needed. One SMS request; never loops or bypasses MFA.
    """
    feature = _feature_code()
    if not password or not account:
        raise CNAuthError("missing_credentials")
    digest = hashlib.md5(password.encode("utf-8"), usedforsecurity=False).hexdigest()
    has_code = bool(sms_code)
    form = {
        "account": account,
        "password": digest,
        "featureCode": feature,
        "msgType": "1" if has_code else "0",
        "bizType": "TERMINAL_BIND" if has_code else "",
        "cuName": "SGFzc2lv",
    }
    if has_code:
        form["smsCode"] = sms_code
    result = await _request(session, CN_LOGIN, form, feature)
    try:
        code = int(result["meta"]["code"])
    except (ValueError, TypeError, KeyError) as err:
        raise CNAuthError("unexpected_response") from err
    if code == 6002:
        if has_code:
            raise CNAuthError("invalid_mfa", code=code)
        await cn_send_sms(session, account, feature)
        raise CNAuthError("mfa_required", code=code)
    errors = {
        1012: "invalid_mfa", 1013: "invalid_username",
        1014: "invalid_password", 1015: "account_locked", 1100: "wrong_region",
    }
    if code != 200:
        raise CNAuthError(errors.get(code, "login_rejected"), code=code)
    info = result.get("loginSession") or result.get("sessionInfo") or {}
    user = result.get("loginUser") or info
    if not isinstance(info, dict) or not isinstance(user, dict):
        raise CNAuthError("unexpected_response")
    sid, refresh = info.get("sessionId"), info.get("rfSessionId")
    if not sid or not refresh:
        raise CNAuthError("unexpected_response")
    area = result.get("loginArea") or {}
    api_host = str(area.get("apiDomain") or CN_HOST) if isinstance(area, dict) else CN_HOST
    # Only the configured China host is permitted for this experimental adapter.
    if api_host != CN_HOST:
        raise CNAuthError("wrong_region")
    return {
        "session_id": str(sid), "rf_session_id": str(refresh),
        "api_url": CN_HOST, "username": str(user.get("username") or user.get("userName") or account),
        "feature_code": feature,
    }


async def cn_send_sms(session: ClientSession, account: str, feature: str | None = None) -> None:
    res = await _request(session, CN_MFA, {"from": account, "bizType": "TERMINAL_BIND"}, feature or _feature_code())
    if str(res.get("meta", {}).get("code")) != "200":
        raise CNAuthError("mfa_send_failed")


def normalize_resources(payload: dict) -> dict:
    """Map CN 'resources' and cameraInfos to fields consumed by pyezvizapi."""
    if "resourceInfos" in payload or "resources" not in payload:
        return payload
    out = dict(payload)
    section_names = {
        "alarmNodisturbInfos": "NODISTURB", "cloudInfos": "CLOUD",
        "connectionInfos": "CONNECTION", "defenceScheduleInfos": "TIME_PLAN",
        "featureInfos": "FEATURE_INFO", "multiUpgradeExtInfos": "MULTI_UPGRADE_EXT",
        "p2pInfos": "P2P", "productInfos": "PRODUCTS_INFO",
        "secretKeyInfos": "KMS", "simCard": "SIM_CARD",
        "statusExtInfos": "STATUS_EXT", "statusInfos": "STATUS",
        "switchStatusInfos": "SWITCH", "ttsServers": "TTS", "ttsInfos": "TTS",
        "wifiInfos": "WIFI",
    }
    for source, dest in section_names.items():
        if source in payload and dest not in out:
            out[dest] = payload[source]
    out["resourceInfos"] = payload["resources"]
    vtms, channels, levels = {}, {}, {}
    for item in payload.get("cameraInfos") or []:
        if not isinstance(item, Mapping):
            continue
        rid = item.get("cameraId") or item.get("resourceId")
        if not isinstance(rid, str):
            continue
        if isinstance(item.get("vtmInfo"), Mapping):
            vtms[rid] = dict(item["vtmInfo"])
        channels[rid] = item
        if isinstance(item.get("videoQualityInfos"), list):
            levels[rid] = item["videoQualityInfos"]
    for k, value in (("VTM", vtms), ("CHANNEL", channels), ("VIDEO_QUALITY", levels)):
        if value and k not in out:
            out[k] = value
    return out


def make_cn_client(token: dict, *, timeout: float = 15, on_token_updated=None):
    """Build a per-playback app client with CN path adaptation only.

    ``on_token_updated`` receives credentials rotated by a vendor-side refresh
    so the account session manager can persist them (newer pyezvizapi only).
    """
    from pyezvizapi.client import EzvizClient

    class _CnClient(EzvizClient):
        def _request_json(self, method, path, *, params=None, data=None, json_body=None,
                          retry_401=True, max_retries=0):
            if path == "/v3/userdevices/v1/resources/pagelist":
                path = "/v3/devices/resources"
                params = dict(params or {})
                params["filter"] = getattr(self, "_ezviz_resource_filter_override", None) or RESOURCE_FILTER
            elif path.startswith("/v3/streaming/vtm/"):
                path = path.replace("/v3/streaming/vtm/", "/v3/streaming/query/relay/", 1)
            elif path == "/v3/userdevices/v1/devices/status":
                path = "/v3/devices/statusInfo"
            elif path == "/v3/cameras/ticketInfo":
                args = params or data or {}
                serial = str(args.get("deviceSerial") or "")
                channel = str(args.get("channelNo") or "1")
                if not serial.isalnum() or not channel.isdigit():
                    raise ValueError("Missing CN ticket device/channel")
                path = f"/v3/streaming/ticket/{serial}/{channel}"
            output = super()._request_json(
                method, path, params=params, data=data,
                json_body=json_body, retry_401=retry_401, max_retries=max_retries,
            )
            if path == "/v3/devices/resources" and isinstance(output, dict):
                return normalize_resources(output)
            return output

    # Only token-based construction; does not keep the user password in memory.
    kwargs = {"token": dict(token), "timeout": timeout}
    # Newer pyezvizapi validates installation identity at construction. Use
    # the same saved feature code as the CN login, never generate a new one
    # for a saved session. Older releases may lack the keyword.
    parameters = inspect.signature(EzvizClient.__init__).parameters
    if "feature_code" in parameters:
        kwargs["feature_code"] = str(token.get("feature_code") or _feature_code())
    if on_token_updated is not None and "on_token_updated" in parameters:
        kwargs["on_token_updated"] = on_token_updated
    client = _CnClient(**kwargs)
    # The session this client started with, to detect concurrent rotation.
    client._ezviz_session_id = str(token["session_id"])
    client._session.headers.update({
        "appId": "ys7", "clientType": "1", "featureCode": str(token.get("feature_code") or _feature_code()),
        "sessionId": str(token["session_id"]),
    })
    return client


def _metadata_text(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > 128 or any(ord(c) < 32 for c in value) or "://" in value:
        return None
    return value


def _metadata_image(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > 1024 or any(ord(c) < 32 for c in value):
        return None
    if value.startswith('//'):
        value = f"https:{value}"
    if not re.match(r'^https://', value, re.IGNORECASE):
        return None
    return value


def camera_metadata(result):
    """Extract allowlisted metadata from identity-matched resource/device records.

    Unknown vendor layouts are deliberately ignored; no raw response is stored.
    """
    if not isinstance(result, Mapping):
        return []
    result = normalize_resources(result)
    devices = {}
    for row in result.get("resourceInfos") or []:
        if not isinstance(row, Mapping):
            continue
        raw = row.get("deviceSerial")
        if not isinstance(raw, str) or not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", raw):
            continue
        serial = raw.upper()
        rid = row.get("resourceId")
        records = [row]
        for section in ("deviceInfos", "DEVICES", "deviceInfo", "PRODUCTS_INFO", "productInfos", "CHANNEL", "cameraInfos", "STATUS", "statusInfos"):
            items = result.get(section)
            if isinstance(items, Mapping):
                matches = [(str(k), v) for k, v in items.items() if str(k).upper() == serial or (rid and k == rid)]
            elif isinstance(items, list):
                matches = [(None, v) for v in items]
            else:
                continue
            for key, item in matches:
                if not isinstance(item, Mapping):
                    continue
                sid = item.get("deviceSerial") or item.get("serial")
                item_rid = item.get("cameraId") or item.get("resourceId")
                if sid and str(sid).upper() != serial:
                    continue
                if item_rid and rid and item_rid != rid:
                    continue
                if key is not None or (sid and str(sid).upper() == serial) or (rid and item_rid == rid):
                    records.append(item)
        out = devices.setdefault(serial, {"serial": serial})
        # CN deviceInfos uses deviceType (hardware model) and version (firmware).
        # A type code such as BasicVideo or a numeric category is not a model.
        model_candidates = []
        for item in records:
            for key in ("deviceType", "devType", "deviceModel", "model", "modelName"):
                value = _metadata_text(item.get(key))
                if not value or value.casefold() == serial.casefold() or value.casefold() in ("unknown", "app account", "basicvideo", "ipc", "camera") or value.isdigit():
                    continue
                sku = bool(re.fullmatch(r"(?:CS|DS)-[A-Za-z0-9][A-Za-z0-9._()+ -]{1,100}", value, re.I))
                if key in ("deviceType", "devType") and not sku:
                    continue
                model_candidates.append((int(sku), value.count("-") if sku else 0, value))
        if out.get("model"):
            value = out["model"]
            sku = bool(re.fullmatch(r"(?:CS|DS)-[A-Za-z0-9][A-Za-z0-9._()+ -]{1,100}", value, re.I))
            model_candidates.insert(0, (int(sku), value.count("-") if sku else 0, value))
        if model_candidates:
            out["model"] = max(model_candidates, key=lambda candidate: candidate[:2])[2]
        for field, keys in (("name", ("deviceName", "cameraName", "resourceName", "name")),
                            ("sw_version", ("firmwareVersion", "deviceVersion", "swVersion", "version")),
                            ("product_image", ("productPic", "productPicUrl", "devicePic", "devicePicUrl", "picUrl", "imageUrl", "imgUrl", "productImage", "productImageUrl", "image", "thumbnail"))):
            if out.get(field):
                continue
            for item in records:
                for key in keys:
                    value = _metadata_image(item.get(key)) if field == "product_image" else _metadata_text(item.get(key))
                    if field == "sw_version" and key == "version" and value and not re.match(r"^v?\d+(?:\.\d+)+\b", value, re.I):
                        continue
                    if value and (field == "product_image" or (value.casefold() != serial.casefold() and value not in ("App Account", "unknown", "Unknown"))):
                        out[field] = value
                        break
                if field in out:
                    break
    for serial, item in devices.items():
        item.setdefault("name", f"萤石摄像头 · {serial[-4:]}")
    return list(devices.values())


def list_cn_cameras(token: dict, on_token_updated=None) -> list[dict]:
    """Read existing resource interface; do not wake cameras or modify settings."""
    client = make_cn_client(token, on_token_updated=on_token_updated)
    try:
        from .cn_ptz import ptz_by_channel
        from .cn_talk import talk_by_channel
        payload = client._api_get_pagelist(page_filter="VTM", limit=50)
        rows = camera_metadata(payload)
        for row in rows:
            row["ptz_by_channel"] = ptz_by_channel(payload, row["serial"])
            row["talk_by_channel"] = talk_by_channel(payload, row["serial"])
        return rows
    finally:
        client.close_session()
