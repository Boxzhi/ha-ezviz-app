"""Physical PTZ for CN App accounts; independent of video transport."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Mapping
from uuid import uuid4

_LOGGER = logging.getLogger(__name__)
DIRECTIONS = ("UP", "DOWN", "LEFT", "RIGHT")
SPEED = 3
MIN_PULSE = 0.3
MAX_MOVE = 5.0


def _flags(record):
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
        if isinstance(value, Mapping) and any(str(k) in ("154", "30", "31") for k in value):
            return {str(k): v for k, v in value.items() if str(k) in ("154", "30", "31")}
    return None


def _enabled(value):
    return value is True or type(value) is int and value == 1 or value == "1"


def _directions(flags):
    if not flags or not _enabled(flags.get("154")):
        return []
    return [d for d, k in (("UP", "30"), ("DOWN", "30"), ("LEFT", "31"), ("RIGHT", "31")) if _enabled(flags.get(k))]


def ptz_by_channel(payload, serial):
    """Use exact identity; device-wide flags only for an unambiguous single channel.

    CN jsonSupportStr takes precedence over supportExt. ezDeviceCapability is
    deliberately not used: the H8 reports 0 in its axis fields despite PTZ.
    No capability inferred from model, name or missing values.
    """
    if not isinstance(payload, Mapping):
        return {}
    serial = str(serial).upper()
    resources = payload.get("resourceInfos") or payload.get("resources") or []
    rows = [r for r in resources if isinstance(r, Mapping) and str(r.get("deviceSerial", "")).upper() == serial]
    channels = {}
    for row in rows:
        channel = str(row.get("localIndex", ""))
        if re.fullmatch(r"[1-9]\d{0,2}", channel) and int(channel) <= 255:
            channels.setdefault(channel, []).append(row)
    infos = payload.get("deviceInfos")
    records = []
    if isinstance(infos, Mapping):
        for k, v in infos.items():
            if isinstance(v, Mapping) and (str(k).upper() == serial or str(v.get("deviceSerial", "")).upper() == serial):
                if not v.get("deviceSerial") or str(v["deviceSerial"]).upper() == serial:
                    records.append(v)
    elif isinstance(infos, list):
        records = [v for v in infos if isinstance(v, Mapping) and str(v.get("deviceSerial", "")).upper() == serial]
    device_flags = _flags(records[0]) if len(records) == 1 else None
    out = {}
    for channel, matched in channels.items():
        if len(matched) != 1:
            continue
        row = matched[0]
        flags = _flags(row)
        rid = row.get("resourceId")
        camera_map = payload.get("CHANNEL")
        camera = camera_map.get(rid) if isinstance(camera_map, Mapping) and isinstance(rid, str) else None
        if isinstance(camera, Mapping):
            if (not camera.get("deviceSerial") or str(camera["deviceSerial"]).upper() == serial) and all(
                camera.get(k) is None or str(camera[k]) == channel for k in ("channelNo", "localIndex")
            ) and all(camera.get(k) is None or camera[k] == rid for k in ("cameraId", "resourceId")):
                flags = _flags(camera) if _flags(camera) is not None else flags
        if flags is None and len(channels) == 1:
            flags = device_flags
        if flags is not None:
            out[channel] = _directions(flags)
    return out


def response_ok(response):
    if not isinstance(response, Mapping):
        return False
    meta = response.get("meta")
    code = meta.get("code") if isinstance(meta, Mapping) else None
    return str(code) == "200" or (code is None and str(response.get("resultCode")) == "0")


def send_ptz(token, serial, channel, direction, action, on_token_updated=None):
    """Bounded, isolated client; never auto-login/retry START."""
    from .cn_client import make_cn_client
    if direction not in DIRECTIONS or action not in ("START", "STOP") or not re.fullmatch(r"[A-Za-z0-9]{4,64}", serial) or type(channel) is not int or not 1 <= channel <= 255:
        return False
    client = None
    try:
        client = make_cn_client(token, timeout=3, on_token_updated=on_token_updated)
        reply = client._request_json("PUT", f"/v3/devices/{serial}/ptzControl",
            data={"command": direction, "action": action, "channelNo": channel,
                  "speed": SPEED, "uuid": str(uuid4()), "serial": serial},
            retry_401=False, max_retries=0)
        return response_ok(reply)
    except Exception:
        # Never expose vendor error payloads or auth material.
        return False
    finally:
        if client is not None:
            try:
                client.close_session()
            except Exception:
                pass


class PtzController:
    """One serialized direction per physical camera. STOP failures fail closed.

    A watchdog bounds each movement even if a browser vanishes. Cloud outages
    may prevent a physical STOP; retry and retain UNKNOWN instead of claiming success.
    """
    def __init__(self, allowed, sender, *, min_pulse=MIN_PULSE, max_move=MAX_MOVE, retry_delay=.25):
        self.allowed = frozenset(allowed)
        self.sender = sender
        self.min_pulse = min_pulse
        self.max_move = max_move
        self.retry_delay = retry_delay
        self.lock = asyncio.Lock()
        self.owner = None
        self.direction = None
        self.state = "idle"
        self.started = 0.
        self.deadline = 0.
        self.watchdog = None
        self.closed = False
        self.tasks = set()

    async def _send(self, direction, action):
        try:
            return await self.sender(direction, action) is True
        except Exception:
            return False

    def _cancel_watchdog(self):
        task, self.watchdog = self.watchdog, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def _stop_locked(self, *, pulse=False):
        self._cancel_watchdog()
        if self.direction is None:
            self.owner = None
            self.state = "idle"
            return True
        if pulse and self.state == "moving":
            await asyncio.sleep(max(0., min(self.min_pulse - (asyncio.get_running_loop().time() - self.started), self.deadline - asyncio.get_running_loop().time())))
        self.state = "stopping"
        for attempt in range(3):
            if await self._send(self.direction, "STOP"):
                self.direction = None
                self.owner = None
                self.state = "idle"
                return True
            if attempt < 2:
                await asyncio.sleep(self.retry_delay)
        self.state = "unknown"
        _LOGGER.warning("EZVIZ PTZ: STOP not confirmed; new movement blocked until STOP succeeds")
        return False

    async def _expire(self, deadline):
        try:
            await asyncio.sleep(max(0., deadline - asyncio.get_running_loop().time()))
            async with self.lock:
                if self.direction is not None and self.deadline == deadline:
                    await self._stop_locked()
        except asyncio.CancelledError:
            pass

    async def _request(self, owner, direction):
        async with self.lock:
            if direction == "STOP":
                if self.owner != owner:
                    return "busy" if self.owner is not None else "idle"
                return "idle" if await self._stop_locked(pulse=True) else "stop_unconfirmed"
            if self.closed or direction not in self.allowed:
                return "unsupported"
            # Recover unknown state before granting ownership to a new viewer.
            if self.state == "unknown":
                if not await self._stop_locked():
                    return "stop_unconfirmed"
            if self.owner is not None and self.owner != owner:
                return "busy"
            if self.direction == direction and self.state == "moving":
                return "moving"  # no duplicate START or watchdog extension
            if self.direction is not None and not await self._stop_locked():
                return "stop_unconfirmed"
            if self.closed:
                return "unsupported"
            self.owner = owner
            self.direction = direction
            self.state = "starting"
            self.deadline = asyncio.get_running_loop().time() + self.max_move
            if not await self._send(direction, "START"):
                await self._stop_locked()
                return "start_failed" if self.state == "idle" else "stop_unconfirmed"
            self.started = asyncio.get_running_loop().time()
            self.state = "moving"
            if self.closed or self.started >= self.deadline:
                return "expired" if await self._stop_locked() else "stop_unconfirmed"
            self.watchdog = asyncio.create_task(self._expire(self.deadline))
            return "moving"

    async def request(self, owner, direction):
        # A WebSocket task can disappear during an in-flight START. Shield
        # the transaction and hold a strong reference until it finishes.
        task = asyncio.create_task(self._request(owner, direction))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return await asyncio.shield(task)

    async def close(self):
        self.closed = True
        async with self.lock:
            return await self._stop_locked()
