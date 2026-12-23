"""v0.3.20 offline request-level A/B test; no network, no real credentials.

All test HTTP responses, business codes, header changes and call sequences are
synthetic. A real API HTTP 500 is not claimed to be fixed by this test.
"""
from __future__ import annotations

import sys
import types
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lifecycle_smoke as harness  # noqa: F401 sets up isolated HA stubs
from ezviz_app import cn_client
from ezviz_app.stream import CameraSession


class RemoteError(Exception):
    pass


def error(status: int):
    cause = RemoteError("PRIVATE-TOKEN-MUST-NOT-LEAK")
    cause.response = types.SimpleNamespace(status_code=status, text="PRIVATE-BODY")
    try:
        raise cause
    except RemoteError as original:
        try:
            raise RemoteError("SECRET-SESSION-MUST-NOT-LEAK") from original
        except RemoteError as wrapped:
            return wrapped


def body(*, business_code=200, complete=True, native_shape=False):
    if native_shape:
        return {
            "meta": {"code": business_code},
            "resources": [{"deviceSerial": "DUMMYCAM123", "localIndex": 1,
                           "resourceId": "r1"}],
            "cameraInfos": [{"cameraId": "r1", "vtmInfo": {
                "host": "example.invalid", "port": 1234}}],
        }
    return {
        "meta": {"code": business_code},
        "resourceInfos": ([{
            "deviceSerial": "DUMMYCAM123", "localIndex": 1,
            "resourceId": "r1",
        }] if complete else []),
        "VTM": ({"r1": {"host": "example.invalid", "port": 1234}} if complete else {}),
    }


class Response:
    def __init__(self, status, payload, broken_json=False):
        self.status_code = status
        self.payload = payload
        self.broken_json = broken_json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise error(self.status_code)

    def json(self):
        if self.broken_json:
            raise ValueError("PRIVATE-JSON-ERROR")
        return self.payload


class FakeClient:
    def __init__(self, scenarios, *, allow=True, cancel=False, use_fallback=False):
        self._token = {
            "session_id": "SECRET-SESSION-MUST-NOT-LEAK",
            "rf_session_id": "SECRET-REFRESH-MUST-NOT-LEAK",
            "feature_code": "fake-feature", "api_url": "api.ys7.com",
        }
        self._session = types.SimpleNamespace(headers={
            "sessionId": self._token["session_id"],
            "User-Agent": "Requests-UA", "Accept": "text/plain",
            "appId": "ys7", "X-Preserve": "keep",
        })
        self.original_headers = dict(self._session.headers)
        self._timeout = 15
        self._ezviz_probe_permit = lambda: allow
        self._ezviz_probe_cancelled = lambda: cancel
        self.calls = []
        self.scenarios = scenarios
        self.login_calls = 0
        if use_fallback:
            self._http_request = None
            self._session.get = self._session_get

    def login(self):
        self.login_calls += 1
        raise AssertionError("A diagnostic request must NEVER log in")

    def _variant(self, params):
        if self._session.headers.get("User-Agent", "").startswith("VideoGo/"):
            assert params["filter"] == cn_client.RESOURCE_FILTER
            return "ios_headers"
        assert self._session.headers == self.original_headers
        if params["filter"] == cn_client.LEAN_RESOURCE_FILTER:
            return "lean_filter"
        raise AssertionError("Unexpected direct request variant")

    def _reply(self, params, *, retry_401, max_retries):
        assert retry_401 is False and max_retries == 0
        assert params["groupId"] == -1 and params["limit"] == 50
        assert params["offset"] == 0
        variant = self._variant(params)
        self.calls.append(variant)
        value = self.scenarios[variant]
        if isinstance(value, Exception):
            raise value
        return value

    def _http_request(self, method, url, *, params, retry_401, max_retries):
        assert method == "GET"
        assert url == "https://api.ys7.com/v3/devices/resources"
        response = self._reply(params, retry_401=retry_401, max_retries=max_retries)
        response.raise_for_status()
        return response

    def _session_get(self, url, *, params, timeout):
        assert timeout == 15 and url == "https://api.ys7.com/v3/devices/resources"
        output = self._reply(params, retry_401=False, max_retries=0)
        return output


