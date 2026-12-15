"""Same-response RTP AV reopen: real FFmpeg, synthetic camera cut, bounded failure."""
from __future__ import annotations
import asyncio
import json
import re
import subprocess
import tempfile
import time
import types
from pathlib import Path
from unittest.mock import patch
import lifecycle_smoke as harness
from aac_startup_smoke import split_adts
from ezviz_app import stream as engine
from ezviz_app.cn_av_mux import SingleInputTsMux, RtpTime


def generate(root):
    video, audio = root/'source.h265', root/'source.aac'
    subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y', '-f','lavfi','-i','testsrc2=size=320x180:rate=10','-t','6','-c:v','libx265','-preset','ultrafast','-x265-params','pools=1:frame-threads=1:log-level=error:keyint=10:repeat-headers=1:bframes=0','-f','hevc',str(video)],check=True)
    subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y','-f','lavfi','-i','sine=frequency=440:sample_rate=16000','-t','6','-c:a','aac','-ac','1','-b:a','32k','-f','adts',str(audio)],check=True)
    raw=video.read_bytes();starts=list(re.finditer(rb'\x00\x00(?:\x00)?\x01',raw))
    aus=[];buf=[]
    for i,match in enumerate(starts):
        nal=raw[match.start():starts[i+1].start() if i+1<len(starts) else len(raw)]
        buf.append(b'\x00\x00\x00\x01'+raw[match.end():starts[i+1].start() if i+1<len(starts) else len(raw)])
        if (raw[match.end()]>>1)&0x3f <=31:
            aus.append(b''.join(buf));buf=[]
    assert len(aus)==60,len(aus)
    return aus,split_adts(audio.read_bytes())


def events(video,audio,start_tick=0):
    t0=time.monotonic_ns();all_events=[]
    for i,nal in enumerate(video):
        t=i/10;all_events.append((t,('video',nal,RtpTime((start_tick+i*9000)&0xffffffff,90000,t0+int(t*1e9)))))
    for i,adts in enumerate(audio):
        t=i*1024/16000;all_events.append((t,('audio',adts,RtpTime((start_tick+i*1024)&0xffffffff,16000,t0+int(t*1e9)))))
    return sorted(all_events,key=lambda v:v[0])


def configured():
    entry=types.SimpleNamespace(data={},options={'video_output_mode':'h264_compatible','audio_delivery_mode':'auto'})
    s=engine.CameraSession(object(),entry)
    s.media_ffmpeg_format='hevc';s.media_codec='hevc';s.media_transport='rtp'
    s.audio_codec='aac_hbr';s.audio_sample_rate=16000;s.audio_verified_channels=1;s.audio_decode_probe='passed';s.audio_access_units=100
    s.source_video_width=320;s.source_video_height=180
    return s


async def main():
    m=SingleInputTsMux(audio=True)
    m.feed('video',b'v',RtpTime(0xffff0000,90000,0));m.feed('audio',b'a',RtpTime(100,16000,1000000))
    m.feed('video',b'v',RtpTime(0xfffff000,90000,1000000000)); before=max(m.last_video_pts,m.last_audio_pts)
    continuity=dict(m.counter);m.rebase_source();m.feed('video',b'v',RtpTime(12,90000,10_000_000_000));m.feed('audio',b'a',RtpTime(7,16000,10_020_000_000))
    assert m.last_video_pts>before and m.last_audio_pts>=m.last_video_pts
    assert m.counter[0]==(continuity[0]+1)%16
    with tempfile.TemporaryDirectory() as d:
        root=Path(d);video,audio=generate(root)
        for incompatible in (False,True):
            s=configured();calls=0;closed=0
            async def frames():
                nonlocal calls,closed
                calls+=1;current=calls
                try:
                    if current==2 and incompatible:
                        s.audio_verified_channels=2
                    for _,item in events(video,audio, 900000 if current==1 else 7):
                        await asyncio.sleep(.002)
                        yield item
                    if current==1:
                        # A real established producer ended after the first bytes
                        # of the response were written, not a startup failure.
                        until=asyncio.get_running_loop().time()+8
                        while not any(t.first_http_write_ms is not None for t in s.http_views.values()):
                            if asyncio.get_running_loop().time()>until:raise AssertionError('never wrote initial media')
                            await asyncio.sleep(.02)
                        s._source_cut_count+=1;s._source_cut_reason='source_eof'
                finally:closed+=1
            s.frames=frames
            with patch.object(engine,'find_session',lambda *_:s),patch.object(engine.web,'StreamResponse',harness.FakeResponse),patch.object(engine,'_SOURCE_REOPEN_DELAY',.01):
                resp=await asyncio.wait_for(engine.EzvizAppLiveView().get(harness.Request(s),'test'),timeout=25)
            trace=s.recent_http_views[-1]
            assert calls==2 and closed==2,(calls,closed,trace)
            assert s.active_http_views==0 and s.active_ffmpeg_processes==0 and s._resume_readers==0,trace
            assert trace['source_reopen_attempts']==1,trace
            assert trace['source_reopen_state']==('failed' if incompatible else 'resumed'),trace
            assert trace['source_reopen_successes']==(0 if incompatible else 1),trace
            out=root/('incompatible.mp4' if incompatible else 'reopened.mp4');out.write_bytes(b''.join(resp.chunks))
            result=subprocess.run(['ffprobe','-v','error','-count_frames','-show_entries','stream=codec_type,codec_name,nb_read_frames,duration','-of','json',str(out)],check=True,capture_output=True,text=True)
            streams=json.loads(result.stdout)['streams'];v=next(x for x in streams if x['codec_type']=='video');a=next(x for x in streams if x['codec_type']=='audio')
            assert v['codec_name']=='h264' and a['codec_name']=='aac',streams
            frames_out=int(v['nb_read_frames']);assert frames_out>=(50 if incompatible else 100),streams
            if not incompatible:
                result=subprocess.run(['ffprobe','-v','error','-select_streams','v:0','-show_entries','packet=dts_time','-of','csv=p=0',str(out)],check=True,capture_output=True,text=True)
                dts=[float(x) for x in result.stdout.splitlines() if x.strip()]
                assert all(b>a for a,b in zip(dts,dts[1:])),dts
            print(json.dumps({'case':'incompatible' if incompatible else 'successful','frames':frames_out,'reopen':trace['source_reopen_state'],'attempts':calls,'ffmpeg_count':s.peak_ffmpeg_processes,'bytes':resp.written}))
        s=configured();trace=s._begin_http_view();trace.phase='streaming';trace.first_http_write_ms=1;s._source_cut_count=1
        s.cloud_http_status=401;assert not engine._reserve_source_reopen(s,trace,0)
        s.cloud_http_status=None;s._closing=True;assert not engine._reserve_source_reopen(s,trace,0)
        s._closing=False
        for _ in range(engine._SOURCE_REOPEN_LIMIT):assert engine._reserve_source_reopen(s,trace,0)
        assert not engine._reserve_source_reopen(s,trace,0) and trace.source_reopen_state=='budget_exhausted'
        print('PASS: compact timestamp epoch, repeated TS tables, same fMP4 response, incompatible AAC, authentication, unload, reconnect budget')

if __name__=='__main__':asyncio.run(main())
