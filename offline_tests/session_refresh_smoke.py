"""v1.4.7 offline tests: shared App session refresh, rotation persistence, keep-alive.

Synthetic clients only. No network, no real credentials; asserts that refresh
ids are spent once, rotated credentials are saved, and only a cloud-rejected
refresh leads to Home Assistant reauthentication.
"""
from __future__ import annotations

import asyncio
import sys
import threading
import time
import types
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lifecycle_smoke as harness  # noqa: F401  isolated HA stubs + package path
from ezviz_app import cn_client, session_manager as sm
from ezviz_app.stream import CameraSession
from pyezvizapi.exceptions import EzvizAuthTokenExpired, HTTPError as VendorHTTPError

ns = types.SimpleNamespace


class Entry:
    def __init__(self, token):
        self.entry_id = "account"
        self.data = {"username": "u", "token": dict(token)}
        self.options = {"devices": [{"serial": "CAM1", "channel": 1}]}
        self.reauth_starts = 0

    def async_start_reauth(self, hass):
        self.reauth_starts += 1


class Flow:
    def __init__(self):
        self.aborted = []
        self.progress = [
            {"flow_id": "f1", "context": {"source": "reauth", "entry_id": "account"}},
            {"flow_id": "f2", "context": {"source": "user"}},
        ]

    def async_progress_by_handler(self, domain):
        assert domain == "ezviz_app"
        return list(self.progress)

    def async_abort(self, flow_id):
        self.aborted.append(flow_id)


def make_hass(loop):
    updates = []

    def update(entry, *, data):
        entry.data = data
        updates.append(data)

    hass = ns(loop=loop, data={}, updates=updates,
              config_entries=ns(async_update_entry=update, flow=Flow()))
    hass.async_add_executor_job = lambda func, *args: loop.run_in_executor(None, func, *args)
    return hass


class FakeClient:
    """Mimics pyezvizapi: login() rotates both ids and notifies the owner."""

    behaviour = "rotate"
    logins = 0
    lock = threading.Lock()
    delay = 0.0

    def __init__(self, token, on_token_updated=None):
        self._token = dict(token)
        self._notify = on_token_updated
        self._ezviz_session_id = token["session_id"]
        self.closed = False

    def login(self):
        with FakeClient.lock:
            FakeClient.logins += 1
            number = FakeClient.logins
        time.sleep(FakeClient.delay)
        if self.behaviour == "expired":
            raise EzvizAuthTokenExpired("Token expired; PRIVATE-MUST-NOT-LEAK")
        if self.behaviour in ("http401", "http500", "http400"):
            cause = Exception("PRIVATE")
            cause.response = ns(status_code=int(self.behaviour[4:]))
            try:
                raise cause
            except Exception as original:
                raise VendorHTTPError("wrapped") from original
        if self.behaviour == "network":
            raise ConnectionError("PRIVATE-HOST")
        self._token.update(session_id=f"S{number + 1}", rf_session_id=f"R{number + 1}")
        if self._notify:
            self._notify(dict(self._token))
        if self.behaviour == "rotate_then_discovery_fails":
            raise ConnectionError("service url discovery failed")

    def close_session(self):
        self.closed = True


def factory(token, *, timeout=15, on_token_updated=None):
    return FakeClient(token, on_token_updated)


def reset(behaviour="rotate", delay=0.0):
    FakeClient.behaviour = behaviour
    FakeClient.logins = 0
    FakeClient.delay = delay


async def settle():
    for _ in range(3):
        await asyncio.sleep(0)


