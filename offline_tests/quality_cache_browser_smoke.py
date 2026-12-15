"""Device-scoped quality cache, real Chromium DOM, mock HA WS and source."""
from pathlib import Path
from playwright.sync_api import sync_playwright
import shutil
root=Path(__file__).resolve().parents[1]/"custom_components/ezviz_app/frontend"
with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path=shutil.which("chromium"),headless=True,args=["--no-sandbox"])
    page=browser.new_page(viewport={"width":900,"height":1000})
    errors=[];page.on("pageerror",lambda e:errors.append(str(e)))
    page.set_content('<body style="margin:0"></body>')
    page.add_script_tag(content=(root/"ezviz-camera-card.js").read_text())
    page.evaluate("""() => {
      window.calls=[];window.pending=[];
      window.h={user:{id:'test'},states:{},callWS(m){calls.push(m);return new Promise((resolve,reject)=>pending.push({resolve,reject}));}};
      for(const [id,serial,channel] of [['camera.a','TESTA',1],['camera.b','TESTB',1],['camera.c','TESTA',2],['camera.d','TESTA',1]]){
        h.states[id]={attributes:{ezviz_app_device_serial:serial,ezviz_app_device_channel:channel}};
      }
      window.add=(entity='camera.a')=>{const c=document.createElement('ezviz-camera-card');c.style.width='420px';document.body.append(c);c._config={entity};c._hass=h;return c;};
      window.a=add();
      window.snapshot={state:'available',current_video_level:4,quality_options:[
        {video_level:4,stream_type:1,name:'极清'},{video_level:3,stream_type:1,name:'超清'},{video_level:1,stream_type:2,name:'均衡'}]};
      window.start=c=>{c._isPlaying=true;c._q('.viewport').classList.add('live','controls-visible');c._ensureQualityCycle();};
      window.openQ=c=>c._toggleQuality();
      window.closeQ=c=>c._closeQuality();
      window.diag=(c,ts,level,opts=snapshot.quality_options)=>{c._diag={state:'streaming',attributes:{
        ezviz_app_camera_quality_state:opts.length?'available':'not_reported',ezviz_app_camera_current_video_level:level,
        ezviz_app_camera_quality_options:opts,ezviz_app_camera_quality_observed_at_utc:ts}};c._updateQuality();};
      window.count=c=>c._q('#quality-menu').querySelectorAll('button').length;
      window.selected=c=>c._q('#quality-menu').querySelector('[aria-checked=true]')?.textContent||null;
      start(a);
    }""")
    # Two cards and repeated openings share the same pending query.
    page.evaluate("void openQ(a);closeQ(a);void openQ(a);window.twin=add();start(twin);void openQ(twin)")
    page.wait_for_function("calls.length===1&&pending.length===1")
    page.evaluate("closeQ(a);pending.shift().resolve({status:'read',snapshot})")
    page.wait_for_function("count(twin)===3&&a._qualityCycle.snapshot!==null")
    page.evaluate("void openQ(a)")
    assert page.evaluate("calls.length===1&&count(a)===3&&selected(a)==='极清'")
    # Explicit stop destroys only the active selection, not device options.
    page.evaluate("a._stop();start(a);void openQ(a)")
    assert page.evaluate("calls.length===1&&count(a)===3&&selected(a)===null")
    # Fresh source updates silently, unchanged metadata keeps DOM stable.
    page.evaluate("diag(a,'new-1',3)")
    assert page.evaluate("selected(a)==='超清'&&calls.length===1")
    page.evaluate("window.first=a._q('#quality-menu').firstChild;diag(a,'new-2',3)")
    assert page.evaluate("a._q('#quality-menu').firstChild===first")
    page.evaluate("diag(a,'new-3',3,[{video_level:3,stream_type:1,name:'超清'},{video_level:1,stream_type:2,name:'均衡'}])")
    assert page.evaluate("count(a)===2&&selected(a)==='超清'&&calls.length===1")
    page.evaluate("diag(a,'new-4',null,[])")
    assert page.evaluate("count(a)===2&&selected(a)==='超清'")
    # Recreated dashboard card immediately gets capabilities, not old selection.
    page.evaluate("a.remove();window.a=add();start(a);void openQ(a)")
    assert page.evaluate("count(a)===2&&selected(a)===null&&calls.length===1")
    # Other device, same serial different channel, and account/entity isolation.
    page.evaluate("window.b=add('camera.b');start(b);void openQ(b)")
    page.wait_for_function("calls.length===2")
    page.evaluate("pending.shift().reject(Error('network'))")
    page.wait_for_function("b._q('#quality-menu').textContent==='获取失败'")
    page.evaluate("closeQ(b);void openQ(b)")
    page.wait_for_function("calls.length===3")
    # New source wins over older response, even when list changed.
    page.evaluate("diag(b,'b-new',1,[{video_level:1,stream_type:2,name:'均衡'}]);pending.shift().resolve({status:'read',snapshot})")
    page.wait_for_function("count(b)===1&&b._qualityCycle.device.pending===null")
    assert page.evaluate("selected(b)==='均衡'&&count(a)===2")
    page.evaluate("window.c=add('camera.c');start(c);void openQ(c)")
    page.wait_for_function("calls.length===4")
    page.evaluate("c._stop();pending.shift().resolve({status:'read',snapshot})")
    page.wait_for_timeout(100)
    page.evaluate("start(c);void openQ(c)")
    assert page.evaluate("count(c)===3&&selected(c)===null&&calls.length===4")
    page.evaluate("window.d=add('camera.d');start(d);void openQ(d)")
    page.wait_for_function("calls.length===5")
    page.evaluate("pending.shift().resolve({status:'read',snapshot:{state:'not_reported',quality_options:[]}})")
    page.wait_for_function("d._q('#quality-menu').textContent==='暂无可用画质'")
    page.evaluate("closeQ(d);void openQ(d)")
    page.wait_for_function("calls.length===6")
    page.evaluate("pending.shift().resolve({status:'read',snapshot})")
    page.wait_for_function("count(d)===3")
    assert page.evaluate("count(a)===2&&count(b)===1")
    assert not errors,errors
    browser.close()
print("PASS device cache: shared query, stop/replay, remount, silent update/no DOM churn, empty preservation, late reply, device/channel/entity isolation")
