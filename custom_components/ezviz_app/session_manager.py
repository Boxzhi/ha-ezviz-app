"""One App session per account: refresh, persist rotated credentials, keep alive.

EZVIZ rotates BOTH ``session_id`` and ``rf_session_id`` on every refresh. Earlier
releases built a throw-away client per request and never saved what pyezvizapi
refreshed, so the stored refresh id went stale and every expiry ended in a
manual Home Assistant reauthentication. This manager is the single owner of
the account's credentials:

* every client gets ``on_token_updated`` so a vendor-side refresh is persisted;
* refreshes are serialized; a caller whose session was already replaced by a
  concurrent refresh simply reuses the new one instead of spending the
  (single-use) refresh id again;
* a periodic keep-alive refresh prevents the session from expiring while idle;
* only a refresh the cloud explicitly rejects (401/403, token expired, MFA)
  requests reauthentication. Network or temporary errors never do.

Never logs or exposes session identifiers, refresh identifiers or payloads.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

_LOGGER = logging.getLogger(__name__)

KEEPALIVE_INTERVAL = timedelta(hours=6)
STARTUP_REFRESH_DELAY_SECONDS = 30
# A refresh that succeeded this recently is not repeated for the same failure.
REFRESH_MIN_SPACING_SECONDS = 60

REFRESHED = "refreshed"
RECENT = "recent"
REJECTED = "rejected"
TEMPORARY = "temporary"

_REJECTED_ERRORS = {"EzvizAuthTokenExpired", "EzvizAuthVerificationCode", "RefreshRejected"}


def classify_refresh_error(error: BaseException, *, auth_evidence: bool = False) -> str:
    """Map a refresh failure to rejected (needs reauth) or temporary.

    Only failures without any HTTP answer (DNS, timeout, connection reset),
    408/429, or a 5xx without independent proof that the session is already
    unauthorized stay temporary. The CN API answers invalid sessions with
    HTTP 500, so a 5xx after the stream proved 401s is treated as rejected.
    """
    from .cn_client import safe_cloud_http_status

    current: BaseException | None = error
    seen = 0
    while isinstance(current, BaseException) and seen < 8:
        if type(current).__name__ in _REJECTED_ERRORS:
            return REJECTED
        current = current.__cause__ or current.__context__
        seen += 1
    status = safe_cloud_http_status(error)
    if status is None or status in (408, 429):
        return TEMPORARY
    if 400 <= status < 500 or auth_evidence:
        return REJECTED
    return TEMPORARY


def _usable(token) -> bool:
    return (isinstance(token, dict) and isinstance(token.get("session_id"), str)
            and bool(token.get("session_id")) and bool(token.get("rf_session_id")))


class AccountSession:
    """Thread-safe credential owner for one ``ezviz_app`` config entry."""

    def __init__(self, hass, entry) -> None:
        self.hass = hass
        self.entry = entry
        self._token_lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._token = dict(entry.data["token"])
        # Sessions this manager has owned; anything else in the entry was
        # written by a reauthentication and must never be overwritten.
        self._known_sessions = {self._token.get("session_id")}
        self._last_success = 0.0
        self.state = "not_refreshed"
        self.last_result_at: str | None = None
        self.last_http_status: int | None = None
        self.last_error: str | None = None
        self.options_snapshot = dict(entry.options)
        self._unsubs: list = []
        self._closed = False

    # ------------------------------------------------------------------ token
    def token(self) -> dict:
        with self._token_lock:
            return dict(self._token)

    def session_id(self) -> str | None:
        with self._token_lock:
            return self._token.get("session_id")

    def token_updated(self, token) -> None:
        """pyezvizapi callback (any thread): keep and persist rotated credentials."""
        if not _usable(token):
            return
        with self._token_lock:
            if (token.get("session_id") == self._token.get("session_id")
                    and token.get("rf_session_id") == self._token.get("rf_session_id")):
                return
            self._token = dict(token)
            self._known_sessions.add(token.get("session_id"))
        try:
            self.hass.loop.call_soon_threadsafe(self._async_persist, dict(token))
        except RuntimeError:
            pass  # event loop already stopped

    def _async_persist(self, token: dict) -> None:
        if self._closed:
            return
        saved = (self.entry.data.get("token") or {}).get("session_id")
        if saved not in self._known_sessions:
            return
        data = {**self.entry.data, "token": token,
                "token_refreshed_at": datetime.now(timezone.utc).isoformat()}
        self.hass.config_entries.async_update_entry(self.entry, data=data)

    def client(self, *, timeout: float = 15):
        from .cn_client import make_cn_client
        return make_cn_client(self.token(), timeout=timeout, on_token_updated=self.token_updated)

    # ---------------------------------------------------------------- refresh
    def refresh(self, failed_session_id: str | None = None, *, force: bool = False,
                auth_evidence: bool = False) -> str:
        """Blocking (executor) refresh. Returns refreshed/recent/rejected/temporary."""
        with self._refresh_lock:
            current = self.token()
            if failed_session_id and current.get("session_id") != failed_session_id:
                # A concurrent caller already replaced the failing session.
                return self._done(REFRESHED)
            if (not force and self._last_success
                    and time.monotonic() - self._last_success < REFRESH_MIN_SPACING_SECONDS):
                return self._done(RECENT)
            if not _usable(current):
                return self._done(REJECTED)
            client = None
            try:
                client = self.client(timeout=10)
                client.login()
            except Exception as error:  # vendor error text is never logged
                if self.session_id() != current.get("session_id"):
                    # Rotation succeeded and was saved; a later discovery step failed.
                    self._last_success = time.monotonic()
                    return self._done(REFRESHED)
                result = classify_refresh_error(error, auth_evidence=auth_evidence)
                from .cn_client import safe_cloud_http_status
                self.last_http_status = safe_cloud_http_status(error)
                self.last_error = type(error).__name__
                _LOGGER.warning("EZVIZ App: session refresh %s (%s, http=%s, auth_evidence=%s)",
                                result, self.last_error, self.last_http_status, auth_evidence)
                return self._done(result)
            finally:
                if client is not None:
                    try:
                        client.close_session()
                    except Exception:
                        pass
            # Older pyezvizapi releases lack on_token_updated; read the result.
            self.token_updated(dict(getattr(client, "_token", {}) or {}))
            self._last_success = time.monotonic()
            self.last_http_status = None
            self.last_error = None
            _LOGGER.info("EZVIZ App: session refreshed")
            return self._done(REFRESHED)

    def diagnostics(self) -> dict:
        """Credential-free refresh status for entity attributes."""
        return {"state": self.state, "at": self.last_result_at,
                "http_status": self.last_http_status, "error": self.last_error,
                "saved_at": self.entry.data.get("token_refreshed_at")}

    def _done(self, result: str) -> str:
        self.state = result
        self.last_result_at = datetime.now(timezone.utc).isoformat()
        return result

    async def async_refresh(self, *, force: bool = True) -> str:
        result = await self.hass.async_add_executor_job(
            lambda: self.refresh(None, force=force))
        if result == REJECTED:
            self.async_request_reauth()
        elif result == REFRESHED:
            self.async_abort_reauth_flows()
        return result

    # ------------------------------------------------------------- lifecycle
    def async_start(self) -> None:
        from homeassistant.helpers.event import async_call_later, async_track_time_interval

        async def _keepalive(_now=None):
            if not self._closed:
                await self.async_refresh(force=True)

        self._unsubs.append(async_track_time_interval(self.hass, _keepalive, KEEPALIVE_INTERVAL))
        if self._refresh_due():
            self._unsubs.append(async_call_later(
                self.hass, STARTUP_REFRESH_DELAY_SECONDS, _keepalive))

    def _refresh_due(self) -> bool:
        stamp = self.entry.data.get("token_refreshed_at")
        try:
            last = datetime.fromisoformat(stamp) if isinstance(stamp, str) else None
        except ValueError:
            last = None
        return last is None or datetime.now(timezone.utc) - last >= KEEPALIVE_INTERVAL

    def async_stop(self) -> None:
        self._closed = True
        for unsub in self._unsubs:
            try:
                unsub()
            except Exception:
                pass
        self._unsubs.clear()

    def async_request_reauth(self) -> None:
        from .const import DOMAIN
        pending = self.hass.data.setdefault(DOMAIN + "_reauth_pending", set())
        if self.entry.entry_id in pending:
            return
        pending.add(self.entry.entry_id)
        try:
            self.entry.async_start_reauth(self.hass)
        except Exception:
            pending.discard(self.entry.entry_id)

    def async_abort_reauth_flows(self) -> None:
        """A recovered session makes an open reauth prompt obsolete."""
        from .const import DOMAIN
        self.hass.data.setdefault(DOMAIN + "_reauth_pending", set()).discard(self.entry.entry_id)
        flow = getattr(getattr(self.hass, "config_entries", None), "flow", None)
        if flow is None:
            return
        try:
            for item in flow.async_progress_by_handler(DOMAIN):
                context = item.get("context") or {}
                if context.get("source") == "reauth" and context.get("entry_id") == self.entry.entry_id:
                    flow.async_abort(item["flow_id"])
        except Exception:
            pass
