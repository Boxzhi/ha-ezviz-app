"""HA-free, credential-free HTTP lifecycle smoke test for EZVIZ App.

Run from the package root: python offline_tests/lifecycle_smoke.py
Requires aiohttp and a local ffmpeg binary. Does not connect to EZVIZ or HA.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import time
import subprocess
import sys
import tempfile
import types
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
INTEGRATION = ROOT / 'custom_components' / 'ezviz_app'
sys.path.insert(0, str(ROOT))

# Import only the stream engine, bypassing Home Assistant integration init.
ha = types.ModuleType('homeassistant')
components = types.ModuleType('homeassistant.components')
ha_ffmpeg = types.ModuleType('homeassistant.components.ffmpeg')
ha_ffmpeg.get_ffmpeg_manager = lambda _hass: types.SimpleNamespace(binary='ffmpeg')
ha_http = types.ModuleType('homeassistant.components.http')
ha_http.HomeAssistantView = type('HomeAssistantView', (), {})
helpers = types.ModuleType('homeassistant.helpers')
helpers_http = types.ModuleType('homeassistant.helpers.http')
helpers_http.KEY_HASS = '__hass__'
package = types.ModuleType('ezviz_app')
package.__path__ = [str(INTEGRATION)]
for key, mod in {
    'homeassistant': ha, 'homeassistant.components': components,
    'homeassistant.components.ffmpeg': ha_ffmpeg,
    'homeassistant.components.http': ha_http,
    'homeassistant.helpers': helpers,
    'homeassistant.helpers.http': helpers_http,
    'ezviz_app': package,
}.items():
    sys.modules[key] = mod
engine = importlib.import_module('ezviz_app.stream')


class FakeResponse:
    mode = 'normal'
    written = 0

    def __init__(self, headers=None):
        self.headers = headers
        self.content_type = ''
        self.written = 0
        self.chunks = []

    async def prepare(self, request):
        return self

    async def write(self, data):
        if self.mode == 'blocked':
            await asyncio.Future()
        if self.mode == 'disconnected':
            raise ConnectionResetError('simulated client abort')
        self.written += len(data)
        self.chunks.append(bytes(data))


class Request:
    def __init__(self, session):
        self.app = {'__hass__': session.hass}
        self.query = {'auth': session.capability}
        self.remote = '127.0.0.1'
        self.headers = {'User-Agent': 'Lavf/61.1', 'Accept': 'video/mp4'}
        self.transport = types.SimpleNamespace(is_closing=lambda: False)


class FakeStdin:
    def write(self, chunk):
        pass

    async def drain(self):
        pass

    def close(self):
        pass

    def is_closing(self):
        return False


class FakeStdout:
    def __init__(self):
        self.first = True

    async def read(self, amount):
        if self.first:
            self.first = False
            return b'fake-media'
        await asyncio.Future()


class FakeStderr:
    async def readline(self):
        return b''


class FakeStalledProc:
    def __init__(self):
        self.stdin = FakeStdin()
        self.stdout = FakeStdout()
        self.stderr = FakeStderr()
        self.returncode = None
        self.stopped = asyncio.Event()

    async def wait(self):
        await self.stopped.wait()
        return self.returncode

    def terminate(self):
        self.returncode = -15
        self.stopped.set()

    def kill(self):
        self.returncode = -9
        self.stopped.set()


async def main():
    summary = {}
    binary_sample = Path(tempfile.mkdtemp()) / 'input.h264'
    subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
                    '-f','lavfi','-i','testsrc2=size=320x180:rate=10',
                    '-t','2','-c:v','libx264','-preset','ultrafast','-g','10',
                    '-f','h264',str(binary_sample)], check=True)
    data = binary_sample.read_bytes()

    def session_factory(forever=False, delayed=False):
        entry = types.SimpleNamespace(data={}, options={'audio_delivery_mode':'video_only',
                    'video_output_mode':'h264_compatible'})
        s = engine.CameraSession(object(), entry)
        s.media_ffmpeg_format = 'h264'
        s.media_codec = 'h264'
        s.media_transport = 'h264'
        s._got_video = True
        async def samples():
            if delayed:
                await asyncio.sleep(300)
            yield ('video', data[:2000], None)
            if forever:
                while True:
                    await asyncio.sleep(.02)
                    yield ('video', data[2000:5000], None)
            for i in range(2000, len(data), 2048):
                await asyncio.sleep(.001)
                yield ('video', data[i:i+2048], None)
        s.frames = samples
        return s

    original_response = engine.web.StreamResponse
    original_lookup = engine.find_session
    view = engine.EzvizAppLiveView()

    try:
        engine.web.StreamResponse = FakeResponse

        # Normal playback and no leaked FFmpeg / HTTP traces.
        s = session_factory()
        engine.find_session = lambda *_: s
        r = await asyncio.wait_for(view.get(Request(s), 'test'), timeout=12)
        assert r.written > 0, ('zero output',s.recent_http_views)
        assert s.active_http_views == s.active_ffmpeg_processes == 0
        assert s.recent_http_views[-1]['ffmpeg_stop'] in ('stdin_eof','natural_exit')
        summary['normal_video'] = {'bytes':r.written,'close':s.last_http_close_reason}
        # v0.3.16: one clock for each startup stage and shutdown phase.
        trace = s.recent_http_views[-1]
        assert trace['keyframe_ms'] is not None
        assert trace['audio_probe_ms'] >= trace['keyframe_ms']
        assert trace['ffmpeg_spawn_ms'] >= trace['audio_probe_ms']
        assert trace['encoder_first_byte_ms'] >= trace['ffmpeg_spawn_ms']
        assert trace['first_http_write_ms'] >= trace['encoder_first_byte_ms']
        assert trace['cleanup_ms'] is not None and trace['cleanup_ms'] >= trace['ffmpeg_exit_ms']
        assert trace['closed_at_utc'] and s.last_http_closed_at_utc == trace['closed_at_utc']
        assert s.last_http_cleanup_ms == trace['cleanup_ms']
        from collections import deque
        sample = engine.HttpViewTrace(99, asyncio.get_running_loop().time())
        t = asyncio.get_running_loop().time()
        sample.output_samples = deque([(t, 0), (t + 1, 102400), (t + 2, 204800)], maxlen=24)
        sample.last_output_at = t + 2
        assert sample.output_rate_kib_s(t+2.1) == 100.0
        assert sample.output_rate_kib_s(t+10) == 0.0
        summary['startup_and_shutdown_milestones'] = {
            'first_http_write_ms':trace['first_http_write_ms'],
            'cleanup_ms':trace['cleanup_ms'], 'last_close_at_utc':trace['closed_at_utc']}

        # v0.3.15: explicit source issuance and allowlisted HTTP provenance only.
        assert s.recent_http_views[-1]['client_family'] == 'libavformat'
        assert s.recent_http_views[-1]['http_accept_media'] is True
        assert s.recent_http_views[-1]['source_calls_seen'] == 0
        assert engine._safe_http_client_family('Mozilla/5.0 private-cookie-abc') == 'browser'
        assert engine._safe_http_client_family('SensitiveNonStandard-123') == 'other'
        s.note_stream_source()
        first = s._begin_http_view()
        second = s._begin_http_view()
        assert first.source_calls_seen == second.source_calls_seen == 1
        assert first.overlap_on_start == 0 and second.overlap_on_start == 1
        assert second.request_gap_s is not None and second.request_gap_s < 2
        assert first.source_last_age_s is not None and first.source_last_age_s < 2
        first.close_reason = 'request_cancelled'
        second.close_reason = 'request_cancelled'
        s._end_http_view(first)
        s._end_http_view(second)
        assert s.active_http_views == 0
        summary['source_and_overlap_correlation'] = {'sources':s.stream_source_calls,
            'second_overlap':second.overlap_on_start, 'family':'libavformat'}

        # Real HEVC + AAC -> H.264 + AAC/fMP4. Synthetic fixture proves that
        # the v0.3.13 AV pipeline still works without touching cloud decryptors.
        sample_hevc = binary_sample.with_suffix('.h265')
        sample_aac = binary_sample.with_suffix('.aac')
        subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y',
                        '-f','lavfi','-i','testsrc2=size=320x180:rate=10',
                        '-t','3.5','-c:v','libx265','-preset','ultrafast',
                        '-x265-params','pools=1:frame-threads=1:log-level=error:keyint=20:repeat-headers=1',
                        '-f','hevc',str(sample_hevc)], check=True)
        subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y',
                        '-f','lavfi','-i','sine=frequency=440:sample_rate=16000',
                        '-t','3.5','-c:a','aac','-b:a','32k','-f','adts',str(sample_aac)], check=True)
        chunks = re.findall(rb'\x00\x00\x00\x01[^\x00]*(?:\x00(?!\x00\x00\x01)[^\x00]*)*',sample_hevc.read_bytes())
        # Packetize contiguous Annex-B NALs as one input AU each time we see a VCL slice.
        video_aus=[]
        buf=[]
        for nal in chunks:
            buf.append(nal)
            ntype = (nal[4] >> 1) & 0x3f if len(nal)>5 else 64
            if ntype <= 31:
                video_aus.append(b''.join(buf))
                buf=[]
        if buf and video_aus:
            video_aus[-1] += b''.join(buf)
        assert len(video_aus)>=25, ('HEVC NAL packetizer',len(video_aus))
        aac = sample_aac.read_bytes()
        audio_aus=[]
        ix=0
        while ix+7<len(aac):
            n = ((aac[ix+3]&3)<<11)|(aac[ix+4]<<3)|(aac[ix+5]>>5)
            if n<8 or ix+n>len(aac):
                raise RuntimeError('bad synthetic ADTS fixture')
            audio_aus.append(aac[ix:ix+n])
            ix+=n
        assert len(audio_aus)>40
        events=[]
        t0=time.monotonic_ns()
        for i,nal in enumerate(video_aus):
            pts = int(i*.1*90000)
            events.append((i*.1, ('video',nal,engine.RtpTime(pts,90000,t0+int(i*.1*1e9)))))
        for i,adts in enumerate(audio_aus):
            clock = i*1024
            t = i*1024/16000
            events.append((t, ('audio',adts,engine.RtpTime(clock,16000,t0+int(t*1e9)))))
        events.sort(key=lambda v:v[0])
        av_session = session_factory()
        av_session.media_ffmpeg_format = 'hevc'
        av_session.media_codec = 'hevc'
        av_session.media_transport = 'rtp'
        av_session.audio_codec = 'aac_hbr'
        av_session.audio_decode_probe = 'passed'
        av_session.audio_verified_channels = 1
        av_session.audio_access_units = len(audio_aus)
        av_session.entry.options['audio_delivery_mode']='auto'
        async def frames_av():
            for _,item in events:
                await asyncio.sleep(.002)
                yield item
        av_session.frames = frames_av
        engine.find_session=lambda *_: av_session
        av_response = await asyncio.wait_for(view.get(Request(av_session),'test'),timeout=20)
        assert av_response.written>2000 and av_session.active_ffmpeg_processes == 0, av_session.recent_http_views
        assert av_session.recent_http_views[-1]['audio'] is True, av_session.recent_http_views
        mp4_fixture = binary_sample.with_name('transcoded.mp4')
        mp4_fixture.write_bytes(b''.join(av_response.chunks))
        probe = subprocess.run(['ffprobe','-v','error','-show_entries',
                     'stream=codec_type,codec_name','-of','json',str(mp4_fixture)],
                     capture_output=True,text=True,check=True)
        codecs={(x['codec_type'],x['codec_name']) for x in json.loads(probe.stdout)['streams']}
        assert ('video','h264') in codecs and ('audio','aac') in codecs, codecs
        summary['real_hevc_aac']={'bytes':av_response.written,'close':av_session.last_http_close_reason}

        # v0.3.17: AAC probe becoming ready after the first video keyframe
        # must be selected before committing the first response container.
        late_audio = session_factory()
        late_audio.media_ffmpeg_format = 'hevc'
        late_audio.media_codec = 'hevc'
        late_audio.media_transport = 'rtp'
        late_audio.audio_codec = 'not_detected'
        late_audio.audio_decode_probe = 'not_checked'
        late_audio.entry.options['audio_delivery_mode'] = 'auto'
        late_audio._task = asyncio.create_task(asyncio.sleep(2.5))
        async def frames_late():
            for i, (_, item) in enumerate(events):
                if i == 5:
                    await asyncio.sleep(.30)
                    late_audio.audio_codec = 'aac_hbr'
                    late_audio.audio_access_units = len(audio_aus)
                    late_audio.audio_decode_probe = 'passed'
                    late_audio.audio_verified_channels = 1
                await asyncio.sleep(.002)
                yield item
        late_audio.frames = frames_late
        engine.find_session = lambda *_: late_audio
        late_response = await asyncio.wait_for(view.get(Request(late_audio), 'test'), timeout=22)
        result_late = late_audio.recent_http_views[-1]
        assert result_late['audio'] is True, result_late
        assert result_late['audio_decision'] == 'verified_aac', result_late
        assert result_late['audio_wait_ms'] >= 280, result_late
        assert late_response.content_type == 'video/mp4', late_response.content_type
        late_file = binary_sample.with_name('late-aac.mp4')
        late_file.write_bytes(b''.join(late_response.chunks))
        late_probe = subprocess.run(['ffprobe','-v','error','-show_entries',
                      'stream=codec_type,codec_name','-of','json',str(late_file)],
                      capture_output=True,text=True,check=True)
        late_codecs = {(x['codec_type'],x['codec_name']) for x in json.loads(late_probe.stdout)['streams']}
        assert ('audio','aac') in late_codecs and ('video','h264') in late_codecs, late_codecs
        assert result_late['feed_end_reason'] == 'source_exhausted', result_late
        late_audio._task.cancel()
        await asyncio.gather(late_audio._task, return_exceptions=True)
        summary['late_aac_ready_before_container'] = {
            'wait_ms':result_late['audio_wait_ms'], 'decision':result_late['audio_decision'],
            'codecs': sorted(late_codecs)}

        # v0.3.22: the AAC verifier is actively checking at the 5.5s deadline;
        # allow a strictly capped grace period, then include real AAC/fMP4.
        grace_audio = session_factory()
        grace_audio.media_ffmpeg_format = 'hevc'
        grace_audio.media_codec = 'hevc'
        grace_audio.media_transport = 'rtp'
        grace_audio.audio_codec = 'aac_hbr'
        grace_audio.audio_decode_probe = 'checking'
        grace_audio.audio_access_units = len(audio_aus)
        grace_audio.entry.options['audio_delivery_mode'] = 'auto'
        grace_audio._task = asyncio.create_task(asyncio.sleep(11))
        async def frames_grace():
            for i, (_, item) in enumerate(events):
                if i == 4:
                    await asyncio.sleep(6.1)
                    grace_audio.audio_decode_probe = 'passed'
                    grace_audio.audio_verified_channels = 1
                await asyncio.sleep(.001)
                yield item
        grace_audio.frames = frames_grace
        engine.find_session = lambda *_: grace_audio
        grace_response = await asyncio.wait_for(view.get(Request(grace_audio),'test'),timeout=22)
        result_grace = grace_audio.recent_http_views[-1]
        assert result_grace['audio'] is True, result_grace
        assert result_grace['audio_decision'] == 'verified_aac', result_grace
        assert result_grace['audio_probe_grace_ms'] >= 300, result_grace
        assert result_grace['audio_wait_ms'] <= 7800, result_grace
        assert grace_response.content_type == 'video/mp4'
        grace_file = binary_sample.with_name('grace-aac.mp4')
        grace_file.write_bytes(b''.join(grace_response.chunks))
        grace_probe = subprocess.run(['ffprobe','-v','error','-show_entries',
                           'stream=codec_type,codec_name','-of','json',str(grace_file)],
                           capture_output=True,text=True,check=True)
        grace_codecs = {(x['codec_type'],x['codec_name']) for x in json.loads(grace_probe.stdout)['streams']}
        assert ('audio','aac') in grace_codecs and ('video','h264') in grace_codecs, grace_codecs
        grace_audio._task.cancel()
        await asyncio.gather(grace_audio._task, return_exceptions=True)
        summary['probe_grace_stereo_style'] = {'wait_ms': result_grace['audio_wait_ms'],
                                'audio':result_grace['audio'], 'codecs':sorted(grace_codecs)}

        # A camera with no detectable AAC still has a bounded, video-only path.
        no_audio = session_factory()
        no_audio.media_transport = 'rtp'
        no_audio.audio_codec = 'not_detected'
        no_audio.audio_decode_probe = 'not_checked'
        no_audio.entry.options['audio_delivery_mode'] = 'auto'
        no_audio._task = asyncio.create_task(asyncio.sleep(2.5))
        engine.find_session = lambda *_: no_audio
        no_audio_response = await asyncio.wait_for(view.get(Request(no_audio), 'test'), timeout=12)
        assert no_audio_response.written > 0
        assert no_audio_response.content_type == 'video/mp2t'
        assert no_audio.recent_http_views[-1]['audio_decision'] == 'aac_not_ready_at_deadline'
        no_audio._task.cancel()
        await asyncio.gather(no_audio._task, return_exceptions=True)
        summary['audio_absent_video_fallback'] = no_audio.last_http_close_reason

        # Cancellation during a shielded pre-read must close the generator
        # without leaving an anext task alive or leaking a request.
        midprobe = session_factory()
        midprobe.media_transport = 'rtp'
        midprobe.audio_codec = 'not_detected'
        midprobe.audio_decode_probe = 'not_checked'
        midprobe.entry.options['audio_delivery_mode'] = 'auto'
        midprobe._task = asyncio.create_task(asyncio.sleep(10))
        close_seen = asyncio.Event()
        async def frames_midprobe():
            try:
                yield ('video', data[:2000], None)
                await asyncio.sleep(10)  # no more input while AAC probe is waiting
            finally:
                close_seen.set()
        midprobe.frames = frames_midprobe
        engine.find_session = lambda *_: midprobe
        http_task = asyncio.create_task(view.get(Request(midprobe), 'test'))
        await asyncio.sleep(.35)
        assert midprobe.active_http_views == 1
        await asyncio.wait_for(midprobe.close(), timeout=4)
        assert close_seen.is_set() and http_task.done(), 'in-flight generator must be closed'
        assert midprobe.active_http_views == midprobe.active_ffmpeg_processes == 0
        summary['cancel_during_aac_wait'] = midprobe.last_http_close_reason

        # 301 is not an FFmpeg frame-limit in the untouched argument list.
        # Replay a 32-second / 320-frame H.264 elementary stream over HTTP.
        long_h264 = binary_sample.with_name('long-input.h264')
        subprocess.run(['ffmpeg', '-hide_banner','-loglevel','error','-y',
                        '-f','lavfi','-i','testsrc2=size=160x90:rate=10',
                        '-t','32','-c:v','libx264','-preset','ultrafast','-g','20',
                        '-f','h264',str(long_h264)],check=True)
        data_long = long_h264.read_bytes()
        long_session = session_factory()
        async def frames_long():
            yield ('video',data_long[:2000],None)
            for i in range(2000,len(data_long),4000):
                await asyncio.sleep(0)
                yield ('video',data_long[i:i+4000],None)
        long_session.frames = frames_long
        engine.find_session = lambda *_: long_session
        long_resp = await asyncio.wait_for(view.get(Request(long_session),'test'),timeout=18)
        long_ts = binary_sample.with_name('long-output.ts')
        long_ts.write_bytes(b''.join(long_resp.chunks))
        probe = subprocess.run(['ffprobe','-v','error','-count_frames',
                     '-select_streams','v:0','-show_entries','stream=nb_read_frames',
                     '-of','json',str(long_ts)],capture_output=True,text=True,check=True)
        frame_count = int(json.loads(probe.stdout)['streams'][0]['nb_read_frames'])
        assert frame_count>301, ('unexpected 301-frame cap',frame_count)
        summary['over_301_frames'] = frame_count

        # The actual H8 route is HEVC input -> libx264. Verify it can exceed
        # 301 output frames too, with the production-compatible profile.
        long_hevc = binary_sample.with_name('long-input.h265')
        subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y',
                        '-f','lavfi','-i','testsrc2=size=160x90:rate=10',
                        '-t','32','-c:v','libx265','-preset','ultrafast',
                        '-x265-params','pools=1:frame-threads=1:log-level=error:keyint=20',
                        '-f','hevc',str(long_hevc)],check=True)
        hevc_bytes=long_hevc.read_bytes()
        transcode_session=session_factory()
        transcode_session.media_ffmpeg_format='hevc'
        transcode_session.media_codec='hevc'
        async def frames_hevc():
            yield ('video',hevc_bytes[:5000],None)
            for i in range(5000,len(hevc_bytes),2000):
                await asyncio.sleep(0)
                yield ('video',hevc_bytes[i:i+2000],None)
        transcode_session.frames=frames_hevc
        engine.find_session=lambda *_: transcode_session
        transcode_resp=await asyncio.wait_for(view.get(Request(transcode_session),'test'),timeout=25)
        transcode_ts=binary_sample.with_name('long-transcode-output.ts')
        transcode_ts.write_bytes(b''.join(transcode_resp.chunks))
        probe=subprocess.run(['ffprobe','-v','error','-count_frames',
                      '-select_streams','v:0','-show_entries','stream=nb_read_frames,codec_name',
                      '-of','json',str(transcode_ts)],capture_output=True,text=True,check=True)
        record=json.loads(probe.stdout)['streams'][0]
        assert record['codec_name']=='h264' and int(record['nb_read_frames'])>301, record
        summary['hevc_to_h264_over_301'] = int(record['nb_read_frames'])

        # 2 local consumers are genuinely independent; both must finish.
        s = session_factory()
        engine.find_session = lambda *_: s
        result = await asyncio.wait_for(asyncio.gather(
            view.get(Request(s), 'test'), view.get(Request(s), 'test')), timeout=14)
        assert len(result)==2 and min(r.written for r in result)>0
        assert s.total_http_requests == 2
        assert s.active_http_views == s.active_ffmpeg_processes == 0
        summary['two_clients'] = {'peak_ffmpeg':s.peak_ffmpeg_processes,'requests':s.total_http_requests}

        # Response.write() blocks forever while the HTTP transport is still open.
        s = session_factory()
        engine.find_session = lambda *_: s
        FakeResponse.mode = 'blocked'
        with patch.object(engine, '_HTTP_WRITE_TIMEOUT', .25):
            await asyncio.wait_for(view.get(Request(s), 'test'), timeout=8)
        assert s.recent_http_views[-1]['close_reason'] == 'http_write_timeout',s.recent_http_views
        assert s.active_http_views == s.active_ffmpeg_processes == 0
        summary['downstream_backpressure'] = s.recent_http_views[-1]['close_reason']
        FakeResponse.mode = 'normal'

        # Frontend/client disconnect is distinguished from a natural stream end.
        s = session_factory()
        engine.find_session = lambda *_: s
        FakeResponse.mode = 'disconnected'
        await asyncio.wait_for(view.get(Request(s), 'test'), timeout=8)
        assert s.last_http_close_reason == 'client_disconnected'
        assert s.active_http_views == s.active_ffmpeg_processes == 0
        summary['client_disconnect'] = s.last_http_close_reason
        FakeResponse.mode = 'normal'

        # A genuine encoder stall with incoming data: first byte, then no stdout.
        s = session_factory(forever=True)
        engine.find_session = lambda *_: s
        proc = FakeStalledProc()
        async def fake_spawn(*args, **kwargs):
            return proc
        with patch.object(engine.asyncio, 'create_subprocess_exec', fake_spawn), \
             patch.object(engine, '_FFMPEG_OUTPUT_STALL_TIMEOUT', .3):
            await asyncio.wait_for(view.get(Request(s), 'test'), timeout=6)
        assert s.last_http_close_reason == 'encoder_stalled',s.recent_http_views
        assert s.active_http_views == s.active_ffmpeg_processes == 0
        assert proc.returncode is not None
        summary['stalled_encoder'] = s.last_http_close_reason

        # When the integration is unloaded, the waiting HTTP task is canceled.
        s = session_factory(delayed=True)
        engine.find_session = lambda *_: s
        task = asyncio.create_task(view.get(Request(s), 'test'))
        await asyncio.sleep(.05)
        assert s.active_http_views == 1
        await asyncio.wait_for(s.close(), timeout=4)
        assert task.done() and s.active_http_views == 0
        assert s.last_http_cancel_context is not None, 'cancel must snapshot state before teardown'
        assert s.last_http_cancel_context['origin'] == 'unknown_task_cancellation'
        assert s.last_http_cancel_context['task_cancel_pending'] is True
        assert s.recent_http_views[-1]['cancel_context'] is not None
        summary['unload_cancels_pending'] = s.last_http_close_reason

        # 5-second FPS must become exactly 0 once progress stops.
        tr = engine.HttpViewTrace(1, asyncio.get_running_loop().time()-30)
        now = asyncio.get_running_loop().time()
        tr.ffmpeg_start_at = now-30
        tr.frames = 301
        tr.frame_samples.append((now-12, 301))
        assert tr.recent_fps(now)==0, tr.recent_fps(now)
        summary['frozen_301_fps_5s'] = tr.recent_fps(now)
    finally:
        engine.web.StreamResponse = original_response
        engine.find_session = original_lookup
    print(json.dumps(summary,ensure_ascii=False,indent=2))


if __name__ == '__main__':
    asyncio.run(main())
