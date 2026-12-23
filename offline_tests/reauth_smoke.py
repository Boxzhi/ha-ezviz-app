"""v0.3.21 credential-free HA native reauth + SMS + resource verification tests.

Mocks Home Assistant and CN API. Never sends a network request or handles real secrets.
"""
from __future__ import annotations
import asyncio
import importlib
import sys
import types
from pathlib import Path
from unittest.mock import patch

root=Path(__file__).resolve().parents[1] / 'custom_components' / 'ezviz_app'
sys.path.insert(0,str(root.parent))

# Dedicated stubs. The test must not import the complete Home Assistant core.
class Marker:
    def __init__(self,*args,**kw):self.args=args;self.kw=kw
class Schema:
    def __init__(self,fields):self.fields=fields
vol=types.ModuleType('voluptuous')
vol.Required=lambda name,**kw: name
vol.Optional=lambda name,**kw:name
vol.Schema=Schema
vol.Coerce=lambda kind:kind
vol.Range=lambda **kw:Marker(**kw)
vol.All=lambda *a:Marker(*a)
vol.In=lambda *a:Marker(*a)
sys.modules['voluptuous']=vol
ha=types.ModuleType('homeassistant')
ha.__path__=[]
config_entries=types.ModuleType('homeassistant.config_entries')
class ConfigFlow:
    def __init_subclass__(cls,**kwargs):return super().__init_subclass__()
    def async_show_form(self,**kw):return {'type':'form',**kw}
    def async_abort(self,**kw):return {'type':'abort',**kw}
    def async_create_entry(self,**kw):return {"type":"create_entry",**kw}
    def _abort_if_unique_id_configured(self):pass
    def _get_reauth_entry(self):return self.reauth_entry
    async def async_set_unique_id(self,value):self.new_unique_id=value
    def _abort_if_unique_id_mismatch(self):
        assert self.new_unique_id==self.reauth_entry.unique_id
    def async_update_reload_and_abort(self,entry,*,data_updates):
        entry.data={**entry.data,**data_updates}
        entry.reloaded+=1
        return {'type':'abort','reason':'reauth_successful'}
class OptionsFlow:
    def async_abort(self,**kw):return {"type":"abort",**kw}
    def async_show_form(self,**kw):return {'type':'form',**kw}
    def async_create_entry(self,**kw):return {'type':'create_entry',**kw}
config_entries.ConfigFlow=ConfigFlow
config_entries.OptionsFlow=OptionsFlow
config_entries.ConfigFlowResult=dict
core=types.ModuleType('homeassistant.core')
core.callback=lambda f:f
helpers=types.ModuleType('homeassistant.helpers')
helpers.__path__=[]
client=types.ModuleType('homeassistant.helpers.aiohttp_client')
client.async_get_clientsession=lambda hass:object()
sel=types.ModuleType('homeassistant.helpers.selector')
sel.TextSelector=lambda *args: Marker(*args)
sel.TextSelectorConfig=lambda **kw:Marker(**kw)
sel.TextSelectorType=types.SimpleNamespace(PASSWORD='password')
sel.SelectSelector=lambda *args: Marker(*args)
sel.SelectSelectorConfig=lambda **kw:Marker(**kw)
for k,v in {'homeassistant':ha,'homeassistant.config_entries':config_entries,'homeassistant.core':core,
 'homeassistant.helpers':helpers,'homeassistant.helpers.aiohttp_client':client,
 'homeassistant.helpers.selector':sel}.items():sys.modules[k]=v
pack=types.ModuleType('ezviz_app')
pack.__path__=[str(root)]
sys.modules['ezviz_app']=pack
cloud=importlib.import_module('ezviz_app.cn_client')
flowmod=importlib.import_module('ezviz_app.config_flow')

class FakeHass:
    async def async_add_executor_job(self,func,*args):return func(*args)
class FakeEntry:
    def __init__(self):
        self.data={'username':'account-123','token':{'username':'account-123','session_id':'OLD','rf_session_id':'OLDREFRESH'}}
        self.options={'devices':[{'serial':'DUMMYCAM123','channel':1,'verify_code':'PRESERVE','name':'one'},{'serial':'DUMMYCAM456','channel':2,'verify_code':'CODE2','name':'two'}]}
        self.unique_id='cn:account-hash'
        self.entry_id='account-1'
        self.reloaded=0
class FakeResponse:
    def __init__(self,status,payload=None):self.status_code=status;self.payload=payload
    def json(self):return self.payload
