"""Actual loopback HTTP + FFmpeg media; simulated pinned go2rtc API. No cloud."""
from __future__ import annotations
import asyncio, json, subprocess, tempfile, types
from pathlib import Path
from aiohttp import web, ClientSession, ClientTimeout
import lifecycle_smoke as harness
from source_reopen_smoke import generate, events, configured
from codec_av_regression_smoke import generate_h264
from ezviz_app.go2rtc import Go2rtcBridge, BridgeError
from ezviz_app.const import DOMAIN

async def main():
    fixed={f'example_home_{n}':{'producers':[{'url':'xiaomi://dummy'}]} for n in ['ptz','fixed','dining','cateye']}
    streams=dict(fixed); methods=[]
    async def api(request):
        methods.append(request.method)
        if request.method=='GET':return web.json_response(streams)
        assert request.method=='PATCH';name=request.query['name'];source=request.query['src']
        assert name.startswith('ezviz_app_') and name not in fixed and name not in streams
        streams[name]={'producers':[{'url':source}]};return web.Response(status=200)
    app=web.Application();app.router.add_route('*','/api/streams',api)
    runner=web.AppRunner(app);await runner.setup();site=web.TCPSite(runner,'127.0.0.1',0);await site.start();port=site._server.sockets[0].getsockname()[1]
    hass=types.SimpleNamespace(data={DOMAIN:{}})
    bridge=Go2rtcBridge(hass,api=f'http://127.0.0.1:{port}/api/streams')
    v1=('user1','viewer-1111111111111');v2=('user2','viewer-2222222222222')
    try:
      with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp);hevc,audio=generate(root);h264,_=generate_h264(root)
        for idx,(codec,video,hevc_ok,expected) in enumerate([('h264',h264,True,'h264'),('hevc',hevc,True,'hevc'),('hevc',hevc,False,'h264')]):
            s=configured();s.entry.entry_id=f'camera-{idx}';s.hass=hass;s.media_codec=codec;s.media_ffmpeg_format=codec;s.entry.options['video_output_mode']='h264_balanced';hass.data[DOMAIN][s.entry.entry_id]=s
            async def frames():
                for _,item in events(video,audio,900000):
                    await asyncio.sleep(.002);yield item
            s.frames=frames
            result=await bridge.prepare(s,mode='webrtc',hevc=hevc_ok,viewer=v1)
            assert set(result)=={'stream','mode','compatible','quality_revision'} and s.capability not in str(result)
            alias=result['stream'];native=alias.removesuffix('_rtc');source=streams[native]['producers'][0]['url']
            http_url=source.removeprefix('ffmpeg:').split('#')[0]
            assert source==f'ffmpeg:{http_url}#video=copy#audio=copy#output=-f mpegts -#starttimeout=35#timeout=35'
            assert streams[alias]['producers'][0]['url']==f'ffmpeg:{native}#video=copy#audio=opus#timeout=35'
            other=await bridge.prepare(s,mode='mse',hevc=hevc_ok,viewer=v2);assert other['stream']==native
            # A second topology is bounded and registered without modifying either shared alias.
            original=dict(streams)
            repaired=await bridge.prepare(s,mode='webrtc',hevc=hevc_ok,viewer=v1,refresh_audio=True)
            fresh=repaired['stream'];fresh_native=fresh.removesuffix('_rtc')
            assert fresh!=alias and streams[fresh]['producers'][0]['url']==f'ffmpeg:{fresh_native}#video=copy#audio=opus#timeout=35'
            assert streams[fresh_native]['producers'][0]['url']==source
            assert all(streams[k]==v for k,v in original.items())
            n=len(streams);assert await bridge.prepare(s,mode='webrtc',hevc=hevc_ok,viewer=v1,refresh_audio=True)==repaired and len(streams)==n
            assert await bridge.prepare(s,mode='mse',hevc=hevc_ok,viewer=v2)==other
            try:await bridge.prepare(s,mode='webrtc',hevc=hevc_ok,viewer=('u3','viewer-3333333333333'),refresh_audio=True)
            except BridgeError as err:assert str(err)=='lease_expired'
            else:raise AssertionError('unleased audio refresh allowed')
            await bridge.keepalive(s,v1);await bridge.release(s,v1)
            assert bridge._active(s.entry.entry_id)
            async with ClientSession(timeout=ClientTimeout(total=25)) as client:
                async with client.get(http_url.split('?')[0]+'?auth=wrong') as response:assert response.status==404
                async with client.get(http_url,headers={'X-Forwarded-For':'127.0.0.1'}) as response:assert response.status==404
                async with client.get(http_url) as response:
                    assert response.status==200 and response.content_type=='video/mp2t',response.status
                    data=await response.read()
                assert data[0]==0x47 and len(data)%188==0
                out=root/f'{idx}.ts';out.write_bytes(data)
                meta=json.loads(subprocess.run(['ffprobe','-v','error','-show_entries','stream=codec_name,codec_type,width,height','-of','json',str(out)],check=True,capture_output=True,text=True).stdout)['streams']
                vid=next(x for x in meta if x['codec_type']=='video');aud=next(x for x in meta if x['codec_type']=='audio');assert vid['codec_name']==expected and (vid['width'],vid['height'])==(320,180) and aud['codec_name']=='aac',meta
                diag=s.recent_http_views[-1];assert (diag['output_sps_width'],diag['output_sps_height'])==(320,180) and diag['output_sps_count']>0,diag
                subprocess.run(['ffmpeg','-v','error','-xerror','-i',str(out),'-f','null','-'],check=True)
                # Actual audio conversion by FFmpeg, copy source video, verify decode.
                opus=root/f'{idx}.mkv';subprocess.run(['ffmpeg','-v','error','-y','-i',str(out),'-c:v','copy','-c:a','libopus','-application','lowdelay',str(opus)],check=True)
                opmeta=json.loads(subprocess.run(['ffprobe','-v','error','-show_entries','stream=codec_name','-of','json',str(opus)],check=True,capture_output=True,text=True).stdout)['streams'];assert {x['codec_name'] for x in opmeta}=={expected,'opus'}
                await bridge.release(s,v2)
                async with client.get(http_url) as response:assert response.status==404
            assert s.active_http_views==s.active_ffmpeg_processes==0 and not bridge._media_tasks
            # Cancel-before-prepare and unknown-name collision must fail closed.
            try:await bridge.prepare(s,mode='mse',hevc=hevc_ok,viewer=v1)
            except BridgeError as err:assert str(err)=='viewer_cancelled'
            else:raise AssertionError('cancelled viewer registered')
            streams[native]={'producers':[{'url':'http://other.invalid/foreign'}]}
            try:await bridge.prepare(s,mode='mse',hevc=hevc_ok,viewer=('u3','viewer-3333333333333'))
            except BridgeError as err:assert str(err)=='stream_name_conflict'
            else:raise AssertionError('foreign source overwritten')
            hass.data[DOMAIN].pop(s.entry.entry_id);await bridge.revoke(s.entry.entry_id)
            print(f'PASS {codec} -> {expected}+AAC TS, FFmpeg Opus conversion, lease sharing/deny/revoke, conflict')
      assert all(streams[k]==v for k,v in fixed.items()) and set(methods)=={'GET','PATCH'}
      print('PASS all four existing streams unchanged; no PUT, DELETE, restart, or config rewrite')
    finally:
      await bridge.close();await runner.cleanup()

if __name__=='__main__':asyncio.run(main())