def test_case(name, scenarios, *, baseline=None, allow=True, cancel=False,
              expected_calls=None, selected="original", state="failed",
              business_codes=None, http_statuses=None, use_fallback=False):
    if baseline is None:
        baseline = error(500)
    client = FakeClient(scenarios, allow=allow, cancel=cancel,
                        use_fallback=use_fallback)
    pkg = types.ModuleType("pyezvizapi")
    pkg.__path__ = []
    cloud = types.ModuleType("pyezvizapi.cloud_stream")
    baseline_calls = [0]

    def original(c):
        assert c is client
        baseline_calls[0] += 1
        assert c._session.headers == c.original_headers
        if isinstance(baseline, Exception):
            raise baseline
        return baseline

    def api_pagelist(*, page_filter, limit):
        assert (page_filter, limit) == ("VTM", 50)
        return original(client)
    client._api_get_pagelist = api_pagelist
    cloud.get_vtm_page_list = original
    with patch.dict(sys.modules, {"pyezvizapi": pkg, "pyezvizapi.cloud_stream": cloud}):
        with patch.object(cn_client.time, "sleep", lambda _: None):
            with patch.object(cn_client, "_feature_code", return_value="fake-feature"):
                try:
                    output = cn_client.get_cn_resources_with_http_500_probes(
                        client, "DUMMYCAM123", 1)
                except RemoteError as exc:
                    assert exc is baseline
                    output = None
    assert baseline_calls[0] == 1, name
    assert client.calls == (expected_calls or []), (name, client.calls)
    assert client._ezviz_probe_state == state, (name, client._ezviz_probe_state)
    assert client._ezviz_probe_selected == selected, (name, client._ezviz_probe_selected)
    assert client._session.headers == client.original_headers, name
    assert client.login_calls == 0, name
    assert client._ezviz_probe_session_flags == {
        "saved_session_present": True,
        "refresh_session_present": True,
        "request_session_matches_saved": True,
        "cn_host_selected": True,
    }, name
    assert all(set(r) == {"variant", "http_status", "business_code", "result"}
               for r in client._ezviz_probe_results), name
    if business_codes is not None:
        assert [r["business_code"] for r in client._ezviz_probe_results] == business_codes, name
    if http_statuses is not None:
        assert [r["http_status"] for r in client._ezviz_probe_results] == http_statuses, name
    if state in ("recovered", "not_needed"):
        assert isinstance(output, dict), name
    else:
        assert output is None, name
    diagnostic = repr((client._ezviz_probe_results, client._ezviz_probe_state,
                       client._ezviz_probe_session_flags))
    assert "PRIVATE" not in diagnostic and "SECRET" not in diagnostic, name
    print("PASS", name, client.calls, client._ezviz_probe_state)