class MockClient:
    def __init__(self,response):
        self.response=response;self.closed=False;self.login_calls=0
        self._session=types.SimpleNamespace(headers={'sessionId':'NEW'})
        self._timeout=15
    def _http_request(self, method, url, **kw):
        assert method=='GET' and url=='https://api.ys7.com/v3/devices/resources'
        assert kw['retry_401'] is False and kw['max_retries'] == 0
        assert kw['params']['filter']==cloud.RESOURCE_FILTER
        if self.response.status_code>=400:
            e=RuntimeError('RAW-PRIVATE-BODY')
            e.response=types.SimpleNamespace(status_code=self.response.status_code)
            raise e
        return self.response
    def close_session(self):self.closed=True

def body(business=200, complete=True):
    return {'meta':{'code':business},'resources':[{'deviceSerial':'DUMMYCAM123','localIndex':1,'resourceId':'r1'}] if complete else [],
        'cameraInfos':[{'cameraId':'r1','vtmInfo':{'host':'example.invalid','port':443}}]}

def test_verify_scenarios():
    responses={
      'valid':(200,body()),
      'server500':(500,None),
      'unauthorized':(401,None),
      'ratelimited':(429,None),
      'business403':(200,body(403)),
      'missing':(200,body(complete=False)),
      'invalid_json':(200,{'resourceInfos':[]}),
    }
    mapping={'valid':None,'server500':'resource_server_error',
      'unauthorized':'resource_unauthorized','ratelimited':'resource_rate_limited',
      'business403':'resource_unauthorized','missing':'resource_incomplete',
      'invalid_json':'resource_invalid_response'}
    for name,(status,payload) in responses.items():
        mock=MockClient(FakeResponse(status,payload))
        with patch.object(cloud,'make_cn_client',return_value=mock):
            try:
                cloud.verify_fresh_cn_session({'session_id':'NEW'},'DUMMYCAM123',1)
            except cloud.CNResourceVerificationError as e:
                got=e.reason
            else:got=None
        assert got==mapping[name],(name,got)
        assert mock.closed,(name,'session not closed')
    print('fresh-session resource validation: 200/401/403/429/500 + missing metadata PASS')


def make_flow():
    f=flowmod.EzvizAppConfigFlow()
    f.hass=FakeHass()
    f.reauth_entry=FakeEntry()
    return f

async def test_flow():
    candidates={'session_id':'NEW','rf_session_id':'NEWREFRESH','username':'account-123','feature_code':'fixed'}
    inputs=[]
    async def login(sess,user,password,code=None):
        inputs.append((user,password,code))
        assert user=='account-123' and password=='PASSWORD-IN-MEMORY'
        return dict(candidates)
    called=[]
    def validate(token,serial,channel):
        called.append((token['session_id'],serial,channel))
    with patch.object(flowmod,'cn_login',login), patch.object(flowmod,'verify_fresh_cn_session',validate):
        f=make_flow()
        r=await f.async_step_reauth(f.reauth_entry.data)
        assert r['step_id']=='reauth_confirm'
        r=await f.async_step_reauth_confirm({'password':'PASSWORD-IN-MEMORY'})
        assert r=={'type':'abort','reason':'reauth_successful'},r
        assert called==[('NEW','DUMMYCAM123',1),('NEW','DUMMYCAM456',2)]
        assert f.reauth_entry.data['token']['session_id']=='NEW'
        assert f.reauth_entry.options['devices'][0]['verify_code']=='PRESERVE'
        assert len(f.reauth_entry.options['devices'])==2
        assert f.reauth_entry.reloaded==1
        assert f._password==''
    print('reauth success: token-only update + reload + identity/option preserve PASS')

    def reject(*a):raise cloud.CNResourceVerificationError('resource_server_error')
    with patch.object(flowmod,'cn_login',login), patch.object(flowmod,'verify_fresh_cn_session',reject):
        f=make_flow()
        r=await f.async_step_reauth_confirm({'password':'PASSWORD-IN-MEMORY'})
        assert r['type']=='form' and r['errors']['base']=='resource_server_error'
        assert f.reauth_entry.data['token']['session_id']=='OLD'
        assert f.reauth_entry.reloaded==0
        assert f._password==''
    print('resource 500: old token and all config data remain unchanged PASS')

    async def wrong_user(*a):return {**candidates,'username':'DIFFERENT'}
    with patch.object(flowmod,'cn_login',wrong_user), patch.object(flowmod,'verify_fresh_cn_session',validate):
        f=make_flow();called.clear()
        r=await f.async_step_reauth_confirm({'password':'PASSWORD-IN-MEMORY'})
        assert r['errors']['base']=='account_mismatch'
        assert not called and f.reauth_entry.data['token']['session_id']=='OLD'
    print('different account rejected before resource check PASS')

    async def mfa(sess,user,password,code=None):
        if code is None:
            raise cloud.CNAuthError('mfa_required')
        if code=='BAD':
            raise cloud.CNAuthError('invalid_mfa')
        assert code=='123456'
        return dict(candidates)
    with patch.object(flowmod,'cn_login',mfa), patch.object(flowmod,'verify_fresh_cn_session',validate):
        f=make_flow()
        r=await f.async_step_reauth_confirm({'password':'PASSWORD-IN-MEMORY'})
        assert r['step_id']=='reauth_mfa' and f.reauth_entry.reloaded==0
        r=await f.async_step_reauth_mfa({'sms_code':'BAD'})
        assert r['step_id']=='reauth_mfa' and r['errors']['base']=='invalid_mfa'
        assert f.reauth_entry.data['token']['session_id']=='OLD'
        r=await f.async_step_reauth_mfa({'sms_code':'123456'})
        assert r['reason']=='reauth_successful' and f.reauth_entry.reloaded==1
    print('SMS MFA required -> wrong SMS -> correct SMS -> validated update PASS')

