"""No cloud/credentials: AAC probe ordering, real encrypted stereo decode, bounded tests."""
from __future__ import annotations
import asyncio
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
import lifecycle_smoke as harness
from ezviz_app import stream as engine


def split_adts(data: bytes) -> list[bytes]:
    ans=[]
    off=0
    while off+7<=len(data):
        n=((data[off+3]&3)<<11)|(data[off+4]<<3)|(data[off+5]>>5)
        assert 7<n<=8191 and off+n<=len(data)
        ans.append(data[off:off+n]);off+=n
    assert off==len(data)
    return ans


def encrypt_adts(frame: bytes, password: str) -> bytes:
    body=frame[7:]
    n=len(body)//16*16
    key=password.encode('utf8').ljust(16,b'\0')[:16]
    cipher=Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return frame[:7]+cipher.update(body[:n])+cipher.finalize()+body[n:]


async def main():
    assert engine._ordered_aac_candidates('code',None)[:2]==[('encrypted',1),('encrypted',2)]
    assert engine._ordered_aac_candidates('code',('encrypted',2))[0]==('encrypted',2)
    assert engine._ordered_aac_candidates(None,('encrypted',2))==[('clear',1),('clear',2)]
    assert engine._AUTO_AUDIO_READY_TIMEOUT == 5.5
    assert engine._AUTO_AUDIO_PROBE_GRACE <= 9
    assert engine._AAC_CANDIDATE_TIMEOUT <= 3
    assert engine._AAC_PROBE_BUDGET == 12
    password='TESTCODE'
    with tempfile.TemporaryDirectory() as d:
        path=Path(d)/'stereo.aac'
        subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y','-f','lavfi',
              '-i','sine=frequency=880:sample_rate=16000:duration=2.5',
              '-filter_complex','[0:a]aformat=channel_layouts=stereo[a]',
              '-map','[a]','-c:a','aac','-ac','2','-b:a','48k','-f','adts',str(path)],check=True)
        sample=b''.join(encrypt_adts(frame,password) for frame in split_adts(path.read_bytes())[:24])
        session=harness.engine.CameraSession(object(), type('Entry',(),{'data':{},'options':{}})())
        start=asyncio.get_running_loop().time()
        await asyncio.wait_for(session._check_aac_sample(sample,password),timeout=8)
        elapsed=asyncio.get_running_loop().time()-start
        assert session.audio_decode_probe=='passed', (session.audio_decode_probe,session.audio_probe_attempts_ms)
        assert session.audio_verified_channels==2, session.audio_verified_channels
        assert session._audio_probe_hint==('encrypted',2)
        assert session.audio_crypto_probe_mode=='encrypted_stereo'
        assert session.audio_probe_layout_hint=='encrypted_stereo', session.audio_probe_layout_hint
        assert list(session.audio_probe_attempts_ms)==['encrypted_stereo'],session.audio_probe_attempts_ms
        assert elapsed<5.5, (elapsed,session.audio_probe_attempts_ms)
        prev=dict(session.audio_probe_attempts_ms)
        start=asyncio.get_running_loop().time()
        await asyncio.wait_for(session._check_aac_sample(sample,password),timeout=5)
        cached_elapsed=asyncio.get_running_loop().time()-start
        assert list(session.audio_probe_attempts_ms)==['encrypted_stereo'],session.audio_probe_attempts_ms
        assert session.audio_decode_probe=='passed'
        # The same camera may switch mono/stereo between sessions. The fresh
        # decrypted AU votes must supersede the previous result, not reuse it.
        mono=Path(d)/'mono.aac'
        subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y',
              '-f','lavfi','-i','sine=frequency=440:sample_rate=16000:duration=2.5',
              '-c:a','aac','-ac','1','-b:a','32k','-f','adts',str(mono)],check=True)
        mono_sample=b''.join(encrypt_adts(frame,password) for frame in split_adts(mono.read_bytes())[:24])
        await asyncio.wait_for(session._check_aac_sample(mono_sample,password),timeout=6)
        assert session.audio_verified_channels==1
        assert session.audio_probe_layout_hint=='encrypted_mono'
        assert list(session.audio_probe_attempts_ms)==['encrypted_mono']
        assert session._audio_probe_hint==('encrypted',1)
        # The hint is only for ordering: a wrong hinted candidate cannot pass
        # without a fresh valid PCM decode (invalid sample never enables audio).
        session.audio_decode_probe='not_checked'
        await asyncio.wait_for(session._check_aac_sample(b'corrupted',password),timeout=8)
        assert session.audio_decode_probe!='passed'
        invalid_result=session.audio_decode_probe
        # A configuration unload while FFmpeg AAC probe is running must
        # terminate that child; no delayed decoder work after cancellation.
        class HungProbe:
            def __init__(self):
                self.returncode=None
                self.killed=False
            async def communicate(self,_):
                await asyncio.sleep(60)
            async def wait(self):
                return self.returncode
            def kill(self):
                self.killed=True
                self.returncode=-9
        hung=HungProbe()
        with patch.object(engine.asyncio,'create_subprocess_exec',return_value=hung):
            blocking=asyncio.create_task(session._check_aac_sample(sample,password))
            await asyncio.sleep(.05)
            blocking.cancel()
            outcome=await asyncio.gather(blocking,return_exceptions=True)
            assert isinstance(outcome[0],asyncio.CancelledError),outcome
            assert hung.killed and hung.returncode == -9
        print({'encrypted_stereo_first_probe_ms':round(elapsed*1000),
               'candidate_ms':prev,'hinted_probe_ms':round(cached_elapsed*1000),
               'invalid_probe':invalid_result})

if __name__=='__main__':
    asyncio.run(main())
