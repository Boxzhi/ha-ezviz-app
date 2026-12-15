"""Chromium gesture tests against the real card, without a cloud connection."""
from pathlib import Path
from playwright.sync_api import sync_playwright
import shutil

root=Path(__file__).resolve().parents[1]/"custom_components/ezviz_app/frontend"
with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path=shutil.which("chromium"),headless=True,args=["--no-sandbox"])
    page=browser.new_page(viewport={"width":800,"height":640},has_touch=True)
    errors=[]
    page.on("pageerror",lambda e:errors.append(str(e)))
    page.set_content('<body style="margin:0;min-height:200vh"></body>')
    page.add_script_tag(content=(root/"ezviz-camera-card.js").read_text())
    page.evaluate("""() => {
      window.a=document.createElement('ezviz-camera-card');
      window.b=document.createElement('ezviz-camera-card');
      for(const c of [a,b]){
        c.style.width='400px';document.body.append(c);
        c._media={videoWidth:1280,videoHeight:720};
        c._q('.viewport').classList.add('live');
        c._q('.viewport').dataset.state='live';
        c._q('.overlay').hidden=true;
      }
      window.z=a._zoom;
    }""")
    assert page.evaluate("z.scale===1&&getComputedStyle(z.surface).touchAction==='pan-y'")
    page.mouse.move(200,100)
    page.mouse.wheel(0,-250)
    page.wait_for_function("z.scale>1")
    assert page.evaluate("z.scale<=4&&b._zoom.scale===1&&z.layer.style.transform.includes('scale')&&a._q('#controls').style.transform===''")
    page.mouse.move(200,100);page.mouse.down();page.mouse.move(380,180,steps=5);page.mouse.up()
    assert page.evaluate("Math.abs(z.x)<=z.limits().x&&Math.abs(z.y)<=z.limits().y&&Math.abs(z.x)>0")
    page.evaluate("z.reset()")
    page.mouse.dblclick(200,100)
    page.wait_for_function("z.scale===2")
    page.mouse.dblclick(200,100)
    page.wait_for_function("z.scale===1")
    # Real Chromium touch input via DevTools; no synthetic handler invocation.
    cdp=page.context.new_cdp_session(page)
    def touch(kind,points):
        cdp.send("Input.dispatchTouchEvent",{"type":kind,"touchPoints":[{"x":x,"y":y,"id":i} for i,x,y in points]})
    touch("touchStart",[(1,170,100),(2,230,100)])
    touch("touchMove",[(1,100,100),(2,300,100)])
    page.wait_for_function("z.scale>2")
    touch("touchEnd",[])
    assert page.evaluate("z.scale<=4&&getComputedStyle(z.surface).touchAction==='none'")
    touch("touchStart",[(1,200,100)])
    touch("touchMove",[(1,260,130)])
    touch("touchEnd",[])
    assert page.evaluate("Math.abs(z.x)>0&&Math.abs(z.x)<=z.limits().x&&Math.abs(z.y)<=z.limits().y")
    page.evaluate("z.reset()")
    touch("touchStart",[(1,200,100)]);touch("touchEnd",[])
    touch("touchStart",[(1,200,100)]);touch("touchEnd",[])
    page.wait_for_function("z.scale===2")
    page.evaluate("z.zoomAt(99,{x:0,y:0});z.set(4,99999,-99999)")
    assert page.evaluate("z.scale===4&&z.x===z.limits().x&&z.y===-z.limits().y")
    page.evaluate("a._media={videoWidth:640,videoHeight:480};z.clamp()")
    assert page.evaluate("Math.abs(z.x)<=z.limits().x")
    page.evaluate("z.set(.1,90,90)")
    assert page.evaluate("z.scale===1&&z.x===0&&z.y===0&&z.layer.style.transform===''")
    page.evaluate("z.set(2,0,0);a._q('.viewport').dataset.pip='active'")
    assert page.evaluate("getComputedStyle(z.surface).display==='none'")
    page.evaluate("a._q('.viewport').dataset.pip='inactive';a._q('.viewport').classList.add('native-fullscreen')")
    assert page.evaluate("getComputedStyle(z.surface).display==='none'")
    page.evaluate("a._q('.viewport').classList.remove('native-fullscreen');a._media=null;a._closeView()")
    assert page.evaluate("z.scale===1&&z.x===0&&z.y===0")
    page.evaluate("a.remove();b._media=null;b.remove()")
    assert not errors,errors
    browser.close()
    print("PASS digital zoom: wheel, drag, double click, CDP pinch, touch drag, double tap, bounds, aspect ratio, reset, independent cameras, presentation isolation")
