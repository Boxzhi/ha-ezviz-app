"""Offline contract tests for old/new pyezvizapi layouts; no cloud access."""
import asyncio, sys, types
from unittest.mock import patch
import lifecycle_smoke
from ezviz_app import cn_client, cn_ecdh, stream
FEATURE = '0123456789abcdef' * 2
TOKEN = {'session_id':'dummy','rf_session_id':'dummy-refresh','api_url':'api.ys7.com','feature_code':FEATURE}
class LegacyClient:
    def __init__(self, *, token, timeout):
        self._token = token
        self._session = types.SimpleNamespace(headers={})
        self.calls = []
    def _request_json(self, method, path, **kw):
        self.calls.append((method,path,kw))
        return {'meta':{'code':200},'resources':[{'deviceSerial':'DUMMY','localIndex':1,'resourceId':'r'}],'cameraInfos':[{'cameraId':'r','vtmInfo':{'host':'example.invalid'}}]}
    def _api_get_pagelist(self, *, page_filter, limit):
        assert (page_filter, limit) == ('VTM',50)
        return self._request_json('GET','/v3/userdevices/v1/resources/pagelist',params={'filter':page_filter,'limit':limit})
class ModernClient(LegacyClient):
    def __init__(self, *, token, timeout, feature_code=None):
        assert feature_code == token['feature_code'] == FEATURE
        super().__init__(token=token,timeout=timeout)
for base in (LegacyClient,ModernClient):
    pkg=types.ModuleType('pyezvizapi'); pkg.__path__=[]
    mod=types.ModuleType('pyezvizapi.client'); mod.EzvizClient=base
    with patch.dict(sys.modules,{'pyezvizapi':pkg,'pyezvizapi.client':mod,'pyezvizapi.cloud_stream':None}):
        c=cn_client.make_cn_client(TOKEN)
        assert c._session.headers['featureCode']==FEATURE
        result=cn_client.get_cn_resources_with_http_500_probes(c,'DUMMY',1)
        assert result['VTM']['r']['host']=='example.invalid'
        assert len(c.calls)==1 and c.calls[0][1]=='/v3/devices/resources'
        assert c.calls[0][2]['params']['filter']==cn_client.RESOURCE_FILTER
        assert c._ezviz_probe_state=='not_needed'
        assert TOKEN['session_id']=='dummy'
        assert cn_ecdh.read_public_key_from_resources(c,'DUMMY',1) is None
        print(base.__name__,'pagelist / identity / CN normalization without flat imports PASS')
assert cn_client.safe_cloud_http_error_kind(ModuleNotFoundError('secret'))=='dependency_import_error'
async def constructor_error():
    s=stream.CameraSession(object(),types.SimpleNamespace(entry_id='test',data={'serial':'DUMMY','channel':1},options={}))
    with patch.object(stream.CameraSession,'_native_client',side_effect=ModuleNotFoundError('SECRET-DO-NOT-PRINT')):
        try:
            async for _ in s._raw(): raise AssertionError('unexpected media')
        except stream.LiveError: pass
        else: raise AssertionError('expected LiveError')
    assert s.cloud_http_error_kind=='dependency_import_error'
    assert s.error_code=='bootstrap:ModuleNotFoundError'
    assert s.stage=='stream_error'
asyncio.run(constructor_error())
print('client constructor import failure classification PASS')
