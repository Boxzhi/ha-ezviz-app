"""Real encrypted stereo AAC + HEVC -> decoded stereo AAC/H.264 fMP4, no HA/cloud."""
from __future__ import annotations
import asyncio
import json
import re
import subprocess
import tempfile
import time
from pathlib import Path
import lifecycle_smoke as harness
from aac_startup_smoke import split_adts, encrypt_adts
from ezviz_app import stream as engine
from ezviz_app.const import CONF_VERIFY_CODE


async def main():
    with tempfile.TemporaryDirectory() as d:
        root=Path(d)
        vid=root/'input.hevc'; aud=root/'input-stereo.aac'
        subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y',
          '-f','lavfi','-i','testsrc2=size=320x180:rate=10',
          '-t','3.5','-c:v','libx265','-preset','ultrafast',
          '-x265-params','pools=1:frame-threads=1:log-level=error:keyint=20:repeat-headers=1',
          '-f','hevc',str(vid)],check=True)
        subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y',
          '-f','lavfi','-i','sine=frequency=880:sample_rate=16000:duration=3.5',
          '-filter_complex','[0:a]aformat=channel_layouts=stereo[a]',
          '-map','[a]','-c:a','aac','-ac','2','-b:a','48k','-f','adts',str(aud)],check=True)
        chunks=re.findall(rb'\x00\x00\x00\x01[^\x00]*(?:\x00(?!\x00\x00\x01)[^\x00]*)*',vid.read_bytes())
        video_aus=[];buf=[]
        for nal in chunks:
            buf.append(nal)
            ntype=(nal[4]>>1)&0x3f if len(nal)>5 else 64
            if ntype<=31:
                video_aus.append(b''.join(buf));buf=[]
        if buf and video_aus:video_aus[-1]+=b''.join(buf)
        assert len(video_aus)>=25
        pwd='TESTCODE'
        aud_aus=[encrypt_adts(x,pwd) for x in split_adts(aud.read_bytes())]
        events=[];t0=time.monotonic_ns()
        for i,chunk in enumerate(video_aus):
            t=i*.1
            events.append((t,('video',chunk,engine.RtpTime(int(i*.1*90000),90000,t0+int(t*1e9)))))
        for i,chunk in enumerate(aud_aus):
            t=i*1024/16000
            events.append((t,('audio',chunk,engine.RtpTime(i*1024,16000,t0+int(t*1e9)))))
        events.sort(key=lambda x:x[0])
        entry=type('Entry',(),{'data':{CONF_VERIFY_CODE:pwd},'options':{
                CONF_VERIFY_CODE:pwd,'audio_delivery_mode':'auto',
                'video_output_mode':'h264_compatible'}})()
        s=engine.CameraSession(object(),entry)
        s.media_ffmpeg_format='hevc';s.media_codec='hevc';s.media_transport='rtp'
        s.audio_codec='aac_hbr';s.audio_access_units=len(aud_aus)
        await asyncio.wait_for(s._check_aac_sample(b''.join(aud_aus[:24]),pwd),timeout=7)
        assert s.audio_decode_probe=='passed' and s.audio_verified_channels==2
        assert s.audio_decrypt_active is True
        async def frames():
            for _,item in events:
                await asyncio.sleep(.002)
                yield item
        s.frames=frames
        original=engine.find_session
        original_response=engine.web.StreamResponse
        try:
            engine.find_session=lambda *_:s
            engine.web.StreamResponse=harness.FakeResponse
            response=await asyncio.wait_for(engine.EzvizAppLiveView().get(harness.Request(s),'test'),timeout=22)
        finally:
            engine.find_session=original
            engine.web.StreamResponse=original_response
        assert response.written>10000
        assert s.recent_http_views[-1]['audio'] is True,s.recent_http_views
        assert s.audio_decrypted_aus>20,s.audio_decrypted_aus
        assert s.active_http_views==s.active_ffmpeg_processes==0
        out=root/'stereo.mp4';out.write_bytes(b''.join(response.chunks))
        probe=subprocess.run(['ffprobe','-v','error','-show_entries',
          'stream=codec_type,codec_name,channels','-of','json',str(out)],
          capture_output=True,text=True,check=True)
        streams=json.loads(probe.stdout)['streams']
        assert any(x.get('codec_type')=='audio' and x.get('codec_name')=='aac' and x.get('channels')==2 for x in streams),streams
        assert any(x.get('codec_type')=='video' and x.get('codec_name')=='h264' for x in streams),streams
        print(json.dumps({'result':'PASS','audio_decrypted_aus':s.audio_decrypted_aus,'streams':streams,
                          'bytes':response.written,'close':s.last_http_close_reason},ensure_ascii=False))

if __name__=='__main__':
    asyncio.run(main())
