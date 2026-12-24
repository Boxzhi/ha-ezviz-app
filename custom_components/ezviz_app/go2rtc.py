"""Local, capability-scoped MPEG-TS bridge and runtime-only go2rtc registration.

The installed go2rtc version persists PUT/DELETE to its shared YAML. PATCH
creates an in-memory source without doing so. Never use PUT/DELETE here.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import time
import re
import socket
from urllib.parse import urlencode

from aiohttp import ClientSession, ClientTimeout, web
from homeassistant.helpers.http import KEY_HASS

from .cn_quality import highest_quality_option
from .const import DOMAIN
from .stream import EzvizAppLiveView

_LOGGER = logging.getLogger(__name__)
API = "http://127.0.0.1:1984/api/streams"
LEASE_SECONDS = 180
MAX_VIEWERS_PER_CAMERA = 12
MAX_MEDIA_OUTPUTS_PER_CAMERA = 4


class BridgeError(Exception):
    """Safe error; never include URLs, headers, or credentials."""


class NativeTSView(EzvizAppLiveView):
    go2rtc_transport = True


class CompatibleTSView(NativeTSView):
    compatibility_video = True


class Go2rtcBridge:
    def __init__(self, hass, *, api=API):
        self.hass = hass
        self.api = api
        self._lock = asyncio.Lock()
        self._runner = None
        self._client = None
        self._port = None
        self._owned = {}
        self._closed = False
        self._leases = {}
        self._cancelled = {}
        self._media_tasks = {}
        self._expiry_task = None

    async def _start(self):
        if self._runner is not None:
            return
        if self._closed:
            raise BridgeError("bridge_closed")
        app = web.Application()
        app[KEY_HASS] = self.hass
        app.router.add_get("/native/{entry_id}", self._native, allow_head=False)
        app.router.add_get("/compatible/{entry_id}", self._compatible, allow_head=False)
        runner = web.AppRunner(app, access_log=None, handler_cancellation=True, shutdown_timeout=3)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            sock.setblocking(False)
            port = sock.getsockname()[1]
            await runner.setup()
            await web.SockSite(runner, sock).start()
            client = ClientSession(timeout=ClientTimeout(total=4), trust_env=False)
        except BaseException:
            sock.close()
            await runner.cleanup()
            raise
        self._runner, self._port, self._client = runner, port, client
        self._expiry_task = asyncio.create_task(self._expire_loop())

    def _key(self, session, viewer):
        if not isinstance(viewer, tuple) or len(viewer) != 2 or not all(isinstance(v,str) for v in viewer) or not re.fullmatch(r"[a-zA-Z0-9_-]{16,64}", viewer[1]):
            raise BridgeError("invalid_viewer")
        return (session.entry.entry_id, *viewer)

    def _active(self, owner):
        now = time.monotonic()
        return any(k[0] == owner and expiry > now for k, expiry in self._leases.items())

    def _cancel_media_if_idle(self, owner):
        if not self._active(owner):
            for task in tuple(self._media_tasks.get(owner, ())):
                if not task.done():
                    task.cancel()

    async def _expire_loop(self):
        while True:
            await asyncio.sleep(15)
            async with self._lock:
                now = time.monotonic()
                owners = {k[0] for k,v in self._leases.items() if v <= now}
                self._leases = {k:v for k,v in self._leases.items() if v > now}
                self._cancelled = {k:v for k,v in self._cancelled.items() if v > now}
                for owner in owners:
                    self._cancel_media_if_idle(owner)
                    if not self._active(owner):
                        s = self.hass.data.get(DOMAIN, {}).get(owner)
                        if s is not None and not getattr(s, "quality_switching", False):
                            s.preferred_video_level = None

    async def _serve(self, request, view):
        owner = request.match_info["entry_id"]
        session = self.hass.data.get(DOMAIN, {}).get(owner)
        if (not self._active(owner) or session is None or getattr(session, "quality_switching", False)
                or request.query.get("slot", "0") != str(getattr(session, "quality_revision", 0) % 2)):
            raise web.HTTPNotFound
        tasks = self._media_tasks.setdefault(owner, set())
        if len(tasks) >= MAX_MEDIA_OUTPUTS_PER_CAMERA:
            raise web.HTTPServiceUnavailable
        task = asyncio.current_task()
        tasks.add(task)
        try:
            return await view.get(request, owner)
        finally:
            tasks.discard(task)
            if not tasks:
                self._media_tasks.pop(owner, None)

    async def _native(self, request):
        return await self._serve(request, NativeTSView())

    async def _compatible(self, request):
        return await self._serve(request, CompatibleTSView())

    async def keepalive(self, session, viewer):
        async with self._lock:
            key = self._key(session, viewer)
            if self._leases.get(key, 0) <= time.monotonic():
                raise BridgeError("lease_expired")
            self._leases[key] = time.monotonic() + LEASE_SECONDS

    async def release(self, session, viewer):
        async with self._lock:
            key = self._key(session, viewer)
            self._leases.pop(key, None)
            # Covers a cancel that reaches us before its asynchronous prepare.
            now = time.monotonic()
            self._cancelled = {k:v for k,v in self._cancelled.items() if v > now}
            self._cancelled[key] = now + LEASE_SECONDS
            if len(self._cancelled) > 4096:
                self._cancelled.pop(next(iter(self._cancelled)))
            self._cancel_media_if_idle(key[0])
            if not self._active(key[0]) and not getattr(session, "quality_switching", False):
                session.preferred_video_level = None

    async def _streams(self):
        async with self._client.get(self.api, allow_redirects=False) as response:
            if response.status != 200:
                raise BridgeError("go2rtc_unavailable")
            result = await response.json()
            if not isinstance(result, dict):
                raise BridgeError("go2rtc_invalid_response")
            return result

    @staticmethod
    def _idle_source(stream):
        if not isinstance(stream, dict) or stream.get("consumers") not in (None, []):
            return None
        producers = stream.get("producers")
        if not isinstance(producers, list) or len(producers) != 1:
            return None
        item = producers[0]
        if isinstance(item, dict) and set(item) == {"url"} and isinstance(item["url"], str):
            return item["url"]
        return None

    async def _register(self, current, name, source, owner):
        if name in current:
            existing = self._idle_source(current[name])
            if self._owned.get(name) == (owner, source):
                # Active producers expose connection details instead of their URL.
                if existing is not None and existing != source:
                    raise BridgeError("stream_name_conflict")
                return
            if existing == source:
                self._owned[name] = (owner, source)
                return
            # Only rotate a previous idle loopback source for this exact camera
            # and profile. Never repoint a foreign, busy or ambiguous stream.
            profile = "compatible" if name.endswith("_h264") else "native"
            slot = "&slot=1" if ("#video=copy" in source and "&slot=1#" in source) or source.endswith("&slot=1") else ""
            pattern = (rf"(?:ffmpeg:)?http://127[.]0[.]0[.]1:[0-9]{{1,5}}/{profile}/{re.escape(owner)}"
                       rf"[?]auth=[A-Za-z0-9_-]{{43}}{slot}"
                       rf"(?:#video=copy#audio=copy(?:#output=-f mpegts -)?#starttimeout=35#timeout=35)?")
            if name.endswith("_rtc") or not existing or not re.fullmatch(pattern, existing):
                raise BridgeError("stream_name_conflict")
            alias = name + "_rtc"
            if alias in current and self._idle_source(current[alias]) != self._rtc_source(name):
                raise BridgeError("stream_name_conflict")
        # PATCH changes only the runtime source. PUT/DELETE persist shared YAML.
        replacing = name in current
        async with self._client.patch(self.api, params={"name": name, "src": source},
                                      allow_redirects=False) as response:
            if response.status not in (200, 204):
                raise BridgeError("go2rtc_register_failed")
        if replacing and self._idle_source((await self._streams()).get(name)) != source:
            raise BridgeError("go2rtc_register_failed")
        self._owned[name] = (owner, source)
        current[name] = {"producers": [{"url": source}]}

    @staticmethod
    def _base_source(http_url):
        # Bypass go2rtc internal/http's hardcoded 5 s response deadline while
        # forcing MPEG-TS stdout pipe (`-f mpegts -`) instead of go2rtc 1.11's
        # default NUT muxer, which drops `#audio=copy` ADTS AAC (empty extradata)
        # and stalls HEVC fMP4 MSE muxing.
        return f"ffmpeg:{http_url}#video=copy#audio=copy#output=-f mpegts -#starttimeout=35#timeout=35"

    @staticmethod
    def _rtc_source(name):
        return f"ffmpeg:{name}#video=copy#audio=opus#timeout=35"

    async def prepare(self, session, *, mode, hevc, viewer, refresh_audio=False):
        if mode not in ("webrtc", "mse", "hls") or type(hevc) is not bool or type(refresh_audio) is not bool or (refresh_audio and mode != "webrtc"):
            raise BridgeError("invalid_mode")
        async with self._lock:
            if session._closing or getattr(session, "quality_switching", False) or self.hass.data.get(DOMAIN, {}).get(session.entry.entry_id) is not session:
                raise BridgeError("camera_unavailable")
            key = self._key(session, viewer)
            now = time.monotonic()
            if self._cancelled.get(key, 0) > now:
                raise BridgeError("viewer_cancelled")
            if key not in self._leases and sum(k[0] == key[0] and expiry > now for k,expiry in self._leases.items()) >= MAX_VIEWERS_PER_CAMERA:
                raise BridgeError("viewer_limit")
            if refresh_audio and self._leases.get(key, 0) <= now:
                raise BridgeError("lease_expired")
            was_active = self._active(session.entry.entry_id)
            if (
                not refresh_audio
                and not was_active
                and getattr(session, "preferred_video_level", None) is None
                and getattr(session, "_task", None) is not None
                and not session._task.done()
            ):
                snap = getattr(session, "cloud_quality_snapshot", None)
                best = highest_quality_option(snap)
                if best is not None and snap.get("current_video_level") != best["video_level"]:
                    session.quality_revision = getattr(session, "quality_revision", 0) + 1
                    await session.reset_quality_source()
            try:
                await self._start()
                streams = await self._streams()
                owner = session.entry.entry_id
                # A bounded alternate pair of runtime aliases for audio recovery.
                # Never overwrite a shared producer or terminate other viewers.
                # At most two pairs (normal/recovery) per video profile and quality slot.
                identity = "ezviz-app-v2:" + owner + (":audio-recovery" if refresh_audio else "")
                # Bounded alternating slots: separate the immediately previous
                # go2rtc consumer buffers without leaking an alias per switch.
                revision = getattr(session, "quality_revision", 0)
                if revision % 2:
                    identity += ":quality-slot-1"
                digest = hashlib.sha256(identity.encode()).hexdigest()[:32]
                # Browser receives only the alias, never the capability or bridge URL.
                compatible = not hevc and session.media_codec != "h264"
                suffix = "_h264" if compatible else ""
                name = f"ezviz_app_{digest[:16]}_{digest[16:]}{suffix}"
                path = "compatible" if compatible else "native"
                http_url = f"http://127.0.0.1:{self._port}/{path}/{owner}?" + urlencode({"auth": session.capability, **({"slot": "1"} if revision % 2 else {})})
                source = self._base_source(http_url)
                await self._register(streams, name, source, owner)
                if mode == "webrtc":
                    # Pull the already registered source over go2rtc's own local
                    # RTSP listener. Copy video; AAC->Opus only when RTC consumes.
                    alias = name + "_rtc"
                    await self._register(streams, alias, self._rtc_source(name), owner)
                    name = alias
                if getattr(session, "quality_switching", False):
                    raise BridgeError("camera_unavailable")
                self._leases[key] = time.monotonic() + LEASE_SECONDS
                if (
                    getattr(session, "_task", None) is not None
                    and not session._task.done()
                    and callable(getattr(session, "refresh_quality_observation", None))
                ):
                    session.refresh_quality_observation()
                return {"stream": name, "mode": mode, "compatible": compatible, "quality_revision": revision}
            except BridgeError:
                raise
            except asyncio.CancelledError:
                raise
            except Exception:
                raise BridgeError("go2rtc_unavailable") from None

    async def reset_quality(self, session):
        """Invalidate only this camera's leases; preserve bounded alias ownership."""
        owner = session.entry.entry_id
        async with self._lock:
            self._leases = {k:v for k,v in self._leases.items() if k[0] != owner}
            tasks = [t for t in self._media_tasks.get(owner, ()) if not t.done()]
            for task in tasks:
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await session.reset_quality_source()

    async def revoke(self, owner):
        # Session is removed by caller, so existing URLs immediately fail closed.
        # Do not call DELETE: that would rewrite the shared go2rtc.yaml. Inactive
        # runtime aliases are inert and disappear on the next go2rtc restart.
        async with self._lock:
            self._owned = {name: value for name, value in self._owned.items() if value[0] != owner}
            self._leases = {k:v for k,v in self._leases.items() if k[0] != owner}
            self._cancelled = {k:v for k,v in self._cancelled.items() if k[0] != owner}
            self._cancel_media_if_idle(owner)

    async def close(self):
        if self._expiry_task:
            self._expiry_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._expiry_task
            self._expiry_task = None
        async with self._lock:
            self._closed = True
            self._leases.clear()
            self._cancelled.clear()
            for owner in tuple(self._media_tasks):
                self._cancel_media_if_idle(owner)
            if self._runner:
                await self._runner.cleanup()
                self._runner = None
            if self._client:
                await self._client.close()
                self._client = None
            self._owned.clear()
