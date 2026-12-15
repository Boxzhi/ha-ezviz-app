"""No cloud access; validate safe HTTP status extraction and worker propagation."""
from __future__ import annotations
import asyncio
import sys
import types
from pathlib import Path
from unittest.mock import patch

# Lifecycle harness registers minimal Home Assistant modules without importing HA.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import lifecycle_smoke as harness
from ezviz_app import cn_client, cn_native_url
from ezviz_app import stream as engine

class HTTPError(Exception):
    pass


def vendor_failure(status):
    root = HTTPError('sensitive-token-NEVER-LOG')
    root.response = types.SimpleNamespace(
        status_code=status, text='secret response',
        url='https://example.invalid/?session=sensitive-token')
    try:
        raise root
    except HTTPError as source:
        try:
            raise HTTPError('wrapped sensitive payload') from source
        except HTTPError as wrapped:
            return wrapped


def verify_cloud_status():
    for code in (401, 403, 429, 500, 503):
        err = vendor_failure(code)
        assert cn_client.safe_cloud_http_status(err) == code
        assert cn_client.safe_cloud_http_error_kind(err) == 'http_status'
        assert 'sensitive-token' not in str(cn_client.safe_cloud_http_status(err))
        client = types.SimpleNamespace()
        def get_page(*, page_filter, limit):
            assert (page_filter, limit) == ("VTM", 50)
            raise err
        client._api_get_pagelist = get_page
        mod = types.ModuleType('pyezvizapi')
        mod.__path__ = []
        cloud = types.ModuleType('pyezvizapi.cloud_stream')
        cloud.get_vtm_page_list = get_page
        with patch.dict(sys.modules, {'pyezvizapi': mod, 'pyezvizapi.cloud_stream': cloud}):
            try:
                cn_native_url.open_native_app_stream(
                    client, 'CAMERA123', types.SimpleNamespace(
                        metadata_source='resource_vtm', token_source='app_session',
                        sdk_profile='android_2026', client_type=1,
                        terminal_profile='login_ios', channel=1), timeout=5)
            except HTTPError as caught:
                assert caught is err, 'must propagate original exception'
            else:
                raise AssertionError('missing failure')
        assert client._ezviz_bootstrap_step == 'resource_pagelist'
        assert client._ezviz_bootstrap_http_status == code
        assert client._ezviz_bootstrap_error_kind == 'http_status'
    unknown = HTTPError('secret')
    assert cn_client.safe_cloud_http_status(unknown) is None
    assert cn_client.safe_cloud_http_error_kind(unknown) == 'http_error_without_status'
    bogus = vendor_failure('401')
    assert cn_client.safe_cloud_http_status(bogus) is None


async def verify_worker_error():
    client = types.SimpleNamespace(
        _ezviz_bootstrap_step='resource_pagelist',
        _ezviz_bootstrap_http_status=403,
        _ezviz_bootstrap_error_kind='http_status',
        close_session=lambda: None)
    entry = types.SimpleNamespace(
        data={'serial':'CAMERA123','channel':1},
        options={'stream_client_type':1, 'stream_index':2,
                 'vtm_metadata_source':'resource_vtm',
                 'vtm_token_source':'app_session', 'vtm_sdk_profile':'android_2026',
                 'vtm_ecdh_mode':'ecdh_auto', 'vtm_terminal_profile':'login_ios'},
        entry_id='sample1')
    session = engine.CameraSession(object(), entry)
    session._native_client = lambda: client
    err = vendor_failure(403)
    with patch.object(engine,'open_cn_vtm_stream',side_effect=err):
        try:
            async for _ in session._raw():
                raise AssertionError('no media expected')
        except engine.LiveError:
            pass
    await asyncio.sleep(0.05)  # thread -> event-loop status notification
    assert session.stage == 'stream_error', session.stage
    assert session.error_code == 'bootstrap:HTTPError', session.error_code
    assert session.cloud_bootstrap_step == 'resource_pagelist'
    assert session.cloud_http_status == 403
    assert session.cloud_http_error_kind == 'http_status'
    assert 'secret' not in str((session.cloud_http_status,session.cloud_bootstrap_step,session.error_code))


if __name__ == '__main__':
    verify_cloud_status()
    asyncio.run(verify_worker_error())
    print('cloud HTTP diagnostics: 401/403/429/500/503 + unavailable status + worker propagation PASS')
