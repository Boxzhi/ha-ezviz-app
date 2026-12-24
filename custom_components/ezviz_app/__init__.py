"""EZVIZ App: one account, independent per-camera media sessions."""
from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path
from types import SimpleNamespace

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.config_entries import ConfigEntryNotReady
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.auth.permissions.const import POLICY_READ, POLICY_CONTROL
from homeassistant.helpers import entity_registry as er, device_registry as dr

from .const import DOMAIN, INTEGRATION_VERSION, NATIVE_PROFILE
from .stream import CameraSession, EzvizAppLiveView
from .go2rtc import Go2rtcBridge, BridgeError
from .cn_client import list_cn_cameras
from .cn_ptz import PtzController, send_ptz
from .cn_talk import MAX_PCM_CHUNK_BYTES, TalkController
from .cn_quality_control import quality_transaction
from .cn_quality import mapped_stream
from .session_manager import AccountSession

_LOGGER = logging.getLogger(__name__)
CARD_URL = f"/{DOMAIN}/static/ezviz-camera-card.js"
BRIDGE_KEY = DOMAIN + "_bridge"
ACCOUNTS_KEY = DOMAIN + "_accounts"


def _credentials(runtime):
    """Freshest saved session plus the persistence callback for this camera."""
    account = getattr(runtime, "account_session", None)
    if account is not None:
        return account.token(), account.token_updated
    return runtime.account_entry.data["token"], None


def _sessions(hass, entry):
    return [session for session in hass.data[DOMAIN].values()
            if session.entry.account_entry_id == entry.entry_id]


@websocket_api.websocket_command({
    vol.Required("type"): "ezviz_app/prepare_playback",
    vol.Required("entity_id"): str,
    vol.Required("mode"): vol.In(("webrtc", "mse", "hls")),
    vol.Required("hevc"): bool,
    vol.Required("viewer"): str,
    vol.Optional("refresh_audio", default=False): bool,
})
@websocket_api.async_response
async def _prepare_playback(hass, connection, msg):
    entity_id = msg["entity_id"]
    if not connection.user.permissions.check_entity(entity_id, POLICY_READ):
        connection.send_error(msg["id"], "unauthorized", "Camera access denied")
        return
    session = next((s for s in hass.data[DOMAIN].values()
                    if getattr(getattr(s, "camera_entity", None), "entity_id", None) == entity_id), None)
    if session is None:
        connection.send_error(msg["id"], "not_found", "Camera unavailable")
        return
    try:
        result = await hass.data[BRIDGE_KEY].prepare(session, mode=msg["mode"], hevc=msg["hevc"], viewer=(connection.user.id, msg["viewer"]), refresh_audio=msg.get("refresh_audio", False))
    except BridgeError as err:
        connection.send_error(msg["id"], "not_ready", str(err))
    else:
        connection.send_result(msg["id"], result)


def _session_for_entity(hass, entity_id):
    return next((s for s in hass.data[DOMAIN].values()
                 if getattr(getattr(s, "camera_entity", None), "entity_id", None) == entity_id), None)


@websocket_api.websocket_command({vol.Required("type"): "ezviz_app/keepalive",
    vol.Required("entity_id"): str, vol.Required("viewer"): str})
@websocket_api.async_response
async def _keepalive(hass, connection, msg):
    if not connection.user.permissions.check_entity(msg["entity_id"], POLICY_READ):
        connection.send_error(msg["id"], "unauthorized", "Camera access denied")
        return
    session = _session_for_entity(hass, msg["entity_id"])
    try:
        if session is None:
            raise BridgeError("camera_unavailable")
        await hass.data[BRIDGE_KEY].keepalive(session, (connection.user.id, msg["viewer"]))
    except BridgeError as err:
        connection.send_error(msg["id"], "not_ready", str(err))
    else:
        connection.send_result(msg["id"], {})


@websocket_api.websocket_command({vol.Required("type"): "ezviz_app/release_playback",
    vol.Required("entity_id"): str, vol.Required("viewer"): str})
