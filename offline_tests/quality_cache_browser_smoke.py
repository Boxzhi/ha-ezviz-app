"""Chromium cache/UI tests using mocked WS and diagnostic events, no real cloud."""
from pathlib import Path
from playwright.sync_api import sync_playwright
import shutil
root=Path(__file__).resolve().parents[1]/"custom_components/ezviz_app/frontend"
with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path=shutil.which("chromium"),headless=True,args=["--no-sandbox"])
    page=browser.new_page(viewport={"width":900,"height":800})
    page.set_content('<body style="margin:0"></body>')
    page.add_script_tag(content=(root/"ezviz-camera-card.js").read_text())
    page.evaluate("""() => {
      window.calls=[];window.pending=[];
      window.a=document.createElement('ezviz-camera-card');
      a.style.width='420px';document.body.append(a);
      a._config={entity:'camera.a'};a._hass={callWS(m){calls.push(m);return new Promise((resolve,reject)=>pending.push({resolve,reject}));}};
      window.snapshot={state:'available',current_video_level:4,quality_options:[
        {video_level:4,stream_type:1,name:'极清'},{video_level:3,stream_type:1,name:'超清'},{video_level:1,stream_type:2,name:'均衡'}]};
      window.start=()=>{a._isPlaying=true;a._q('.viewport').classList.add('live','controls-visible');
        a._qualityCycle={entity:'camera.a',baseline:a._diag?.attributes?.ezviz_app_camera_quality_observed_at_utc??'old',snapshot:null,pending:null,observed:null};};
      window.openQuality=()=>a._toggleQuality();
      window.closeQuality=()=>a._closeQuality();
      window.diag=(ts,level)=>{a._diag={state:'streaming',attributes:{
        ezviz_app_camera_quality_state:'available',ezviz_app_camera_current_video_level:level,
        ezviz_app_camera_quality_options:snapshot.quality_options,ezviz_app_camera_quality_observed_at_utc:ts}};
        a._updateQuality();};
      start();
    }""")
    page.evaluate("diag('old',4);void openQuality();closeQuality();void openQuality()")
    page.wait_for_function("calls.length===1&&pending.length===1&&a._qualityOpen")
    page.evaluate("closeQuality();pending.shift().resolve({status:'read',snapshot})")
    page.wait_for_function("a._qualityCycle.snapshot!==null&&a._qualityCycle.pending===null")
    page.evaluate("void openQuality()")
    assert page.evaluate("calls.length===1&&a._q('#quality-menu').querySelectorAll('button').length===3")
    page.evaluate("closeQuality();a._stop();start();void openQuality()")
    page.wait_for_function("calls.length===2")
    page.evaluate("pending.shift().reject(Error('network'))")
    page.wait_for_function("a._q('#quality-menu').textContent==='获取失败'")
    page.evaluate("closeQuality();void openQuality()")
    page.wait_for_function("calls.length===3")
    # A delayed result from a stopped cycle never contaminates the next.
    page.evaluate("a._stop();start();pending.shift().resolve({status:'read',snapshot})")
    page.wait_for_timeout(100)
    assert page.evaluate("a._qualityCycle.snapshot===null")
    page.evaluate("diag('new',3);void openQuality()")
    assert page.evaluate("calls.length===3&&a._q('#quality-menu').querySelector('[aria-checked=true]').textContent==='超清'")
    page.evaluate("closeQuality();void openQuality()")
    assert page.evaluate("calls.length===3")
    page.evaluate("closeQuality();const c=a._qualityCycle;a._stop('quality_restart');window.retained=a._qualityCycle===c")
    assert page.evaluate("retained")
    page.evaluate("a._stop();start();void openQuality()")
    page.wait_for_function("calls.length===4")
    page.evaluate("pending.shift().resolve({status:'read',snapshot:{state:'not_reported',quality_options:[]}})")
    page.wait_for_function("a._q('#quality-menu').textContent==='暂无可用画质'")
    page.evaluate("closeQuality();void openQuality()")
    page.wait_for_function("calls.length===5")
    page.evaluate("pending.shift().resolve({status:'read',snapshot})")
    page.wait_for_function("a._qualityCycle.snapshot!==null")
    browser.close()
print("PASS quality cache: one in-flight query, close/reopen, closed response, fresh source reuse, failure/empty retry, stop isolation, internal restart retention")
