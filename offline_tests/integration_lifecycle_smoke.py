"""Mock HA platform registration and account lifecycle; no network/cloud."""
import asyncio, importlib.util, sys, types
from pathlib import Path
import lifecycle_smoke as h

def mod(name, **attrs):
    m=types.ModuleType(name);m.__dict__.update(attrs);sys.modules[name]=m;return m

def decorator(*_):return lambda f:f
vol=mod('voluptuous',Required=lambda key:key,Optional=lambda key,**kw:key,In=lambda values:values)
ws=mod('homeassistant.components.websocket_api',websocket_command=decorator,async_response=lambda f:f,async_register_command=lambda hass,f:hass.commands.append(f))
h.components.websocket_api=ws
h.ha_http.StaticPathConfig=lambda *args:args
mod('homeassistant.components.lovelace.const',LOVELACE_DATA='lovelace')
mod('homeassistant.config_entries',ConfigEntryNotReady=type('ConfigEntryNotReady',(Exception,),{}))
mod('homeassistant.const',EVENT_HOMEASSISTANT_STOP='stop')
mod('homeassistant.auth.permissions.const',POLICY_READ='read',POLICY_CONTROL='control')
for name in ('entity_registry','device_registry'):
    setattr(h.helpers,name,mod('homeassistant.helpers.'+name))
timers=[]
h.helpers.event=mod('homeassistant.helpers.event',
    async_track_time_interval=lambda hass,f,i:(timers.append(('interval',i)),lambda:timers.append(('stop',i)))[1],
    async_call_later=lambda hass,d,f:(timers.append(('later',d)),lambda:None)[1])
spec=importlib.util.spec_from_file_location('ezviz_app.integration',h.INTEGRATION/'__init__.py');m=importlib.util.module_from_spec(spec);m.__package__='ezviz_app';spec.loader.exec_module(m)
class Entries:
    async def async_forward_entry_setups(self,e,platforms): assert platforms==['camera','sensor']
    async def async_unload_platforms(self,e,platforms):return True
class Entry:
    def __init__(self,key,devices):
        self.entry_id=key;self.data={'username':key,'token':{'session_id':'MOCK'}};self.options={'devices':[{'serial':s,'channel':1,'name':s,'verify_code':''} for s in devices]}
    def async_on_unload(self,f):self.unloads=getattr(self,'unloads',[])+[f]
    def add_update_listener(self,f):return lambda:None
class Conn:
    def __init__(self,allowed):self.user=types.SimpleNamespace(id='test',permissions=types.SimpleNamespace(check_entity=lambda e,p:allowed));self.out=None
    def send_error(self,*a):self.out=('error',a)
    def send_result(self,*a):self.out=('result',a)
async def main():
    hass=types.SimpleNamespace(data={},commands=[],config_entries=Entries())
    async def static(paths):assert paths[0][0]=='/ezviz_app/static'
    hass.http=types.SimpleNamespace(register_view=lambda v:None,async_register_static_paths=static)
    hass.bus=types.SimpleNamespace(async_listen_once=lambda e,f:None)
    await m.async_setup(hass,{});assert len(hass.commands)==8
    a=Entry('a',['CAM1111','CAM2222']);b=Entry('b',['CAM3333'])
    await m.async_setup_entry(hass,a);await m.async_setup_entry(hass,b)
    sessions=list(hass.data[m.DOMAIN].values());assert len(sessions)==3
    s1,s2,s3=sessions;assert s1.entry.account_session is s2.entry.account_session is hass.data[m.ACCOUNTS_KEY]['a'];assert s1.entry.account_session.token()==a.data['token'];assert s1.capability!=s2.capability
    assert [t[0] for t in timers]==['interval','later','interval','later'], timers
    s1.camera_entity=types.SimpleNamespace(entity_id='camera.a')
    class Controller:
        def __init__(self):self.calls=[]
        async def request(self,owner,d):self.calls.append((owner,d));return "idle" if d=="STOP" else "moving"
        async def close(self):return True
    s1.ptz=Controller()
    pmsg={'id':2,'entity_id':'camera.a','viewer':'viewer-1111111111111','direction':'RIGHT'}
    conn=Conn(False);await m._ptz(hass,conn,pmsg);assert conn.out[1][1]=='unauthorized' and not s1.ptz.calls
    conn=Conn(True);await m._ptz(hass,conn,pmsg);assert conn.out[0]=='result' and s1.ptz.calls[-1][1]=='RIGHT'
    conn=Conn(False);await m._ptz(hass,conn,{**pmsg,'direction':'STOP'});assert conn.out[0]=='result'
    conn=Conn(True);await m._ptz(hass,conn,{**pmsg,'entity_id':'camera.foreign'});assert conn.out[1][1]=='not_supported'
    conn=Conn(False);await m._quality(hass,conn,{'id':3,'entity_id':'camera.a','video_level':3});assert conn.out[1][1]=='unauthorized'
    conn=Conn(True);await m._quality(hass,conn,{'id':3,'entity_id':'camera.foreign'});assert conn.out[1][1]=='not_found'
    tmsg={'id':4,'entity_id':'camera.a','viewer':'viewer-1111111111111'}
    conn=Conn(False);await m._talk_start(hass,conn,tmsg);assert conn.out[1][1]=='unauthorized'
    conn=Conn(True);await m._talk_start(hass,conn,tmsg);assert conn.out[1][1]=='not_supported'
    conn=Conn(False);await m._talk_stop(hass,conn,tmsg);assert conn.out[0]=='result'
    msg={'id':1,'entity_id':'camera.a','mode':'webrtc','hevc':True,'viewer':'viewer-1111111111111'}
    conn=Conn(False);await m._prepare_playback(hass,conn,msg);assert conn.out[1][1]=='unauthorized'
    conn=Conn(True);await m._prepare_playback(hass,conn,{**msg,'entity_id':'camera.foreign'});assert conn.out[1][1]=='not_found'
    # Persisting a refreshed session must not reload the entry; options changes still do.
    reloads=[]
    async def reload(entry_id):reloads.append(entry_id);return False
    hass.config_entries.async_reload=reload
    await m._async_options_updated(hass,a);assert reloads==[]
    a.options={'devices':a.options['devices'][:1]};await m._async_options_updated(hass,a);assert reloads==['a']
    assert await m.async_unload_entry(hass,a);assert s1._closing and s2._closing and not s3._closing and list(hass.data[m.DOMAIN].values())==[s3]
    assert 'a' not in hass.data[m.ACCOUNTS_KEY] and timers.count(('stop',timers[0][1]))==1
    assert await m.async_unload_entry(hass,b);await hass.data[m.BRIDGE_KEY].close();assert not hass.data[m.DOMAIN]
    print('PASS: mock HA setup and WS registration, account-scoped camera sessions, shared auth data, permission denial, unknown entity denial, independent unload')
if __name__=='__main__':asyncio.run(main())