@websocket_api.async_response
async def _release_playback(hass, connection, msg):
    # Can only release the calling user's own lease, even if permission was
    # revoked since the original prepare.
    session = _session_for_entity(hass, msg["entity_id"])
    if session is not None:
        try:
            await hass.data[BRIDGE_KEY].release(session, (connection.user.id, msg["viewer"]))
        except BridgeError:
            pass
    connection.send_result(msg["id"], {})


@websocket_api.websocket_command({
    vol.Required("type"): "ezviz_app/ptz",
    vol.Required("entity_id"): str,
    vol.Required("viewer"): str,
    vol.Required("direction"): vol.In(("UP", "DOWN", "LEFT", "RIGHT", "STOP")),
})
@websocket_api.async_response
async def _ptz(hass, connection, msg):
    entity = msg["entity_id"]
    direction = msg["direction"]
    if direction != "STOP" and not connection.user.permissions.check_entity(entity, POLICY_CONTROL):
        connection.send_error(msg["id"], "unauthorized", "Camera control denied")
        return
    viewer = msg["viewer"]
    if not 16 <= len(viewer) <= 96 or not viewer.isascii() or not viewer.replace("-", "").isalnum():
        connection.send_error(msg["id"], "invalid_format", "Invalid viewer")
        return
    session = _session_for_entity(hass, entity)
    controller = getattr(session, "ptz", None)
    if controller is None:
        connection.send_error(msg["id"], "not_supported", "PTZ unavailable")
        return
    result = await controller.request((connection.user.id, viewer), direction)
    if result in ("idle", "moving"):
        connection.send_result(msg["id"], {"state": result})
    else:
        connection.send_error(msg["id"], result, "PTZ " + result)


async def _send_camera_ptz(hass, runtime, direction, action):
    token, updated = _credentials(runtime)
    return await hass.async_add_executor_job(send_ptz, token,
        runtime.data["serial"], int(runtime.data["channel"]), direction, action, updated)


def _valid_viewer_id(viewer) -> bool:
    return isinstance(viewer, str) and 16 <= len(viewer) <= 96 and viewer.isascii() and viewer.replace("-", "").isalnum()


@websocket_api.websocket_command({
    vol.Required("type"): "ezviz_app/talk_start",
    vol.Required("entity_id"): str,
    vol.Required("viewer"): str,
})
@websocket_api.async_response
async def _talk_start(hass, connection, msg):
    entity = msg["entity_id"]
    if not connection.user.permissions.check_entity(entity, POLICY_CONTROL):
        connection.send_error(msg["id"], "unauthorized", "Camera talk denied")
        return
    viewer = msg["viewer"]
    if not _valid_viewer_id(viewer):
        connection.send_error(msg["id"], "invalid_format", "Invalid viewer")
        return
    session = _session_for_entity(hass, entity)
    controller = getattr(session, "talk", None)
    if controller is None or not controller.supported:
        connection.send_error(msg["id"], "not_supported", "Talk unavailable")
        return
    ok, result = await controller.start((connection.user.id, viewer), connection)
    if ok:
        connection.send_result(msg["id"], result)
    else:
        connection.send_error(msg["id"], str(result), "Talk " + str(result))


