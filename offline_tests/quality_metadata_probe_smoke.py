"""Read-only CN camera-quality metadata tests: no HA, no network, no credentials."""
import importlib.util
from pathlib import Path

root = Path(__file__).resolve().parents[1] / 'custom_components/ezviz_app'
spec = importlib.util.spec_from_file_location('quality_probe', root/'cn_quality.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
probe=module.sanitized_quality_capabilities
resource={'resourceId':'cam-A','deviceSerial':'safe_A','localIndex':1}

# Device-provided mapping, deliberately not guessed from any static level table.
meta={'CHANNEL': {'cam-A': {'cameraId':'cam-A','deviceSerial':'safe_A','channelNo':1,'videoLevel':3,
  'videoQualityInfos':[
  {'videoLevel':4,'streamType':1,'videoQualityName':'极清'},
  {'videoLevel':3,'streamType':1,'videoQualityName':'超清'},
  {'videoLevel':2,'streamType':1,'videoQualityName':'高清'},
  {'videoLevel':1,'streamType':2,'videoQualityName':'标清'},
]}}}
r=probe(meta,resource,serial='safe_A',channel=1)
assert r=={'state':'available','source':'camera_infos','current_video_level':3,
 'quality_options':[
 {'video_level':4,'stream_type':1,'name':'极清'},
 {'video_level':3,'stream_type':1,'name':'超清'},
 {'video_level':2,'stream_type':1,'name':'高清'},
 {'video_level':1,'stream_type':2,'name':'标清'},
 ],'read_only':True,'switch_control':'not_verified'}
# No accidental static false mapping: vendor may report 标清 at 0.
meta['CHANNEL']['cam-A']['videoQualityInfos']=[{'videoLevel':0,'streamType':2,'videoQualityName':'标清'}]
assert probe(meta,resource,serial='safe_A',channel=1)['quality_options'][0]['video_level']==0
# No raw unknown vendor names or URLs leak into copy-able diagnostics.
meta['CHANNEL']['cam-A']['videoQualityInfos']=[{'videoLevel':3,'streamType':1,'videoQualityName':'sessionId=secret'}]
assert probe(meta,resource,serial='safe_A',channel=1)['quality_options']==[{'video_level':3,'stream_type':1,'name':'未标注'}]
# Never borrow another camera's quality list.
meta['CHANNEL']['cam-A']['deviceSerial']='other_device'
r=probe(meta,resource,serial='safe_A',channel=1)
assert r['state']=='camera_mismatch' and not r['quality_options']
# Invalid or absent metadata does not imply unsupported.
assert probe({},resource,serial='safe_A',channel=1)['state']=='not_reported'
assert probe({},resource,serial='other',channel=1)['state']=='resource_mismatch'
assert probe({'VIDEO_QUALITY':{'cam-A':[{'videoLevel':'4','streamType':'1','videoQualityName':'极清'}]}},resource,serial='safe_A',channel=1)['quality_options']==[{'video_level':4,'stream_type':1,'name':'极清'}]
# No boolean levels or unbounded odd string data; list capped.
meta={'CHANNEL':{'cam-A':{'cameraId':'cam-A','videoQualityInfos':
  [{'videoLevel':True,'streamType':2,'videoQualityName':'极清'}]+
  [{'videoLevel':i,'streamType':1,'videoQualityName':'高清'} for i in range(25)]}}}
r=probe(meta,resource,serial='safe_A',channel=1)
assert len(r['quality_options']) <= 12
assert all(type(o['video_level']) is int for o in r['quality_options'])
print('Quality metadata probe: PASS')

# Current level may be in resource while the list is in cameraInfos.
r=probe({'CHANNEL':{'cam-A':{'videoQualityInfos':[{'videoLevel':4,'videoQualityName':'极清'}]}}},{**resource,'videoLevel':4},serial='safe_A',channel=1)
assert r['current_video_level']==4 and r['quality_options'][0]['name']=='极清'