async def test_rotation_persisted_and_spent_once():
    loop = asyncio.get_running_loop()
    hass = make_hass(loop)
    entry = Entry({"session_id": "S1", "rf_session_id": "R1", "feature_code": "f" * 32})
    account = sm.AccountSession(hass, entry)
    reset(delay=0.2)
    with patch.object(cn_client, "make_cn_client", factory):
        # Two cameras fail with the same expired session at the same time.
        results = await asyncio.gather(
            hass.async_add_executor_job(account.refresh, "S1"),
            hass.async_add_executor_job(account.refresh, "S1"),
        )
    await settle()
    assert results == ["refreshed", "refreshed"], results
    assert FakeClient.logins == 1, "the single-use refresh id was spent twice"
    assert account.token()["session_id"] == "S2" and account.token()["rf_session_id"] == "R2"
    assert entry.data["token"]["session_id"] == "S2" and entry.data["token"]["rf_session_id"] == "R2"
    assert entry.data["token"]["feature_code"] == "f" * 32 and entry.data["username"] == "u"
    assert "token_refreshed_at" in entry.data and len(hass.updates) == 1
    # Immediately repeating a refresh for the *current* session is throttled.
    with patch.object(cn_client, "make_cn_client", factory):
        assert account.refresh("S2") == "recent" and FakeClient.logins == 1
        assert account.refresh(None, force=True) == "refreshed" and FakeClient.logins == 2
    await settle()
    assert entry.data["token"]["session_id"] == "S3"
    print("rotation persisted, concurrent refresh spends refresh id once, spacing: PASS")


async def test_classification_and_reauth_gate():
    loop = asyncio.get_running_loop()
    for behaviour, expected, reauth in (("expired", "rejected", 1), ("http401", "rejected", 1),
                                        ("http400", "rejected", 1), ("http500", "temporary", 0),
                                        ("network", "temporary", 0)):
        hass = make_hass(loop)
        entry = Entry({"session_id": "S1", "rf_session_id": "R1"})
        account = sm.AccountSession(hass, entry)
        reset(behaviour)
        with patch.object(cn_client, "make_cn_client", factory):
            assert await account.async_refresh() == expected, behaviour
            assert await account.async_refresh() == expected  # pending guard: one repair
        assert entry.reauth_starts == reauth, (behaviour, entry.reauth_starts)
        assert entry.data["token"]["session_id"] == "S1" and not hass.updates
        assert account.state == expected
        if behaviour.startswith("http"):
            assert account.diagnostics()["http_status"] == int(behaviour[4:])
    # A 5xx after the stream proved the session unauthorized (CN answers
    # invalid sessions with 500) must not leave the user without a reauth prompt.
    hass = make_hass(loop)
    entry = Entry({"session_id": "S1", "rf_session_id": "R1"})
    account = sm.AccountSession(hass, entry)
    reset("http500")
    with patch.object(cn_client, "make_cn_client", factory):
        assert account.refresh("S1", auth_evidence=True) == "rejected"
    reset("network")
    with patch.object(cn_client, "make_cn_client", factory):
        assert account.refresh("S1", auth_evidence=True) == "temporary"
    # Rotation saved even though a later discovery request failed.
    hass = make_hass(loop)
    entry = Entry({"session_id": "S1", "rf_session_id": "R1"})
    account = sm.AccountSession(hass, entry)
    reset("rotate_then_discovery_fails")
    with patch.object(cn_client, "make_cn_client", factory):
        assert await account.async_refresh() == "refreshed"
    await settle()
    assert entry.data["token"]["session_id"] == "S2" and entry.reauth_starts == 0
    # A successful refresh dismisses only this entry's open reauth prompt.
    assert hass.config_entries.flow.aborted == ["f1"]
    # Missing refresh id cannot be refreshed: explicit reauth.
    account = sm.AccountSession(make_hass(loop), Entry({"session_id": "S1"}))
    assert account.refresh(None, force=True) == "rejected"
    print("rejected vs temporary classification, single reauth, prompt dismissal: PASS")


async def test_reauth_token_never_overwritten():
    loop = asyncio.get_running_loop()
    hass = make_hass(loop)
    entry = Entry({"session_id": "S1", "rf_session_id": "R1"})
    account = sm.AccountSession(hass, entry)
    # The user reauthenticated: the entry now holds a session the manager never owned.
    entry.data = {**entry.data, "token": {"session_id": "FRESH", "rf_session_id": "FRESHR"}}
    account.token_updated({"session_id": "S9", "rf_session_id": "R9"})
    await settle()
    assert entry.data["token"]["session_id"] == "FRESH" and not hass.updates
    account.async_stop()
    account.token_updated({"session_id": "S10", "rf_session_id": "R10"})
    await settle()
    assert not hass.updates
    print("reauthenticated or unloaded entry never overwritten by a stale refresh: PASS")


