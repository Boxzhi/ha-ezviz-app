"""Real generated MPEG-TS SPS and matched metadata regressions, no cloud calls."""
import reauth_smoke as harness
from ezviz_app.cn_client import camera_metadata
from ezviz_app.config_flow import device_label, preferred_name
from ezviz_app.cn_source_video import SourceVideoProbe, TsOutputDimensions
import subprocess, tempfile
from pathlib import Path

payload={'resources':[{'deviceSerial':'TEST1234','resourceId':'r1','deviceName':'TEST1234'},{'deviceSerial':'TEST5678','resourceId':'r2'}],
 'deviceInfos':{'TEST1234':{'deviceSerial':'TEST1234','deviceName':'院子','deviceModel':'CS-EXAMPLE','firmwareVersion':'V1.2.3'},'TEST5678':{'deviceSerial':'OTHER','deviceName':'错误设备'}},
 'cameraInfos':[{'cameraId':'r2','deviceSerial':'OTHER','cameraName':'错误通道'}]}
a,b=camera_metadata(payload)
assert a=={'serial':'TEST1234','name':'院子','model':'CS-EXAMPLE','sw_version':'V1.2.3'},a
assert b=={'serial':'TEST5678','name':'萤石摄像头 · 5678'},b
assert device_label('TEST1234','TEST1234')=='TEST1234'
assert device_label('院子','TEST1234')=='院子 (TEST1234)'
assert preferred_name('TEST1234','TEST1234')=='萤石摄像头 · 1234'
print('PASS metadata identity, fallback, dedup label')
with tempfile.TemporaryDirectory() as tmp:
    for codec,enc,opts in [('hevc','libx265',['-x265-params','pools=1:frame-threads=1:log-level=error:repeat-headers=1:keyint=5']),('h264','libx264',['-x264-params','repeat-headers=1:keyint=5','-threads','1'])]:
        ts=TsOutputDimensions(codec); source=SourceVideoProbe(codec)
        for w,h in [(320,180),(640,360)]:
            path=Path(tmp)/f'{codec}-{w}.ts'; raw=Path(tmp)/f'{codec}-{w}.raw'
            subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y','-f','lavfi','-i',f'testsrc2=size={w}x{h}:rate=10','-t','1','-c:v',enc,*opts,'-f','mpegts',str(path)],check=True,timeout=25)
            subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y','-i',str(path),'-c:v','copy','-f',codec,str(raw)],check=True,timeout=15)
            import re
            for nal in re.split(rb'\x00\x00(?:\x00)?\x01',raw.read_bytes())[1:]:
                if nal: source.observe(nal,0)
            data=path.read_bytes()
            for i in range(0,len(data),751):ts.feed(data[i:i+751])
            assert (ts.width,ts.height)==(w,h),(codec,ts.width,ts.height)
            assert (source.width,source.height)==(w,h)
        assert source.dimension_changes==1 and ts.changes==1,(source.dimension_changes,ts.changes)
        source.observe(b'\x42\x01' if codec=='hevc' else b'\x67',0)
        assert source.metrics()['width']==640
        print('PASS',codec,'dynamic source SPS and actual TS output SPS',ts.count)
