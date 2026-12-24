"""Mock App Session transactions and per-camera bridge lifecycle, no cloud."""
import asyncio
from types import SimpleNamespace
from unittest.mock import patch
import integration_lifecycle_smoke as h
from ezviz_app import cn_quality_control as q
from ezviz_app.cn_quality import mapped_stream

def snapshot(level=4):
    return {"state":"available","current_video_level":level,"quality_options":[
        {"video_level":4,"stream_type":1,"name":"极清"},
        {"video_level":3,"stream_type":1,"name":"超清"},
        {"video_level":1,"stream_type":2,"name":"均衡"}]}

assert mapped_stream(snapshot(1))==2
assert mapped_stream(snapshot(3))==1
assert mapped_stream(snapshot(),2) is None
conflict=snapshot()
conflict["quality_options"].append({"video_level":4,"stream_type":2,"name":"极清"})
assert mapped_stream(conflict,4) is None

class Client:
    def __init__(self,mode):
        self.mode=mode;self.level=4;self.posts=[];self.closed=False;self._session=self
    def post(self,url,**kwargs):
        self.posts.append((url,kwargs))
        assert url=="https://api.ys7.com/api/camera/setVideoLevel" and kwargs["allow_redirects"] is False
        assert kwargs["data"]=={"clientType":3,"sessionId":"fake","cameraId":"cam-A","deviceSerialNo":"CAM1","channelNo":1,"videoLevel":1}
        if self.mode=="reject":return SimpleNamespace(status_code=200,json=lambda:{"resultCode":-1})
        self.level=1
        if self.mode=="timeout":raise TimeoutError()
        return SimpleNamespace(status_code=200,json=lambda:{"resultCode":0})
    def close_session(self):self.closed=True

def run(mode,target):
    c=Client(mode)
    def read(client,serial,channel):
        assert client is c and serial=="CAM1" and channel==1
        return snapshot(c.level),"cam-A"
    with patch("ezviz_app.cn_client.make_cn_client",return_value=c),patch.object(q,"read_quality",side_effect=read),patch.object(q.time,"sleep"):
        r=q.quality_transaction({"session_id":"fake"},"CAM1",1,target)
    assert c.closed
    return r,c.posts

for mode in ("ok","timeout"):
    r,posts=run(mode,1);assert r["status"]=="changed" and r["snapshot"]["current_video_level"]==1 and len(posts)==1
r,posts=run("reject",1);assert r["status"]=="rejected" and len(posts)==1 and r["snapshot"]["current_video_level"]==4
for target,status in ((4,"unchanged"),(2,"unsupported"),(None,"read")):
    r,posts=run("ok",target);assert r["status"]==status and not posts

async def lifecycle():
    m=h.m
    entry=h.Entry("a",["CAM1111"])
    rt=m.camera_runtime_entry(entry,entry.options["devices"][0])
    hass=SimpleNamespace(data={m.DOMAIN:{}})
    async def executor(f,*args):return result
    hass.async_add_executor_job=executor
    s=m.CameraSession(hass,rt);hass.data[m.DOMAIN][rt.entry_id]=s
    s.cloud_quality_snapshot=snapshot(4);s.vtm_stream_index=1
    bridge=m.Go2rtcBridge(hass);hass.data[m.BRIDGE_KEY]=bridge
    other=("other","u","viewer-2222222222222")
    owner=(rt.entry_id,"u","viewer-1111111111111")
    bridge._leases={other:1e20,owner:1e20}
    calls=[]
    async def reset():calls.append("reset")
    s.reset_quality_source=reset
    result={"status":"unchanged","snapshot":snapshot(4)}
    out=await m._quality_run(hass,s,4);assert out["revision"]==0 and not calls
    result={"status":"read","snapshot":snapshot(1)}
    out=await m._quality_run(hass,s,None);assert s.cloud_quality_snapshot["current_video_level"]==4 and not calls
    result={"status":"changed","snapshot":snapshot(1)}
    out=await m._quality_run(hass,s,1)
    assert out["revision"]==1 and calls==["reset"] and not s.quality_switching
    assert owner not in bridge._leases and other in bridge._leases
    assert s.cloud_quality_snapshot["current_video_level"] is None
    await bridge.close()