def test_stream_refresh_retry():
    entry = ns(data={"token": {"session_id": "S1"}}, options={}, entry_id="cam")
    session = CameraSession(object(), entry)
    calls = []

    class Account:
        result = "refreshed"

        def refresh(self, failed, **kwargs):
            calls.append(failed)
            self.kwargs = kwargs
            return self.result

        def client(self):
            return ns(_ezviz_session_id="S2")

    entry.account_session = Account()
    error = Exception("PRIVATE")
    # Observed in production: resources HTTP 500, both probes HTTP 401.
    client = ns(_ezviz_bootstrap_http_status=500, _ezviz_probe_state="needs_auth_verification",
                _ezviz_session_id="S1")
    retry = session._refresh_after_auth_failure(client, error)
    assert retry is not None and retry._ezviz_session_id == "S2" and calls == ["S1"]
    assert entry.account_session.kwargs == {"auth_evidence": True}
    assert session.auth_refresh_state == "refreshed" and retry._ezviz_probe_permit
    # A plain 500 (probes in cooldown) also gets one refresh attempt.
    plain = ns(_ezviz_bootstrap_http_status=500, _ezviz_probe_state="cooldown", _ezviz_session_id="S2")
    assert session._refresh_after_auth_failure(plain, error) is not None
    # Unrelated failures never touch credentials.
    other = ns(_ezviz_bootstrap_http_status=404, _ezviz_probe_state="skipped_non500", _ezviz_session_id="S2")
    assert session._refresh_after_auth_failure(other, error) is None and len(calls) == 2
    # Rejected keeps the reauth evidence; temporary hides it from the card.
    Account.result = "rejected"
    denied = ns(_ezviz_bootstrap_http_status=500, _ezviz_probe_state="needs_auth_verification", _ezviz_session_id="S2")
    assert session._refresh_after_auth_failure(denied, error) is None
    assert session.auth_refresh_state == "rejected" and denied._ezviz_probe_state == "needs_auth_verification"
    Account.result = "temporary"
    flaky = ns(_ezviz_bootstrap_http_status=500, _ezviz_probe_state="needs_auth_verification", _ezviz_session_id="S2")
    assert session._refresh_after_auth_failure(flaky, error) is None
    assert session.auth_refresh_state == "temporary"
    assert flaky._ezviz_probe_state == "session_refresh_temporary"
    # Without a manager (legacy wiring) auth evidence keeps the old behaviour.
    legacy = CameraSession(object(), ns(data={}, options={}, entry_id="legacy"))
    assert legacy._refresh_after_auth_failure(denied, error) is None
    assert legacy.auth_refresh_state == "unmanaged"
    print("stream bootstrap refresh+retry, rejected/temporary gating: PASS")


def test_make_client_wires_callback():
    seen = {}

    def callback(token):
        seen.update(token)

    client = cn_client.make_cn_client(
        {"session_id": "S1", "rf_session_id": "R1", "api_url": "api.ys7.com", "feature_code": "a" * 32},
        on_token_updated=callback)
    try:
        assert client._ezviz_session_id == "S1"
        client._token["session_id"] = "S2"
        client._notify_token_updated()
        assert seen["session_id"] == "S2", "pyezvizapi refreshes must reach the manager"
    finally:
        client.close_session()
    print("make_cn_client forwards on_token_updated to pyezvizapi: PASS")


async def main():
    await test_rotation_persisted_and_spent_once()
    await test_classification_and_reauth_gate()
    await test_reauth_token_never_overwritten()
    test_stream_refresh_retry()
    test_make_client_wires_callback()
    print("v1.4.7 session refresh smoke: PASS")


if __name__ == "__main__":
    asyncio.run(main())