def run():
    test_case("baseline-success", {}, baseline=body(), state="not_needed")
    test_case("ios-valid", {"ios_headers": Response(200, body())},
              expected_calls=["ios_headers"], state="recovered",
              selected="ios_headers", business_codes=[None, 200],
              http_statuses=[500, 200])
    test_case("ios-raw-cn-payload", {"ios_headers": Response(200, body(native_shape=True))},
              expected_calls=["ios_headers"], state="recovered",
              selected="ios_headers", business_codes=[None, 200])
    test_case("lean-valid", {"ios_headers": Response(500, None),
                              "lean_filter": Response(200, body())},
              expected_calls=["ios_headers", "lean_filter"], state="recovered",
              selected="lean_filter", business_codes=[None, None, 200],
              http_statuses=[500, 500, 200])
    test_case("both-500", {"ios_headers": error(500),
                            "lean_filter": error(500)},
              expected_calls=["ios_headers", "lean_filter"])
    test_case("ios-business-500-then-lean-valid", {
        "ios_headers": Response(200, body(business_code=500)),
        "lean_filter": Response(200, body())},
        expected_calls=["ios_headers", "lean_filter"], state="recovered",
        selected="lean_filter", business_codes=[None, 500, 200],
        http_statuses=[500, 200, 200])
    test_case("ios-http401-lean-valid", {
        "ios_headers": error(401), "lean_filter": Response(200, body())},
        expected_calls=["ios_headers", "lean_filter"], state="recovered",
        selected="lean_filter", business_codes=[None, None, 200])
    test_case("ios-business403-lean-valid", {
        "ios_headers": Response(200, body(business_code=403)),
        "lean_filter": Response(200, body())},
        expected_calls=["ios_headers", "lean_filter"], state="recovered",
        selected="lean_filter", business_codes=[None, 403, 200])
    test_case("both-auth-denied", {
        "ios_headers": error(401), "lean_filter": Response(200, body(business_code=403))},
        expected_calls=["ios_headers", "lean_filter"],
        state="needs_auth_verification")
    test_case("ios-incomplete-lean-valid", {
        "ios_headers": Response(200, body(complete=False)),
        "lean_filter": Response(200, body())},
        expected_calls=["ios_headers", "lean_filter"], state="recovered",
        selected="lean_filter")
    test_case("ios-json-invalid-lean-valid", {
        "ios_headers": Response(200, None, broken_json=True),
        "lean_filter": Response(200, body())},
        expected_calls=["ios_headers", "lean_filter"], state="recovered",
        selected="lean_filter")
    test_case("ios-status202-real-status", {"ios_headers": Response(202, body())},
              expected_calls=["ios_headers"], state="recovered", selected="ios_headers",
              http_statuses=[500, 202])
    test_case("ios429-rate-stop", {"ios_headers": error(429)},
              expected_calls=["ios_headers"], state="halted_rate_limit")
    test_case("cooldown", {}, allow=False, state="cooldown")
    test_case("cancelled", {}, cancel=True, state="cancelled")
    test_case("baseline-401", {}, baseline=error(401), state="skipped_non500")
    test_case("baseline-503", {}, baseline=error(503), state="skipped_non500")
    test_case("old-client-fallback", {"ios_headers": Response(200, body())},
              expected_calls=["ios_headers"], state="recovered",
              selected="ios_headers", use_fallback=True)
    assert cn_client._safe_cloud_business_code({"meta": {"code": "200"}}) == 200
    assert cn_client._safe_cloud_business_code({"meta": {"code": "private"}}) is None
    assert cn_client._safe_cloud_business_code({"meta": {"code": True}}) is None
    entry = types.SimpleNamespace(data={}, options={}, entry_id="fake")
    session = CameraSession(object(), entry)
    evidence = [{"http_status": code} for code in (500, 401, 401)]
    client = types.SimpleNamespace(_ezviz_probe_state="needs_auth_verification",
                                   _ezviz_probe_results=evidence)
    session._record_cloud_probe(client)
    client._ezviz_probe_state = "cooldown"
    client._ezviz_probe_results = evidence[:1]
    session._record_cloud_probe(client)
    assert session.cloud_probe_state == "needs_auth_verification"
    assert session.cloud_probe_results == evidence
    session._record_cloud_probe(types.SimpleNamespace())
    assert session.cloud_probe_state == "not_needed"
    assert session.cloud_probe_results == []
    assert session.last_cloud_probe_results == evidence
    session._record_cloud_probe(client)
    assert session.cloud_probe_state == "cooldown"
    assert session.last_cloud_probe_results == evidence
    # Two cameras under one account should create only one HA repair.
    ns = types.SimpleNamespace
    with patch.dict(sys.modules, {
        "homeassistant.components.camera": ns(Camera=object),
        "homeassistant.components.camera.const": ns(CameraEntityFeature=ns(STREAM=1)),
        "homeassistant.helpers.device_registry": ns(DeviceInfo=dict),
        "homeassistant.core": ns(callback=lambda fn: fn),
    }):
        from ezviz_app.camera import EzvizAppCamera
        calls = []
        account = ns(entry_id="account", async_start_reauth=calls.append)
        hass = ns(data={})
        session.stage = "stream_error"
        session.cloud_http_status = 500
        camera = ns(session=session, entry=ns(account_entry=account),
                    hass=hass, async_write_ha_state=lambda: None)
        EzvizAppCamera._status_updated(camera)
        assert not calls
        session.cloud_probe_state = "needs_auth_verification"
        # v1.4.7: probe auth evidence alone no longer reauthenticates; only a
        # session refresh rejected by the cloud does.
        for unproven in ("not_needed", "temporary", "recent", "refreshed"):
            session.auth_refresh_state = unproven
            EzvizAppCamera._status_updated(camera)
            assert not calls, unproven
        session.auth_refresh_state = "rejected"
        EzvizAppCamera._status_updated(camera)
        other = CameraSession(object(), entry)
        other.stage = "stream_error"
        other.cloud_probe_state = "needs_auth_verification"
        other.auth_refresh_state = "rejected"
        EzvizAppCamera._status_updated(ns(**{**vars(camera), "session": other}))
        assert calls == [hass]
    assert session._acquire_cloud_probe() is True
    assert session._acquire_cloud_probe() is False
    print("v0.3.20 A/B HTTP + business-code + no-login + privacy + cooldown: PASS")


if __name__ == "__main__":
    run()