async def test_entrypoints():
    fresh=flowmod.EzvizAppConfigFlow();fresh.hass=FakeHass()
    fresh._token={'session_id':'DUMMY','username':'account-123'};fresh._username='account-123'
    fresh._cameras=[{'serial':'DUMMYCAM123','name':'one'},{'serial':'DUMMYCAM456','name':'two'}]
    r=await fresh.async_step_devices();assert r['step_id']=='devices'
    r=await fresh.async_step_devices({'devices':['DUMMYCAM123','DUMMYCAM456']});assert r['step_id']=='camera'
    r=await fresh.async_step_camera({'channel':1,'verify_code':'CODE1'});assert r['step_id']=='camera'
    r=await fresh.async_step_camera({'channel':2,'verify_code':'CODE2'});assert r['type']=='create_entry'
    assert set(r['data'])=={'username','token','token_refreshed_at'} and set(r['options'])=={'devices'}
    assert [d['serial'] for d in r['options']['devices']]==['DUMMYCAM123','DUMMYCAM456']
    assert [d['channel'] for d in r['options']['devices']]==[1,2]
    assert fresh._token is None and fresh.new_unique_id.startswith('cn:')
    f=flowmod.EzvizAppConfigFlow();f.hass=FakeHass();f._token={'session_id':'DUMMY'};f._username='DUMMY'
    r=await f.async_step_devices();assert r['step_id']=='camera'
    r=await f.async_step_camera({'serial':'DUMMYCAM123','channel':1,'add_another':True});assert r['step_id']=='camera'
    r=await f.async_step_camera({'serial':'DUMMYCAM123','channel':1});assert r['errors']['base']=='duplicate_device'
    r=await f.async_step_camera({'serial':'DUMMYCAM456','channel':1});assert r['type']=='create_entry' and len(r['options']['devices'])==2
    class ReauthEntry(FakeEntry):
        def __init__(self):super().__init__();self.starts=0
        def async_start_reauth(self,hass):self.starts+=1
    flow=flowmod.EzvizAppOptionsFlow();flow.config_entry=ReauthEntry();flow.hass=FakeHass()
    r=await flow.async_step_init({'action':'reauth'});assert r['reason']=='reauth_started' and flow.config_entry.starts==1
    r=await flow.async_step_init({'action':'edit'});assert r['step_id']=='manage'
    r=await flow.async_step_manage({'device':'0','verify_code':'NEWCODE'});assert r['data']['devices'][0]['verify_code']=='NEWCODE' and flow.config_entry.options['devices'][0]['verify_code']=='PRESERVE'
    r=await flow.async_step_init({'action':'remove'});assert r['step_id']=='manage'
    r=await flow.async_step_manage({'device':'1'});assert len(r['data']['devices'])==1
    print('PASS one account, discovered and manual multiple cameras, duplicates, options edit/remove, reauth entrypoint')

async def main():
    test_verify_scenarios()
    await test_flow()
    await test_entrypoints()

if __name__=='__main__':
    asyncio.run(main())
