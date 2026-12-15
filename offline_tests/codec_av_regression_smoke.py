"""Real FFmpeg H264/AAC and HEVC/AAC RTP mux, H264 reopen and SPS diagnostics."""
from __future__ import annotations
import asyncio, json, re, subprocess, tempfile
from pathlib import Path
from unittest.mock import patch
import lifecycle_smoke as harness
from source_reopen_smoke import generate, events, configured
from ezviz_app import stream as engine
from ezviz_app.cn_av_mux import _pmt, mpeg_crc32
from ezviz_app.cn_source_video import parse_h264_sps_dimensions
from ezviz_app.cn_media import RtpVideo, MediaRouter
from ezviz_app.cn_video_profiles import get_video_profile

def generate_h264(root):
    path=root/'source.h264'
    subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y','-f','lavfi','-i','testsrc2=size=320x180:rate=10','-t','6','-c:v','libx264','-threads','1','-preset','ultrafast','-tune','zerolatency','-x264-params','keyint=10:min-keyint=10:scenecut=0:repeat-headers=1:bframes=0','-f','h264',str(path)],check=True)
    raw=path.read_bytes(); starts=list(re.finditer(rb'\x00\x00(?:\x00)?\x01',raw)); aus=[];buf=[];sps=None
    for i,match in enumerate(starts):
        nal=raw[match.end():starts[i+1].start() if i+1<len(starts) else len(raw)]
        if nal[0]&31==7:sps=nal
        buf.append(b'\x00\x00\x00\x01'+nal)
        if 1<=nal[0]&31<=5:aus.append(b''.join(buf));buf=[]
    assert len(aus)==60 and sps and parse_h264_sps_dimensions(sps)==(320,180)
    assert parse_h264_sps_dimensions(sps[:3]) is None
    return aus,sps

def packet(seq,ts,nal):
    return b'\x80\x60'+seq.to_bytes(2,'big')+ts.to_bytes(4,'big')+b'\x00\x00\x00\x01'+nal

async def main():
    for codec,typ in [('h264',0x1b),('hevc',0x24)]:
        pmt=_pmt(True,codec)
        assert pmt[12]==typ and pmt[17]==0x0f and mpeg_crc32(pmt)==0
    assert get_video_profile('source_copy') is None and get_video_profile('hevc_copy') is None
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp);hevc,audio=generate(root);h264,sps=generate_h264(root)
        r=RtpVideo('h264',96)
        r.feed(packet(1,0,sps));assert r.source_probe.metrics()['width']==320
        r.feed(packet(2,0,b'\x7c\x85abc'));r.feed(packet(4,0,b'\x7c\x45def'))
        r.feed(packet(5,0,b'\x7dabc'));r.feed(packet(6,0,b'\x78\x00\x10x'));r.feed(b'invalid')
        assert r.dropped==4 and r.drop_reasons=={'fragment_sequence_gap':1,'unsupported_nal_packetization':1,'invalid_aggregation':1,'invalid_rtp_header':1},r.drop_reasons
        router=MediaRouter(has_video_code=False);router.transport='rtp';router.rtp=r;router._sync_rtp_counts();router._feed_chosen(b'invalid');router._feed_chosen(packet(7,9000,sps));assert router.rtp_dropped==5 and sum(router.rtp_drop_reasons.values())==5
        for codec,mode,video,reopen in [('h264','h264_balanced',h264,True),('hevc','source_copy',hevc,False)]:
            s=configured();s.entry.options['video_output_mode']=mode;s.media_codec=codec;s.media_ffmpeg_format=codec;calls=0
            async def frames():
                nonlocal calls
                calls+=1;cur=calls
                for _,item in events(video,audio,900000 if cur==1 else 7):
                    await asyncio.sleep(.002);yield item
                if reopen and cur==1:
                    until=asyncio.get_running_loop().time()+8
                    while not any(t.first_http_write_ms is not None for t in s.http_views.values()):
                        assert asyncio.get_running_loop().time()<until,'no output';await asyncio.sleep(.02)
                    s._source_cut_count+=1;s._source_cut_reason='source_eof'
            s.frames=frames
            with patch.object(engine,'find_session',lambda *_:s),patch.object(engine.web,'StreamResponse',harness.FakeResponse),patch.object(engine,'_SOURCE_REOPEN_DELAY',.01):
                response=await asyncio.wait_for(engine.EzvizAppLiveView().get(harness.Request(s),'test'),timeout=30)
            trace=s.recent_http_views[-1];assert trace['audio'] and trace['fallbacks']==0 and s.output_mode==codec+'_copy',trace
            assert trace['attempt']==1 and trace['prior_startup_attempts']==[] and trace['attempt_keyframe_ms'] is not None
            assert trace['source_reopen_successes']==int(reopen) and calls==1+int(reopen),trace
            assert s.active_http_views==s.active_ffmpeg_processes==0 and s.peak_ffmpeg_processes==1
            out=root/(codec+'.mp4');out.write_bytes(b''.join(response.chunks))
            streams=json.loads(subprocess.run(['ffprobe','-v','error','-count_frames','-show_entries','stream=codec_type,codec_name,codec_tag_string,width,height,nb_read_frames','-of','json',str(out)],capture_output=True,text=True,check=True).stdout)['streams'];v=next(x for x in streams if x['codec_type']=='video');a=next(x for x in streams if x['codec_type']=='audio')
            assert v['codec_name']==codec and (v['width'],v['height'])==(320,180) and a['codec_name']=='aac' and int(v['nb_read_frames'])>=60*(1+int(reopen))-2,streams
            if codec=='hevc':assert v['codec_tag_string']=='hvc1',v
            subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-xerror','-i',str(out),'-f','null','-'],check=True)
            print(json.dumps({'codec':codec,'video':v,'audio':a,'fallbacks':trace['fallbacks'],'reopens':trace['source_reopen_successes'],'first_http_ms':trace['first_http_write_ms']}))
        s=configured();seen=[]
        async def fake_once(request,session,*,trace,force_video_only):
            trace.attempt+=1;trace.attempt_offset_ms=int((asyncio.get_running_loop().time()-trace.started_at)*1000)
            seen.append(force_video_only);trace.keyframe_ms=trace.attempt_offset_ms+1;trace.audio_decision='verified_aac' if not force_video_only else 'forced_video_fallback'
            if not force_video_only:raise engine._AudioMuxStartupTimeout
            return harness.FakeResponse()
        with patch.object(engine,'find_session',lambda *_:s),patch.object(engine.EzvizAppLiveView,'_serve_once',side_effect=fake_once):
            await engine.EzvizAppLiveView().get(harness.Request(s),'test')
        t=s.recent_http_views[-1];assert seen==[False,True] and t['fallbacks']==1 and t['attempt_keyframe_ms']==1 and t['prior_startup_attempts'][0]['audio_decision']=='verified_aac',t
    print('PASS H264 SPS/crop, RTP discard categories, dynamic PMT/CRC, H264/HEVC AAC decode, H264 reconnect, fallback history')

if __name__=='__main__':asyncio.run(main())