@websocket_api.websocket_command({
    vol.Required("type"): "ezviz_app/talk_audio",
    vol.Required("entity_id"): str,
    vol.Required("viewer"): str,
    vol.Required("pcm_b64"): str,
    vol.Optional("sample_rate", default=8000): vol.In((8000, 16000)),
})
@websocket_api.async_response
async def _talk_audio(hass, connection, msg):
    import base64
    import binascii
    entity = msg["entity_id"]
    if not connection.user.permissions.check_entity(entity, POLICY_CONTROL):
        connection.send_error(msg["id"], "unauthorized", "Camera talk denied")
        return
    viewer = msg["viewer"]
    if not _valid_viewer_id(viewer):
        connection.send_error(msg["id"], "invalid_format", "Invalid viewer")
        return
    encoded = msg["pcm_b64"]
    if not isinstance(encoded, str) or not 4 <= len(encoded) <= (MAX_PCM_CHUNK_BYTES * 4 // 3 + 8):
        connection.send_error(msg["id"], "invalid_format", "Invalid audio chunk")
        return
    try:
        pcm = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        connection.send_error(msg["id"], "invalid_format", "Invalid audio encoding")
        return
    if not pcm or len(pcm) > MAX_PCM_CHUNK_BYTES or len(pcm) % 2 != 0:
        connection.send_error(msg["id"], "invalid_format", "Invalid PCM size")
        return
    session = _session_for_entity(hass, entity)
    controller = getattr(session, "talk", None)
    if controller is None:
        connection.send_error(msg["id"], "not_supported", "Talk unavailable")
        return
    ok, reason = controller.send_audio((connection.user.id, viewer), pcm, int(msg["sample_rate"]))
    if ok:
        connection.send_result(msg["id"], {"state": "talking"})
    else:
        connection.send_error(msg["id"], reason, "Talk " + reason)


@websocket_api.websocket_command({
    vol.Required("type"): "ezviz_app/talk_stop",
    vol.Required("entity_id"): str,
    vol.Required("viewer"): str,
})
@websocket_api.async_response
async def _talk_stop(hass, connection, msg):
    # Always allow stopping the caller's own talk session even if permission changed.
    viewer = msg["viewer"]
    if not _valid_viewer_id(viewer):
        connection.send_error(msg["id"], "invalid_format", "Invalid viewer")
        return
    session = _session_for_entity(hass, msg["entity_id"])
    controller = getattr(session, "talk", None)
    if controller is not None:
        await controller.stop((connection.user.id, viewer))
    connection.send_result(msg["id"], {"state": "idle"})


def _quality_public(session, result):
    return {"status": result["status"], "snapshot": result.get("snapshot"),
            "revision": session.quality_revision}


async def _quality_run(hass, session, target):
    async with session.quality_lock:
        if session._closing:
            session.quality_switching = False
            return {"status": "unavailable", "snapshot": None, "revision": session.quality_revision}
        session.quality_switching = target is not None
        try:
            token, updated = _credentials(session.entry)
            result = await hass.async_add_executor_job(quality_transaction, token,
                session.entry.data["serial"], int(session.entry.data["channel"]), target, updated)
            snap = result.get("snapshot")
            active = session.cloud_quality_snapshot
            if target is not None and result["status"] in ("changed", "unchanged"):
                session.preferred_video_level = target
            # Read requests must not overwrite the active stream's diagnostics.
            if target is not None and (result["status"] == "changed" or
                (result["status"] == "unchanged" and (active.get("current_video_level") != target or
                 mapped_stream(snap, target) != session.vtm_stream_index)) or
                result.get("attempted")):
                if not session._closing and hass.data[DOMAIN].get(session.entry.entry_id) is session:
                    await hass.data[BRIDGE_KEY].reset_quality(session)
                    session.quality_revision += 1
                    # Do not describe the old video as the new quality. Native
                    # bootstrap will publish the next fresh active snapshot.
                    session.cloud_quality_snapshot = {"state": "not_probed", "source": "none",
                        "current_video_level": None, "quality_options": [], "read_only": True,
                        "switch_control": "not_verified"}
            return _quality_public(session, result)
        finally:
            session.quality_switching = False
            if callable(session.on_status):
                session.on_status()
            for listener in tuple(session.status_listeners):
                listener()


@websocket_api.websocket_command({
    vol.Required("type"): "ezviz_app/quality",
    vol.Required("entity_id"): str,
    vol.Optional("video_level"): int,
})
@websocket_api.async_response
async def _quality(hass, connection, msg):
    target = msg.get("video_level")
    if not connection.user.permissions.check_entity(msg["entity_id"], POLICY_CONTROL if target is not None else POLICY_READ):
        connection.send_error(msg["id"], "unauthorized", "Camera quality access denied")
        return
    session = _session_for_entity(hass, msg["entity_id"])
    if session is None or session._closing:
        connection.send_error(msg["id"], "not_found", "Camera unavailable")
        return
    if target is not None and (type(target) is not int or not 0 <= target <= 9):
        connection.send_error(msg["id"], "invalid_format", "Invalid quality level")
        return
    if session.quality_lock.locked() or session.quality_pending:
        connection.send_error(msg["id"], "busy", "Camera quality operation in progress")
        return
    # Keep an in-flight write/readback/cleanup alive if the WS client leaves.
    session.quality_pending = True
    session.quality_switching = target is not None
    task = hass.async_create_background_task(_quality_run(hass, session, target), "EZVIZ quality transaction")
    task.add_done_callback(lambda _: setattr(session, "quality_pending", False))
    try:
        result = await asyncio.shield(task)
    except Exception:
        connection.send_error(msg["id"], "quality_failed", "Camera quality operation failed")
    else:
        connection.send_result(msg["id"], result)


async def async_setup(hass, config):
    hass.data.setdefault(DOMAIN, {})
    bridge = hass.data[BRIDGE_KEY] = Go2rtcBridge(hass)
    websocket_api.async_register_command(hass, _prepare_playback)
    websocket_api.async_register_command(hass, _keepalive)
    websocket_api.async_register_command(hass, _release_playback)
    websocket_api.async_register_command(hass, _ptz)
    websocket_api.async_register_command(hass, _quality)
    websocket_api.async_register_command(hass, _talk_start)
    websocket_api.async_register_command(hass, _talk_audio)
    websocket_api.async_register_command(hass, _talk_stop)
    hass.http.register_view(EzvizAppLiveView())
    await hass.http.async_register_static_paths([
        StaticPathConfig(f"/{DOMAIN}/static", str(Path(__file__).parent / "frontend"), False)
    ])

    async def shutdown(_event):
        sessions = list(hass.data[DOMAIN].values())
        hass.data[DOMAIN].clear()
        for session in sessions:
            if getattr(session, "ptz", None):
                await session.ptz.close()
            if getattr(session, "talk", None):
                await session.talk.close()
            async with session.quality_lock:
                await session.close()
        await bridge.close()
    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, shutdown)

    lovelace = hass.data.get(LOVELACE_DATA)
    if lovelace is not None and getattr(lovelace, "resource_mode", None) != "yaml":
        try:
            resources = lovelace.resources
            await resources.async_get_info()
            wanted = f"{CARD_URL}?v={INTEGRATION_VERSION}"
            matches = [x for x in resources.async_items() if x.get("url", "").split("?")[0] == CARD_URL]
            if not matches:
                await resources.async_create_item({"res_type": "module", "url": wanted})
            for item in matches:
                if item.get("url") != wanted or item.get("res_type") != "module":
                    await resources.async_update_item(item["id"], {"res_type": "module", "url": wanted})
        except Exception:
            _LOGGER.warning("EZVIZ App: register the card resource manually")
    return True