asyncio.run(lifecycle())
print("PASS quality transaction: exact form, one POST, lost response readback, rejection, no-op, unsupported, mapping, isolated lease reset")


def native_mapping():
    from ezviz_app import cn_native_url as n
    from ezviz_app.cn_vtm import CNVTMProfile
    resource={"resourceId":"cam-A","deviceSerial":"CAM1","localIndex":1}
    payload={"resourceInfos":[resource],"VTM":{"cam-A":{}},
        "CHANNEL":{"cam-A":{"cameraId":"cam-A","deviceSerial":"CAM1","channelNo":1,"videoLevel":1,
            "videoQualityInfos":[{"videoLevel":1,"streamType":2,"videoQualityName":"均衡"}]}}}
    profile=CNVTMProfile(1,1,1,"resource_vtm","app_session","android_2026","plain","login_ios")
    def url(vtm,serial,channel,stream_index,*args,**kwargs):
        return str(stream_index)
    with patch.object(n,"get_cn_resources_with_http_500_probes",return_value=payload), \
         patch.object(n,"resolve_stream_biz_url",return_value=("", "none")), \
         patch.object(n,"_get_session_bound_stream_token",return_value="fake"), \
         patch.object(n,"build_native_stream_url",side_effect=url), \
         patch.object(n,"prepare_cn_stream_url"), \
         patch.object(n,"detect_image_encryption",return_value="off"), \
         patch("ezviz_app.cn_app_transport.CNAppWireStream",side_effect=lambda url,**kw:SimpleNamespace(url=url)):
        c=SimpleNamespace(_ezviz_auto_quality_stream=True)
        s=n.open_native_app_stream(c,"CAM1",profile,timeout=1)
        assert s.url=="2" and s.ezviz_stream_index==2
        c._ezviz_auto_quality_stream=False
        s=n.open_native_app_stream(c,"CAM1",profile,timeout=1)
        assert s.url=="1" and s.ezviz_stream_index==1

        # Fresh play auto-promotes to highest advertised main-stream quality (e.g. 极清 level 4 -> stream 1).
        multi_payload={"resourceInfos":[resource],"VTM":{"cam-A":{}},
            "CHANNEL":{"cam-A":{"cameraId":"cam-A","deviceSerial":"CAM1","channelNo":1,"videoLevel":1,
                "videoQualityInfos":[
                    {"videoLevel":1,"streamType":2,"videoQualityName":"均衡"},
                    {"videoLevel":3,"streamType":1,"videoQualityName":"超清"},
                    {"videoLevel":4,"streamType":1,"videoQualityName":"极清"},
                ]}}}
        posts=[]
        class PromoHttp:
            def post(self,u,**kw):
                posts.append((u,kw))
                multi_payload["CHANNEL"]["cam-A"]["videoLevel"]=4
                return SimpleNamespace(status_code=200,json=lambda:{"resultCode":0})
        promo_client=SimpleNamespace(_ezviz_auto_quality_stream=True,_ezviz_prefer_max_quality=True,
                                     _ezviz_session_id="sid-1",_session=PromoHttp())
        with patch.object(n,"get_cn_resources_with_http_500_probes",return_value=multi_payload), \
             patch("ezviz_app.cn_quality_control.time.sleep"), \
             patch("ezviz_app.cn_quality_control.read_quality",return_value=(
                 {"state":"available","current_video_level":4,"quality_options":[
                     {"video_level":1,"stream_type":2,"name":"均衡"},
                     {"video_level":3,"stream_type":1,"name":"超清"},
                     {"video_level":4,"stream_type":1,"name":"极清"}]}, "cam-A")):
            promoted=n.open_native_app_stream(promo_client,"CAM1",profile,timeout=1)
            assert promoted.url=="1" and promoted.ezviz_stream_index==1
            assert promoted.ezviz_quality_snapshot["current_video_level"]==4 and len(posts)==1
native_mapping()
print("PASS native production auto stream selection, auto-highest promotion, and explicit diagnostic profile")
