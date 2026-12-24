"""Chromium with simulated native presentation events, no real iOS device."""
from pathlib import Path
from playwright.sync_api import sync_playwright
import shutil

root=Path(__file__).resolve().parents[1]/"custom_components/ezviz_app/frontend"
with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path=shutil.which("chromium"),headless=True,args=["--no-sandbox"])
    page=browser.new_page(viewport={"width":390,"height":844},has_touch=True)
    errors=[]
    page.on("pageerror",lambda e:errors.append(str(e)))
    page.set_content('<body style="margin:0"></body>')
    page.add_script_tag(content=(root/"ezviz-camera-card.js").read_text())
    page.evaluate("""() => {
      window.a=document.createElement('ezviz-camera-card');document.body.append(a);
      a._config={entity:'camera.a'};a._hass={states:{'camera.a':{attributes:{ezviz_app_integration_version:'1.5.2',ezviz_app_ptz_directions:['UP','DOWN','LEFT','RIGHT']}}}};
      a._isPlaying=true;a._ready=true;a._generation=1;a._offscreen=false;
      window.v=document.createElement('video');window.paused=false;window.plays=0;window.rejectPlay=false;window.deferPlay=false;
      Object.defineProperties(v,{videoWidth:{value:1280},videoHeight:{value:720},readyState:{value:4},paused:{get:()=>paused},
        webkitPresentationMode:{value:'inline',writable:true,configurable:true}});
      v.play=()=>{plays++;if(rejectPlay)return Promise.reject(new DOMException('blocked','NotAllowedError'));
        if(deferPlay)return new Promise(r=>window.resolvePlay=()=>{paused=false;r()});
        paused=false;v.dispatchEvent(new Event('playing'));return Promise.resolve();};
      v.webkitSupportsPresentationMode=()=>true;v.webkitSetPresentationMode=mode=>{window.requestedMode=mode;};
      window.changeMode=mode=>{v.webkitPresentationMode=mode;v.dispatchEvent(new Event('webkitpresentationmodechanged'));};
      window.pauseVideo=()=>{paused=true;v.dispatchEvent(new Event('pause'));};
      const host=document.createElement('div');host.append(v);a._q('.video').append(host);a._view=host;a._bindMedia();a._updateStatus();
      window.controls=()=>getComputedStyle(a._q('#controls'));
      window.hiddenBar=()=>controls().visibility==='hidden'&&controls().opacity==='0'&&controls().pointerEvents==='none'&&getComputedStyle(a._q('#shade')).opacity==='0';
      window.show=()=>a._showControls(false);
      window.beginFull=()=>{a._rememberFullscreen(v);v.dispatchEvent(new Event('webkitbeginfullscreen'));};
      window.endFull=()=>v.dispatchEvent(new Event('webkitendfullscreen'));
    }""")
    assert page.evaluate("a._q('#ptz svg circle').getAttribute('r')==='3.3'")
    page.evaluate("show();a._q('#pip').focus();a._q('#pip').click()")
    assert page.evaluate("requestedMode==='picture-in-picture'&&a._q('.viewport').dataset.pip==='pending'&&hiddenBar()&&!a._q('.viewport').classList.contains('controls-visible')")
    page.evaluate("show();a._q('.viewport').dispatchEvent(new PointerEvent('pointermove',{pointerType:'mouse'}));show()")
    assert page.evaluate("hiddenBar()")
    page.evaluate("changeMode('picture-in-picture');show()")
    assert page.evaluate("a._pip&&a._pipRequest===null&&hiddenBar()&&!a._q('.pip-placeholder').hidden")
    page.evaluate("changeMode('inline');show()")
    assert page.evaluate("!a._pip&&a._q('.pip-placeholder').hidden&&controls().visibility==='visible'")
    page.evaluate("delete v.webkitSetPresentationMode;v.requestPictureInPicture=()=>Promise.reject(Error('blocked'));show();a._togglePiP()")
    page.wait_for_function("a._pipRequest===null")
    assert page.evaluate("a._q('.viewport').dataset.pip==='inactive'&&controls().visibility==='visible'")
    page.evaluate("delete v.webkitPresentationMode;v.requestPictureInPicture=()=>new Promise(r=>window.resolvePiP=r);a._togglePiP()")
    assert page.evaluate("hiddenBar()&&a._q('.viewport').dataset.pip==='pending'")
    page.evaluate("v.dispatchEvent(new Event('enterpictureinpicture'));resolvePiP();show()")
    assert page.evaluate("hiddenBar()&&a._pip")
    page.evaluate("v.dispatchEvent(new Event('leavepictureinpicture'));show()")
    assert page.evaluate("!a._pip&&controls().visibility==='visible'")
    page.evaluate("beginFull();endFull()")
    assert page.evaluate("plays===0&&a._q('.overlay').hidden")
    page.evaluate("beginFull();pauseVideo();endFull()")
    assert page.evaluate("plays===1&&!paused&&a._q('.overlay').hidden&&a._media===v&&a._generation===1")
    page.evaluate("beginFull();endFull();deferPlay=true;pauseVideo()")
    assert page.evaluate("plays===2&&paused&&a._q('.overlay').hidden&&a._q('.main-button').hidden")
    page.evaluate("resolvePlay();deferPlay=false")
    page.wait_for_function("!paused&&a._q('.overlay').hidden")
    page.evaluate("beginFull();rejectPlay=true;pauseVideo();endFull()")
    page.wait_for_function("!a._q('.main-button').hidden&&a._q('.message').textContent==='点击继续播放'")
    assert page.evaluate("plays===3&&a._media===v")
    page.evaluate("rejectPlay=false;beginFull();endFull()")
    assert page.evaluate("plays===3&&paused")
    page.evaluate("paused=false;beginFull();endFull();deferPlay=true;pauseVideo();a._stop()")
    assert page.evaluate("plays===4&&!a._isPlaying&&a._fullReturn===null&&a._fullIntent===null&&a._pipRequest===null")
    page.evaluate("resolvePlay();v.dispatchEvent(new Event('pause'))")
    page.wait_for_timeout(1600)
    assert page.evaluate("plays===4&&!a._isPlaying&&!a._media")
    assert not errors,errors
    browser.close()
    print("PASS presentation: icon, immediate PiP hide, pending/active guard, Safari/Chrome mock events, rejection, fullscreen pause order, no flash, original video, fallback, cancellation")