def camera_runtime_entry(entry, device, account_session=None):
    # Unique account + serial + channel key. No migration or duplicated password.
    identity = f"{entry.entry_id}:{device['serial']}:{device['channel']}"
    return SimpleNamespace(
        entry_id=hashlib.sha256(identity.encode()).hexdigest(), account_entry_id=entry.entry_id, account_entry=entry,
        account_session=account_session,
        title=device.get("name") or f"萤石摄像头 · {device['serial'][-4:]}",
        data={"token": entry.data["token"], "username": entry.data["username"], **device},
        options=dict(NATIVE_PROFILE),
    )


async def async_setup_entry(hass, entry):
    if not entry.data.get("token", {}).get("session_id"):
        raise ConfigEntryNotReady("EZVIZ App session is missing")
    hass.data.setdefault(DOMAIN + "_reauth_pending", set()).discard(entry.entry_id)
    devices = entry.options.get("devices", [])
    if not devices:
        raise ConfigEntryNotReady("No cameras configured")
    account = AccountSession(hass, entry)
    discovered = {}
    try:
        rows = await hass.async_add_executor_job(list_cn_cameras, account.token(), account.token_updated)
        discovered = {str(item.get("serial") or "").upper(): item for item in rows if isinstance(item, dict)}
    except Exception as err:
        _LOGGER.debug("EZVIZ App: metadata refresh skipped: %s", err)
    created = []
    try:
        for device in devices:
            merged = dict(device)
            found = discovered.get(str(device.get("serial") or "").upper()) or {}
            for key in ("name", "model", "sw_version", "product_image"):
                if found.get(key) and (key != "name" or not merged.get(key)):
                    merged[key] = found[key]
            # Capability is fresh, channel-scoped and never persisted as a guess.
            merged["ptz_directions"] = found.get("ptz_by_channel", {}).get(str(device["channel"]), [])
            talk_cap = found.get("talk_by_channel", {}).get(str(device["channel"])) or {"supported": False, "mode": "none"}
            merged["talk_supported"] = bool(talk_cap.get("supported"))
            merged["talk_mode"] = str(talk_cap.get("mode") or "none") if merged["talk_supported"] else "none"
            runtime = camera_runtime_entry(entry, merged, account)
            if runtime.entry_id in hass.data[DOMAIN]:
                raise ConfigEntryNotReady("Duplicate camera identity")
            session = CameraSession(hass, runtime)
            allowed = merged["ptz_directions"]
            session.ptz = PtzController(allowed, lambda direction, action, rt=runtime:
                _send_camera_ptz(hass, rt, direction, action)) if allowed else None
            ffmpeg_bin = "ffmpeg"
            try:
                from homeassistant.components.ffmpeg import get_ffmpeg_manager
                ffmpeg_bin = getattr(get_ffmpeg_manager(hass), "binary", None) or "ffmpeg"
            except Exception:
                pass
            def _notify_session_status(s=session):
                if callable(s.on_status):
                    s.on_status()
                for listener in tuple(s.status_listeners):
                    listener()
            session.talk = TalkController(
                hass,
                supported=merged["talk_supported"],
                mode=merged["talk_mode"],
                serial=merged["serial"],
                channel=int(merged["channel"]),
                credentials_fn=lambda rt=runtime: _credentials(rt),
                refresh_fn=lambda failed_sid, acc=account: acc.refresh(failed_sid) == "refreshed",
                ffmpeg_bin=ffmpeg_bin,
                on_status=_notify_session_status,
            ) if merged["talk_supported"] else None
            hass.data[DOMAIN][runtime.entry_id] = session
            created.append(session)
        await hass.config_entries.async_forward_entry_setups(entry, ["camera", "sensor"])
    except BaseException:
        for session in created:
            hass.data[DOMAIN].pop(session.entry.entry_id, None)
            if getattr(session, "ptz", None):
                await session.ptz.close()
            if getattr(session, "talk", None):
                await session.talk.close()
            await session.close()
        raise
    hass.data.setdefault(ACCOUNTS_KEY, {})[entry.entry_id] = account
    account.async_start()
    entry.async_on_unload(account.async_stop)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def _async_options_updated(hass, entry):
    account = hass.data.get(ACCOUNTS_KEY, {}).get(entry.entry_id)
    if account is not None and dict(entry.options) == account.options_snapshot:
        # Only saved credentials changed (session refresh): never reload.
        return
    if not await hass.config_entries.async_reload(entry.entry_id):
        return
    # Remove only registry records for deleted cameras owned by this account.
    identifiers = {f"{d['serial']}_{d['channel']}" for d in entry.options.get("devices", [])}
    expected = {f"{i}_{suffix}" for i in identifiers for suffix in ("live", "video_diagnostics")}
    registry = er.async_get(hass)
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.platform == DOMAIN and item.unique_id not in expected:
            registry.async_remove(item.entity_id)
    devices = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(devices, entry.entry_id):
        ours = {value for domain,value in device.identifiers if domain == DOMAIN}
        if ours and ours.isdisjoint(identifiers):
            if device.config_entries == {entry.entry_id}:
                devices.async_remove_device(device.id)
            else:
                devices.async_update_device(device.id, remove_config_entry_id=entry.entry_id)


async def async_unload_entry(hass, entry):
    if not await hass.config_entries.async_unload_platforms(entry, ["camera", "sensor"]):
        return False
    account = hass.data.get(ACCOUNTS_KEY, {}).pop(entry.entry_id, None)
    if account is not None:
        account.async_stop()
    for session in _sessions(hass, entry):
        owner = session.entry.entry_id
        hass.data[DOMAIN].pop(owner, None)
        if getattr(session, "ptz", None):
            await session.ptz.close()
        if getattr(session, "talk", None):
            await session.talk.close()
        async with session.quality_lock:
            await session.close()
        await hass.data[BRIDGE_KEY].revoke(owner)
    return True
