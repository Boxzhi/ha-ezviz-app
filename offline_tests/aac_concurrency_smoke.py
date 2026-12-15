"""Concurrent real AAC validation, one child at a time, bounded transient retry and cancellation."""
from __future__ import annotations
import asyncio
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch
import lifecycle_smoke as harness
from aac_startup_smoke import split_adts, encrypt_adts
from ezviz_app import stream as engine
from ezviz_app.cn_media import RtpVideo


def session():
    return engine.CameraSession(object(), type('Entry',(),{'data':{},'options':{}})())


def sample(root, ch, encrypted):
    p=root/f'{ch}.aac'
    subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y','-f','lavfi','-i','sine=frequency=440:sample_rate=16000:duration=2.5','-c:a','aac','-ac',str(ch),'-b:a','48k','-f','adts',str(p)],check=True)
    frames=split_adts(p.read_bytes())[:24]
    return b''.join(encrypt_adts(f,'TESTCODE') if encrypted else f for f in frames)


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp);mono=sample(root,1,True);stereo=sample(root,2,False)
        orig=asyncio.create_subprocess_exec
        active=peak=0
        class Tracked:
            def __init__(self,proc):self.proc=proc
            @property
            def returncode(self):return self.proc.returncode
            async def communicate(self,data):
                nonlocal active
                try:
                    await asyncio.sleep(.06)
                    return await self.proc.communicate(data)
                finally:active-=1
            def kill(self):self.proc.kill()
            async def wait(self):return await self.proc.wait()
        async def spawn(*a,**kw):
            nonlocal active,peak
            proc=await orig(*a,**kw);active+=1;peak=max(peak,active);return Tracked(proc)
        a,b=session(),session()
        with patch.object(engine.asyncio,'create_subprocess_exec',side_effect=spawn):
            await asyncio.wait_for(asyncio.gather(a._check_aac_sample(mono,'TESTCODE'),b._check_aac_sample(stereo,None)),timeout=12)
        assert peak==1 and active==0
        assert a.audio_decode_probe==b.audio_decode_probe=='passed'
        assert a.audio_verified_channels==1 and b.audio_verified_channels==2
        assert a.audio_probe_queue_wait_ms+b.audio_probe_queue_wait_ms>=45
        print('real mono/stereo concurrent decode',a.audio_probe_attempt_history,b.audio_probe_attempt_history,'peak',peak)
        class Hung:
            returncode=None
            killed=False
            async def communicate(self,_):await asyncio.sleep(60)
            def kill(self):self.killed=True;self.returncode=-9
            async def wait(self):return self.returncode
        hung=Hung();calls=0
        async def transient(*a,**kw):
            nonlocal calls
            calls+=1
            if calls==1:return hung
            return await orig(*a,**kw)
        c=session()
        with patch.object(engine.asyncio,'create_subprocess_exec',side_effect=transient),patch.object(engine,'_AAC_HINT_TIMEOUT',.2):
            # First subprocess hangs; second performs real decode of the SAME sample.
            await asyncio.wait_for(c._check_aac_sample(mono,'TESTCODE'),timeout=8)
        assert hung.killed and calls==2 and c.audio_decode_probe=='passed',c.audio_probe_attempt_history
        assert c.audio_probe_retry_count==1 and [x['result'] for x in c.audio_probe_attempt_history]==['timeout','decoded']
        print('transient timeout recovery',c.audio_probe_attempt_history)
        gate=engine._aac_probe_gate();await gate.acquire()
        d=session();e=session()
        try:
            waiting=asyncio.create_task(d._check_aac_sample(mono,'TESTCODE'))
            await asyncio.sleep(.03);waiting.cancel()
            assert isinstance((await asyncio.gather(waiting,return_exceptions=True))[0],asyncio.CancelledError)
            # No decoder should spawn while the gate is held; queue timeout is explicit.
            with patch.object(engine,'_AAC_PROBE_BUDGET',.08),patch.object(engine.asyncio,'create_subprocess_exec') as never:
                await e._check_aac_sample(mono,'TESTCODE');never.assert_not_called()
            assert e.audio_decode_probe=='timeout' and e.audio_probe_error_category=='probe_queue_timeout'
            assert e.audio_probe_retry_count==0
        finally:gate.release()
        f=session();await asyncio.wait_for(f._check_aac_sample(mono,'TESTCODE'),timeout=8)
        assert f.audio_decode_probe=='passed' and not gate.locked()
        # Hard failures are not retried.
        g=session();await g._check_aac_sample(b'not adts','TESTCODE');assert g.audio_decode_probe!='passed' and g.audio_probe_retry_count==0
        # Strict fragment checks: one reason per rejected packet; orphan after gap.
        def packet(seq,ts,ssrc,nal):return b'\x80\x60'+seq.to_bytes(2,'big')+ts.to_bytes(4,'big')+ssrc.to_bytes(4,'big')+nal
        r=RtpVideo('h264',96)
        for a0,b0 in [((1,1,1),(3,1,1)),((5,1,1),(6,2,1)),((8,1,1),(9,1,2))]:
            assert not r.feed(packet(*a0,b'\x7c\x85abc'))
            assert not r.feed(packet(*b0,b'\x7c\x45def'))
        assert not r.feed(packet(10,1,1,b'\x7c\x45def'))
        assert r.drop_reasons=={'fragment_sequence_gap':1,'fragment_timestamp_mismatch':1,'fragment_ssrc_mismatch':1,'fragment_missing_start':1},r.drop_reasons
        assert r.dropped==4
        print('PASS queue timeout, queued cancellation, transient retry, hard failure, RTP categories')

if __name__=='__main__':asyncio.run(main())
