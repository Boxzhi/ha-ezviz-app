"""Chromium synthetic media, mocked HA/go2rtc transport. Optional actual installed
WebRTC Camera wrapper: EZVIZ_WEBRTC_CAMERA_JS=/path/to/webrtc-camera.js.
No real cloud login, ICE or go2rtc server is simulated as verified."""
from pathlib import Path
from playwright.sync_api import sync_playwright
import os, shutil, base64
root=Path(__file__).resolve().parents[1]/'custom_components/ezviz_app/frontend'
BASE=r'''
window.opened=[]; window.closedStreams=[];
function startSynthetic(host, v){
  const canvas=document.createElement('canvas');canvas.width=320;canvas.height=180;
  const ctx=canvas.getContext('2d');let n=0;
  host._interval=setInterval(()=>{ctx.fillStyle='#235478';ctx.fillRect(0,0,320,180);ctx.fillStyle='white';ctx.fillText(String(++n),20,20);},50);
  v.srcObject=canvas.captureStream(20);v.play().catch(()=>{});
}
function stopSynthetic(host,v){clearInterval(host._interval);if(v){v.srcObject?.getTracks().forEach(t=>t.stop());v.srcObject=null;}}
class VideoRTC extends HTMLElement {
 constructor(){super();this.pcConfig={iceServers:[]};this.pc=null;this.ws=null;this.video=null;this.onmessage={};}
 oninit(){this.video=document.createElement('video');this.video.playsInline=true;this.video.autoplay=true;}
 connectedCallback(){if(!this.video)this.oninit();this.onconnect();}
 disconnectedCallback(){this.ondisconnect();}
 onconnect(){opened.push({url:this.config.url,mode:this.mode,signed:this.wsURL.includes('authSig=')});this.ws={readyState:1};this.pc=this.mode==='webrtc'?{connectionState:'connected'}:null;startSynthetic(this,this.video);return true;}
 ondisconnect(){if(this.ws)closedStreams.push(this.config.url);this.ws=null;this.pc=null;stopSynthetic(this,this.video);}
}
class FakeHLS extends HTMLElement {
 constructor(){super();this.attachShadow({mode:'open'});this.v=document.createElement('video');this.v.playsInline=true;this.shadowRoot.append(this.v);}
 connectedCallback(){this.v.muted=this.muted;startSynthetic(this,this.v);}
 disconnectedCallback(){stopSynthetic(this,this.v);}
}customElements.define('ha-hls-player',FakeHLS);
'''
MOCK=r'''
class WebRTCCamera extends VideoRTC {
 setConfig(c){this.config=c;this.mode=c.mode;}
 set hass(h){this._hass=h;}get hass(){return this._hass;}
 oninit(){super.oninit();this.attachShadow({mode:'open'});this.shadowRoot.innerHTML='<span class="status"></span>';this.shadowRoot.append(this.video);this.video.muted=this.config.muted;}
 setStatus(mode,status){if(this.shadowRoot)this.shadowRoot.querySelector('.status').textContent=status||'';}
}customElements.define('webrtc-camera',WebRTCCamera);
'''
SETUP=r'''() => {
 const mk=(id,serial)=>({entity_id:id,state:'idle',attributes:{ezviz_app_integration_version:'1.5.1',ezviz_app_device_serial:serial,ezviz_app_device_channel:1}});
 window.calls=[];window.deferred={};window.policy={};
 window.h={states:{'camera.a':mk('camera.a','TEST0001'),'camera.b':mk('camera.b','TEST0002'),'camera.c':mk('camera.c','TEST0003'),'camera.d':mk('camera.d','TEST0004'),'sensor.a':mk('sensor.a','TEST0001')},user:{is_admin:true},hassUrl:p=>'https://example.invalid'+p,callWS(m){calls.push({...m});if(m.type==='auth/sign_path')return Promise.resolve({path:m.path+'&authSig=mock'});if(m.type==='ezviz_app/prepare_playback'){let id=m.entity_id.split('.')[1];if(policy[id]==='defer')return new Promise(r=>deferred[id]=r);if(policy[id]?.includes(m.mode))return Promise.reject(Error('not_ready'));return Promise.resolve({stream:'ezviz_app_'+({a:'aaaa',b:'bbbb',c:'cccc',d:'dddd'}[id])+(m.refresh_audio?'_654321':'_123456')+(m.mode==='webrtc'?'_rtc':'')});}return Promise.resolve({});}};
 window.add=(serial)=>{const el=document.createElement('ezviz-camera-card');el.style.width='420px';el.setConfig({device_serial:serial,muted:true});document.body.append(el);el.hass=h;el._capabilities=()=>({rtc:true,mse:true,hevcRTC:true,hevcMSE:true});return el;};
 Object.assign(h.states['camera.a'].attributes,{ezviz_app_device_name:'屋前',ezviz_app_device_model:'CS-TEST-A'});Object.assign(h.states['camera.b'].attributes,{ezviz_app_device_name:'屋后',ezviz_app_device_model:'CS-TEST-B'});window.a=add('TEST0001');window.b=add('TEST0002');window.unknown=add('MISSING');
}'''
with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path=shutil.which('chromium'),headless=True,args=['--no-sandbox','--autoplay-policy=no-user-gesture-required'])
    page=browser.new_page(viewport={'width':900,'height':1600},accept_downloads=True)
    errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
    page.set_content('<html><body style="margin:0"></body></html>')
    # Offline browser: resolve only test image sources to bundled image bytes.
    # Real browser decodes images and applies SVG/CSS visibility rules.
    images={p.name:'data:image/webp;base64,'+base64.b64encode(p.read_bytes()).decode() for p in (root/'assets').glob('*.webp')}
    page.evaluate("""images=>{const desc=Object.getOwnPropertyDescriptor(HTMLImageElement.prototype,'src');Object.defineProperty(HTMLImageElement.prototype,'src',{configurable:true,get:desc.get,set(v){if(this.classList.contains('identity-image')){const n=v.split('/').pop();if(images[n])v=images[n];else if(n==='cloud-product.webp')v=images['ezviz-outdoor-ptz.webp'];else v='data:image/png;base64,invalid';}desc.set.call(this,v);}})}""",images)
    page.add_script_tag(content=BASE)
    native=os.environ.get('EZVIZ_WEBRTC_CAMERA_JS')
    page.add_script_tag(content=Path(native).read_text() if native else MOCK)
    page.add_script_tag(content=(root/'ezviz-camera-card.js').read_text())
    page.evaluate(SETUP)
    assert page.evaluate("a._defaultProductImage('屋后','CS-H8-V100-1J5WKFL').endsWith('ptz.webp')&&a._defaultProductImage('屋前','CS-H3-EXAMPLE').endsWith('bullet.webp')")
    page.wait_for_function("a._q('.identity-image').naturalWidth>0&&b._q('.identity-image').naturalWidth>0")
    assert page.evaluate("a._identityImage.endsWith('ezviz-outdoor-ptz.webp')&&b._identityImage.endsWith('ezviz-outdoor-bullet.webp')&&getComputedStyle(a._q('.identity-icon')).display==='none'&&getComputedStyle(b._q('.identity-icon')).display==='none'")
    page.evaluate("h.states['camera.a'].attributes.ezviz_app_product_image='https://localhost:8443/cloud-product.webp';a.hass=h")
    page.wait_for_function("a._identityImage.endsWith('cloud-product.webp')&&a._q('.identity-image').complete&&a._q('.identity-image').naturalWidth>0")
    assert page.evaluate("getComputedStyle(a._q('.identity-icon')).display==='none'")
    page.evaluate("h.states['camera.a'].attributes.ezviz_app_product_image='https://localhost:8443/missing-product.webp';a.hass=h")
    page.wait_for_function("a._identityImage.endsWith('ezviz-outdoor-ptz.webp')&&a._q('.identity-image').complete&&a._q('.identity-image').naturalWidth>0")
    assert page.evaluate("getComputedStyle(a._q('.identity-icon')).display==='none'")
    assert page.evaluate("a._config.entity==='camera.a'&&b._config.entity==='camera.b'&&a._diag.entity_id==='sensor.a'&&unknown._config===null")
    assert page.evaluate("a._q('.identity-name').textContent==='屋前'&&b._q('.identity-model').textContent==='CS-TEST-B'&&!a._q('.identity').hidden&&getComputedStyle(a._q('.identity-icon')).display==='none'&&a._q('.message').hidden&&a._q('.message').textContent===''&&getComputedStyle(a._q('.viewport')).backgroundColor==='rgb(3, 7, 10)'&&getComputedStyle(a._q('.main-button')).display!=='none'")
    # A denied cloud session must cancel an in-flight attempt without fallback.
    page.evaluate("""() => {
      const card=add('TEST0003'), attrs=h.states['camera.c'].attributes;
      policy.c='defer';card._begin();
      Object.assign(attrs,{ezviz_app_video_stage:'stream_error',ezviz_app_cloud_http_status:500});
      card.hass=h;
      if(!card._isPlaying)throw Error('500 alone must not block playback');
      attrs.ezviz_app_cloud_probe_state='needs_auth_verification';card.hass=h;
      if(card._isPlaying||!card._q('.message').textContent.includes('重新认证')||
          !card._q('.main-button').disabled)throw Error('authorization feedback');
      card._begin();
      if(calls.filter(x=>x.entity_id==='camera.c'&&x.type==='ezviz_app/prepare_playback').length!==1)
        throw Error('unexpected retry');
      deferred.c({stream:'ezviz_app_cccc_123456_rtc'});
      Object.assign(attrs,{ezviz_app_video_stage:'idle',ezviz_app_cloud_http_status:null,
                           ezviz_app_cloud_probe_state:'not_needed'});
      card.hass=h;
      if(card._q('.main-button').disabled||!card._q('.message').hidden)throw Error('stale auth');
      card.remove();delete policy.c;delete deferred.c;calls.length=0;
    }""")
    page.evaluate("unknown.remove();policy.b=['webrtc','mse'];a._begin();b._begin()")
    assert page.evaluate("a._q('.main-button').hidden&&getComputedStyle(a._q('.main-button')).display==='none'&&!a._q('.spinner').hidden&&getComputedStyle(a._q('.spinner')).display==='block'&&getComputedStyle(a._q('.overlay')).backgroundColor==='rgb(3, 7, 10)'&&a._q('.message').textContent==='正在加载...'")
    page.wait_for_function("a._ready&&b._ready",timeout=14000)
    assert page.evaluate("a._q('.identity').hidden&&a._q('.overlay').hidden&&b._q('.identity').hidden")
    assert page.evaluate("a._activePlayer==='webrtc'&&b._activePlayer==='hls'&&a._media.muted&&b._media.muted&&opened.every(x=>x.signed)")
    assert page.evaluate("Array.from(a.shadowRoot.querySelectorAll('#controls .control')).map(b=>b.id).join(',')==='fullscreen,screenshot,pip,quality,ptz,stop,talk,sound'")
    assert page.evaluate("!a._q('#quality').hidden&&!b._q('#quality').hidden&&a._q('#ptz').hidden&&b._q('#ptz').hidden&&!a._q('#sound').hidden&&!b._q('#sound').hidden")
    page.evaluate("""Object.assign(h.states['sensor.a'].attributes,{ezviz_app_camera_quality_state:'available',ezviz_app_camera_current_video_level:3,ezviz_app_camera_quality_options:[{video_level:3,name:'超清'},{video_level:4,name:'极清'}]});a.hass=h;b.hass=h""")
    assert page.evaluate("!a._q('#quality').hidden&&a._q('#quality').textContent==='超清'&&!b._q('#quality').hidden&&a._q('#quality').tagName==='BUTTON'&&b._q('#quality').textContent==='画质'")
    page.evaluate("h.states['sensor.a'].attributes.ezviz_app_camera_current_video_level=4;a.hass=h")
    assert page.evaluate("a._q('#quality').textContent==='极清'")
    assert page.evaluate("""() => {const badge=a._q('#quality');const observer=new MutationObserver(()=>{});observer.observe(badge,{attributes:true,childList:true,subtree:true});for(let i=0;i<10;i++){a._updateStatus();a.hass=h;}const changes=observer.takeRecords();observer.disconnect();return changes.length===0;}""")
    page.evaluate("h.states['sensor.a'].state='stream_error';a.hass=h")
    assert page.evaluate("a._q('#quality').textContent==='画质'&&!a._q('#quality').hidden")
    page.evaluate("h.states['sensor.a'].state='idle';a.hass=h")
    assert page.evaluate("a._q('#quality').textContent==='极清'&&!a._q('#quality').hidden")
    # New menu uses actual device options, with anchor center invariant at all widths.
    page.evaluate("""() => {
      const old=h.callWS.bind(h);
      window.qualityCalls=[];window.qRevision=0;
      h.states['camera.a'].attributes.ezviz_app_quality_revision=0;
      h.states['camera.b'].attributes.ezviz_app_quality_revision=0;
      a._qualityRevision=0;b._qualityRevision=0;
      h.callWS=m=>{
        if(m.type!=='ezviz_app/quality')return old(m);
        qualityCalls.push({...m});
        const snapshot={state:'available',current_video_level:m.video_level??4,quality_options:
          [{video_level:1,name:'均衡',stream_type:2},{video_level:2,name:'高清',stream_type:1},
           {video_level:3,name:'超清',stream_type:1},{video_level:4,name:'极清',stream_type:1}]};
        if(m.video_level===3){
          qRevision++;h.states['camera.a'].attributes.ezviz_app_quality_revision=qRevision;
          Object.assign(h.states['sensor.a'].attributes,{ezviz_app_camera_current_video_level:3,ezviz_app_camera_quality_options:snapshot.quality_options});
          a.hass=h;
          return Promise.resolve({status:'changed',snapshot,revision:qRevision});
        }
        return Promise.resolve({status:m.video_level===4?'unchanged':'read',snapshot,revision:qRevision});
      };
      window.centered=()=>{const b=a._q('#quality').getBoundingClientRect(),m=a._q('#quality-menu').getBoundingClientRect();return Math.abs((b.left+b.right-m.left-m.right)/2)<.75};
      a._showControls(false);a._q('#quality').click();
    }""")
    page.wait_for_function("a._q('#quality-menu').querySelectorAll('button').length===4")
    assert page.evaluate("centered()&&a._q('#quality-menu').querySelector('[aria-checked=true]').textContent==='极清'")
    assert page.evaluate("""() => {
      const label=a._q('#quality-label'),menu=a._q('#quality-menu'),selected=menu.querySelector('[aria-checked=true]');
      return getComputedStyle(label).borderTopWidth==='1px'&&getComputedStyle(label).borderRadius==='4px'&&
        getComputedStyle(menu).backgroundColor==='rgba(23, 29, 35, 0.7)'&&
        [...menu.querySelectorAll('button')].every(b=>getComputedStyle(b).backgroundColor==='rgba(0, 0, 0, 0)')&&
        getComputedStyle(selected).color==='rgb(131, 197, 255)';
    }""")
    page.evaluate("a._q('#quality').click();a._q('#quality').click()")
    assert page.evaluate("qualityCalls.length===1&&a._q('#quality-menu').querySelectorAll('button').length===4")
    for width in [320,600,420]:
        page.evaluate("w=>a.style.width=w+'px'",width)
        page.wait_for_function("centered()&&a._q('#quality-menu').getBoundingClientRect().top>=a._q('.viewport').getBoundingClientRect().top-.5")
    page.evaluate("a._q('#quality-menu').querySelector('[data-level=\"4\"]').click()")
    page.wait_for_function("!a._qualityBusy")
    assert page.evaluate("a._ready&&qualityCalls.length===2&&!a._qualityOpen")
    page.evaluate("a._showControls(false);a._q('#quality').click()")
    page.wait_for_function("a._q('#quality-menu').querySelectorAll('button').length===4")
    page.evaluate("a._q('#quality-menu').querySelector('[data-level=\"3\"]').click()")
    page.wait_for_function("!a._qualityBusy&&a._ready&&a._qualityRevision===1",timeout=12000)
    assert page.evaluate("a._activePlayer==='webrtc'&&a._media.muted&&b._ready&&b._qualityRevision===0&&a._q('#quality').textContent==='超清'")
    page.evaluate("a._showControls(false);a._q('#quality').click()")
    assert page.evaluate("qualityCalls.length===3&&a._q('#quality-menu').querySelector('[aria-checked=true]').textContent==='超清'&&centered()")
    page.evaluate("a._q('#quality').click()")
    # Account-independent camera B remains playing. Reset log for legacy assertion.
    page.evaluate("closedStreams.length=0;h.states['sensor.a'].attributes.ezviz_app_camera_quality_options=[];a.hass=h")
    assert page.evaluate("a._q('#quality').textContent==='画质'&&!a._q('#quality').hidden")
    page.evaluate("a._showControls(true);a._toggleSound()")
    assert page.evaluate("!a._media.muted&&b._media.muted&&a._q('#sound').getAttribute('aria-pressed')==='true'")
    # Cross-device speaker & microphone mutual exclusion + quality downscale alignment + speaker auto-hide.
    page.evaluate("b._toggleSound()")
    assert page.evaluate("!b._media.muted&&a._media.muted&&a._soundMuted&&a._q('#sound').getAttribute('aria-pressed')==='false'&&b._q('#sound').getAttribute('aria-pressed')==='true'")
    page.evaluate("""() => {
      Object.assign(h.states['sensor.a'].attributes,{
        ezviz_app_camera_quality_state:'available',ezviz_app_camera_current_video_level:4,
        ezviz_app_camera_quality_options:[{video_level:1,stream_type:2,name:'均衡'},{video_level:2,stream_type:1,name:'高清'},{video_level:3,stream_type:1,name:'超清'},{video_level:4,stream_type:1,name:'极清'}],
        ezviz_app_source_video_width:2880,ezviz_app_output_mode:'h264_fhd',ezviz_app_output_max_width:1920
      });
      a.hass=h;
    }""")
    assert page.evaluate("a._q('#quality-label').textContent==='超清'")
    page.evaluate("Object.assign(h.states['sensor.a'].attributes,{ezviz_app_output_mode:'h264_balanced',ezviz_app_output_max_width:960});a.hass=h")
    assert page.evaluate("a._q('#quality-label').textContent==='均衡'")
    page.evaluate("Object.assign(h.states['sensor.a'].attributes,{ezviz_app_output_mode:'hevc_copy',ezviz_app_output_max_width:null});a.hass=h")
    assert page.evaluate("a._q('#quality-label').textContent==='极清'")
    page.evaluate("h.states['sensor.a'].attributes.ezviz_app_camera_quality_options=[];a.hass=h")
    # Starting talk on A mutes B's speaker, keeps A's own speaker muted (independent), and hides timer badge.
    page.evaluate("""async () => {
      h.states['camera.a'].attributes.ezviz_app_talk_supported=true;
      h.states['camera.a'].attributes.ezviz_app_talk_mode='full_duplex';
      a.hass=h;
      const old=h.callWS.bind(h);
      h.callWS=m=>m.type==='ezviz_app/talk_start'?Promise.resolve({state:'talking',mode:'full_duplex',codec:'pcm_alaw',sample_rate:8000,max_seconds:0}):old(m);
      const ctx=new AudioContext();const dst=ctx.createMediaStreamDestination();
      Object.defineProperty(window,'isSecureContext',{configurable:true,value:true});
      navigator.mediaDevices.getUserMedia=()=>Promise.resolve(dst.stream);
      await a._talk.start();
      window._testTalkCtx=ctx;
    }""")
    assert page.evaluate("a._talk.active&&a._q('#talk-badge').hidden&&getComputedStyle(a._q('#talk-badge')).display==='none'&&a._soundMuted&&a._media.muted&&b._soundMuted&&b._media.muted")
    # Unmuting B stops A's active talk (cross-device mutex), while unmuting A keeps A's talk active!
    page.evaluate("a._toggleSound()")
    assert page.evaluate("a._talk.active&&!a._media.muted")
    page.evaluate("b._toggleSound()")
    assert page.evaluate("!a._talk.active&&a._media.muted&&!b._media.muted")
    page.evaluate("b._toggleSound();a._toggleSound();window._testTalkCtx?.close()")
    with page.expect_download(timeout=5000) as dl:page.evaluate('a._screenshot()')
    assert dl.value.suggested_filename.endswith('.png')
    page.evaluate('''() => {let v=a._media;Object.defineProperty(v,'webkitPresentationMode',{value:'inline',writable:true});v.webkitSupportsPresentationMode=()=>true;v.webkitSetPresentationMode=(mode)=>{v.webkitPresentationMode=mode;v.dispatchEvent(new Event('webkitpresentationmodechanged'));};a._togglePiP();}''')
    assert page.evaluate("a._pip&&!a._q('.pip-placeholder').hidden&&b._q('.pip-placeholder').hidden")
    page.evaluate("a._togglePiP();a._media.dispatchEvent(new Event('webkitbeginfullscreen'))")
    assert page.evaluate("a._isFullscreen()")
    page.evaluate("a._media.dispatchEvent(new Event('webkitendfullscreen'));a._stop()")
    assert page.evaluate("!a._view&&b._ready&&a._mediaListeners.length===0&&closedStreams.length===1&&a._qualityCycle===null")
    assert page.evaluate("!a._q('.identity').hidden&&a._q('.message').hidden&&!a._q('.main-button').hidden&&a._q('.spinner').hidden")
    page.evaluate("policy.a=['webrtc'];a._begin()")
    page.wait_for_function("a._ready&&a._activePlayer==='mse'",timeout=10000)
    page.evaluate("a._stop()")
    page.evaluate("window.c=add('TEST0003');policy.c=['webrtc','mse','hls'];c._begin()")
    page.wait_for_function("c._ready&&c._activePlayer==='ha_hls'",timeout=10000)
    assert page.evaluate("calls.some(x=>x.type==='ezviz_app/release_playback'&&x.entity_id==='camera.c')")
    page.evaluate("window.d=add('TEST0004')")
    assert page.evaluate("d._q('.identity-model').hidden&&getComputedStyle(d._q('.identity-icon')).display!=='none'")
    page.evaluate("d.setConfig({device_serial:'TEST0004',name:'测试设备',model:'CS-MANUAL',product_image:'/local/ezviz/test.png'});d._q('.identity-image').dispatchEvent(new Event('error'))")
    assert page.evaluate("d._q('.identity-model').textContent==='CS-MANUAL'&&d._q('.identity-name').textContent==='测试设备'&&d._q('.identity-image').hidden&&getComputedStyle(d._q('.identity-icon')).display!=='none'")
    page.evaluate("policy.d='defer';d._begin()")
    page.wait_for_function("!!deferred.d")
    page.evaluate("d._q('.spinner').click();deferred.d({stream:'ezviz_app_dddd_123456_rtc'})")
    page.wait_for_timeout(200)
    assert page.evaluate("!d._view&&!d._isPlaying&&calls.some(x=>x.type==='ezviz_app/release_playback'&&x.entity_id==='camera.d')")
    page.evaluate("b._toggleSound();Object.defineProperty(document,'hidden',{configurable:true,value:true});b._mobile=false; b._onVisibility()")
    assert page.evaluate("b._isPlaying&&!b._resumeIntent")
    page.evaluate("b._mobile=true;b._onVisibility()")
    assert page.evaluate("!b._isPlaying&&!b._view&&!!b._resumeIntent")
    page.evaluate("Object.defineProperty(document,'hidden',{configurable:true,value:false});b._onVisibility()")
    page.wait_for_function("b._ready",timeout=12000)
    assert page.evaluate("!b._media.muted")
    page.evaluate("Object.defineProperty(document,'hidden',{configurable:true,value:true});b._onVisibility();b.stopForNavigation();Object.defineProperty(document,'hidden',{configurable:true,value:false});b._onVisibility()")
    assert page.evaluate("!b._isPlaying&&!b._resumeIntent")
    page.evaluate("b.stopForNavigation();c.remove();d.remove();a.remove();b.remove()")
    assert page.evaluate("!b._view&&!c._view&&window.__ezvizCameraInstances.size===0")
    # Delayed backend recovery: initially no verified audio; then two fresh
    # observations of missing RTC audio initiate one isolated RTC attempt.
    page.evaluate("""() => {delete policy.a;delete policy.b;window.a=add('TEST0001');window.b=add('TEST0002');
      window.audioHealthy=()=>{let d=h.states['sensor.a'];d.last_updated=new Date().toISOString();Object.assign(d.attributes,{ezviz_app_audio_output_enabled:true,ezviz_app_audio_decode_probe:'passed',ezviz_app_http_active_details:[{phase:'streaming',audio:true,first_http_write_ms:100}]});a.hass=h;};
      window.audioTick=()=>{a._lastAdvance=performance.now();return a._checkAudioRecovery(a._generation,a._plan[a._index],a._media,performance.now());};
      let d=h.states['sensor.a'];d.attributes.ezviz_app_audio_output_enabled=false;a.hass=h;a._begin();b._begin();}""")
    page.wait_for_function("a._ready&&b._ready",timeout=10000)
    assert page.evaluate("!audioTick()&&a._audioRecoveryAttempts===0&&a._q('#sound').hidden")
    page.evaluate("window.originalB=b._view;window.originalA=a._view.config.url;audioHealthy();a._soundMuted=false")
    assert page.evaluate("!audioTick()&&a._audioRecoveryAttempts===0")
    page.evaluate("a._audioMissingSince=performance.now()-6000;audioTick()")
    page.wait_for_function("a._ready&&a._attempts.length===2",timeout=10000)
    assert page.evaluate("a._activePlayer==='webrtc'&&a._view.config.url!==originalA&&a._audioRecoveryAttempts===1&&calls.filter(x=>x.refresh_audio).length===1&&b._view===originalB&&b._ready&&!a._media.muted")
    page.evaluate("audioHealthy();audioTick();a._audioMissingSince=performance.now()-6000;audioTick()")
    assert page.evaluate("a._audioRecoveryState==='video_only'&&a._ready&&calls.filter(x=>x.refresh_audio).length===1&&a._q('#sound').hidden")
    page.evaluate("""() => {window.audioCtx=new AudioContext();const destination=audioCtx.createMediaStreamDestination();a._media.srcObject.addTrack(destination.stream.getAudioTracks()[0]);audioHealthy();audioTick();}""")
    assert page.evaluate("a._audioRecoveryState==='track_present'&&a.playbackDiagnostics.rtc_audio_tracks===1&&!a._q('#sound').hidden")
    page.evaluate("audioCtx.close()")
    # Failed recovery setup returns to the original RTC plan, not MSE.
    page.evaluate("""() => {a._stop();h.states['sensor.a'].attributes.ezviz_app_audio_output_enabled=false;a.hass=h;let ws=h.callWS.bind(h);h.callWS=m=>{if(m.refresh_audio){calls.push({...m});return Promise.reject(Error('refresh failed'));}return ws(m);};a._begin();}""")
    page.wait_for_function("a._ready",timeout=10000)
    page.evaluate("audioHealthy();audioTick();a._audioMissingSince=performance.now()-6000;audioTick()")
    page.wait_for_function("a._ready&&a._attempts.length===3",timeout=10000)
    assert page.evaluate("a._activePlayer==='webrtc'&&a._audioRecoveryAttempts===1&&a._audioRecoveryState==='rollback'&&b._view===originalB&&b._ready")
    page.evaluate("a.remove();b.remove()")
    assert not errors,errors
    browser.close()
    print('PASS: Chromium synthetic frames; signed proxy; RTC/MSE/HLS and HA HLS fallback; five controls, PNG, simulated PiP/fullscreen, independent stop, cancel-before-prepare and navigation cleanup; wrapper='+('provided' if native else 'mock'))
