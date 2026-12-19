"""Real Chromium pointer/keyboard/Touch events on the card; mock WS, no device."""
from pathlib import Path
from playwright.sync_api import sync_playwright
import shutil

root=Path(__file__).resolve().parents[1]/"custom_components/ezviz_app/frontend"
with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path=shutil.which("chromium"),headless=True,args=["--no-sandbox"])
    page=browser.new_page(viewport={"width":900,"height":800},has_touch=True)
    errors=[]
    page.on("pageerror",lambda e:errors.append(str(e)))
    page.set_content('<body style="margin:0"></body>')
    page.add_script_tag(content=(root/"ezviz-camera-card.js").read_text())
    page.evaluate("""() => {
      window.calls=[];window.defer=false;window.resolveStart=null;
      window.h={states:{
        'camera.a':{attributes:{ezviz_app_integration_version:'1.4.5',ezviz_app_ptz_directions:['UP','DOWN','LEFT','RIGHT']}},
        'camera.b':{attributes:{ezviz_app_integration_version:'1.4.5',ezviz_app_ptz_directions:[]}}},
        callWS(m){calls.push(m);if(defer&&m.direction!=='STOP'){defer=false;return new Promise(r=>resolveStart=()=>r({state:'moving'}));}
          return Promise.resolve({state:m.direction==='STOP'?'idle':'moving'});}
      };
      window.a=document.createElement('ezviz-camera-card');window.b=document.createElement('ezviz-camera-card');
      for(const [c,e] of [[a,'camera.a'],[b,'camera.b']]){
        c.style.width='400px';document.body.append(c);c._config={entity:e};c._hass=h;
        c._media={videoWidth:1280,videoHeight:720};
        c._q('.viewport').classList.add('live');c._q('.viewport').dataset.state='live';
        c._q('.overlay').hidden=true;c._q('.identity').hidden=true;
        c._ptz.update(true);
      }
      window.p=a._ptz;
      window.xy=(sel)=>{const r=a._q(sel).getBoundingClientRect();return [r.left+r.width/2,r.top+r.height/2]};
    }""")
    assert page.evaluate("!a._q('#ptz').hidden&&b._q('#ptz').hidden")
    page.evaluate("a._showControls(false);a._q('#ptz').click()")
    assert page.evaluate("p.opened&&!p.panel.hidden&&getComputedStyle(a._q('#controls')).visibility==='hidden'&&!p.ball.textContent")
    def point(sel):
        return page.evaluate("s=>xy(s)",sel)
    def wait_idle():
        page.wait_for_function("p.tx===null",timeout=6000)
    def commands():
        return page.evaluate("calls.map(x=>x.direction)")
    def clear():
        page.evaluate("calls.length=0")
    # Short arrow tap: START and STOP, same entity and owner.
    page.mouse.click(*point('[data-direction="RIGHT"]'))
    wait_idle()
    assert commands()==["RIGHT","STOP"],commands()
    assert page.evaluate("calls[0].viewer===calls[1].viewer&&calls.every(x=>x.entity_id==='camera.a')")
    # Press and hold; do not send repeated START.
    clear()
    page.mouse.move(*point('[data-direction="UP"]'));page.mouse.down()
    page.wait_for_function("calls.length===1&&p.ball.classList.contains('active')")
    page.wait_for_timeout(350)
    assert commands()==["UP"]
    page.mouse.up();wait_idle()
    assert commands()==["UP","STOP"] and page.evaluate("!p.ball.classList.contains('active')")
    # A quick release before the start response must still deliver STOP.
    clear();page.evaluate("defer=true")
    page.mouse.click(*point('[data-direction="DOWN"]'))
    page.wait_for_function("!!resolveStart")
    assert commands()==["DOWN"]
    page.evaluate("resolveStart()");wait_idle()
    assert commands()==["DOWN","STOP"]
    # Joystick moves right, switches to up, then releases (backend orders STOP/START).
    clear()
    x,y=point("#ptz-ball")
    page.mouse.move(x,y);page.mouse.down();page.mouse.move(x+35,y,steps=4)
    page.wait_for_function("calls.some(x=>x.direction==='RIGHT')")
    page.mouse.move(x,y-36,steps=5)
    page.wait_for_function("calls.some(x=>x.direction==='UP')")
    page.mouse.up();wait_idle()
    assert commands()[0]=="RIGHT" and commands()[-1]=="STOP",commands()
    assert page.evaluate("p.opened&&a._zoom.scale===1")
    # Drag only the shell, not the ball or arrows.
    clear()
    x,y=point("#ptz-panel");before=page.evaluate("p.panel.style.left")
    page.mouse.move(x+30,y+30);page.mouse.down();page.mouse.move(90,45,steps=7);page.mouse.up()
    assert not commands() and page.evaluate("p.panel.style.left")!=before
    assert page.evaluate("(()=>{const r=p.panel.getBoundingClientRect(),s=p.stage.getBoundingClientRect();return r.left>=s.left&&r.top>=s.top&&r.right<=s.right+.1&&r.bottom<=s.bottom+.1})()")
    pos=page.evaluate("[p.panel.style.left,p.panel.style.top]")
    # Click outside closes and does not reopen toolbar.
    page.mouse.click(380,200)
    assert page.evaluate("!p.opened&&p.panel.hidden&&!p.stage.classList.contains('controls-visible')")
    page.evaluate("a._showControls(false);a._q('#ptz').click()")
    assert page.evaluate("[p.panel.style.left,p.panel.style.top]")==pos
    # Outside pinch still controls the video, not the camera or panel position.
    cdp=page.context.new_cdp_session(page)
    def touch(kind,points):
        cdp.send("Input.dispatchTouchEvent",{"type":kind,"touchPoints":[{"x":x,"y":y,"id":i} for i,x,y in points]})
    touch("touchStart",[(1,250,150),(2,310,150)])
    touch("touchMove",[(1,205,150),(2,365,150)])
    page.wait_for_function("a._zoom.scale>1")
    touch("touchEnd",[])
    assert page.evaluate("p.opened") and not commands()
    assert page.evaluate("[p.panel.style.left,p.panel.style.top]")==pos
    # Touch arrow press and release.
    x,y=point('[data-direction="LEFT"]')
    touch("touchStart",[(1,x,y)]);page.wait_for_function("calls.length===1")
    touch("touchEnd",[]);wait_idle()
    assert commands()==["LEFT","STOP"]
    # Window blur stops active control and closes.
    clear()
    page.mouse.move(*point('[data-direction="RIGHT"]'));page.mouse.down()
    page.wait_for_function("calls.length===1")
    page.evaluate("window.dispatchEvent(new Event('blur'))");wait_idle();page.mouse.up()
    assert commands()==["RIGHT","STOP"] and page.evaluate("!p.opened")
    # Capability disappears; hide and no control on fixed camera.
    page.evaluate("h.states['camera.a'].attributes.ezviz_app_ptz_directions=[];p.update(true)")
    assert page.evaluate("a._q('#ptz').hidden&&b._q('#ptz').hidden")
    page.evaluate("a._media=null;b._media=null;a.remove();b.remove()")
    assert not errors,errors
    browser.close()
    print("PASS PTZ card: capability gating, mutual exclusion, tap/hold, delayed release, joystick, drag bounds, remembered position, outside dismissal, digital pinch, touch, blur")
