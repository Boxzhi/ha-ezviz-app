"""EZVIZ App: one account, independent per-camera media sessions."""
from __future__ import annotations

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

_LOGGER = logging.getLogger(__name__)
CARD_URL = f"/{DOMAIN}/static/ezviz-camera-card.js"
BRIDGE_KEY = DOMAIN + "_bridge"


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
    return await hass.async_add_executor_job(send_ptz, runtime.account_entry.data["token"],
        runtime.data["serial"], int(runtime.data["channel"]), direction, action)


async def async_setup(hass, config):
    hass.data.setdefault(DOMAIN, {})
    bridge = hass.data[BRIDGE_KEY] = Go2rtcBridge(hass)
    websocket_api.async_register_command(hass, _prepare_playback)
    websocket_api.async_register_command(hass, _keepalive)
    websocket_api.async_register_command(hass, _release_playback)
    websocket_api.async_register_command(hass, _ptz)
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


def camera_runtime_entry(entry, device):
    # Unique account + serial + channel key. No migration or duplicated password.
    identity = f"{entry.entry_id}:{device['serial']}:{device['channel']}"
    return SimpleNamespace(
        entry_id=hashlib.sha256(identity.encode()).hexdigest(), account_entry_id=entry.entry_id, account_entry=entry,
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
    discovered = {}
    try:
        rows = await hass.async_add_executor_job(list_cn_cameras, entry.data["token"])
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
            runtime = camera_runtime_entry(entry, merged)
            if runtime.entry_id in hass.data[DOMAIN]:
                raise ConfigEntryNotReady("Duplicate camera identity")
            session = CameraSession(hass, runtime)
            allowed = merged["ptz_directions"]
            session.ptz = PtzController(allowed, lambda direction, action, rt=runtime:
                _send_camera_ptz(hass, rt, direction, action)) if allowed else None
            hass.data[DOMAIN][runtime.entry_id] = session
            created.append(session)
        await hass.config_entries.async_forward_entry_setups(entry, ["camera", "sensor"])
    except BaseException:
        for session in created:
            hass.data[DOMAIN].pop(session.entry.entry_id, None)
            if getattr(session, "ptz", None):
                await session.ptz.close()
            await session.close()
        raise
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def _async_options_updated(hass, entry):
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
    for session in _sessions(hass, entry):
        owner = session.entry.entry_id
        hass.data[DOMAIN].pop(owner, None)
        if getattr(session, "ptz", None):
            await session.ptz.close()
        await session.close()
        await hass.data[BRIDGE_KEY].revoke(owner)
    return True
