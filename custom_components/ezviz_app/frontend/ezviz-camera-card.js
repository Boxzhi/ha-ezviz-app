/* EZVIZ Camera v1.5.2. Independent production player; no test UI. */
function bounded(promise,ms){let timer;return Promise.race([Promise.resolve(promise),new Promise((_,reject)=>{timer=setTimeout(()=>reject(Error('timeout')),ms);})]).finally(()=>clearTimeout(timer));}
const DOMESTIC_ICE_SERVERS = [{urls:['stun:stun.miwifi.com:3478','stun:stun.qq.com:3478']}];
const WAN_TCP_MSE_HINT_MS = 5 * 60 * 1000;
let wanTcpCongestedUntil = 0;
function createTransport(){
  if(!customElements.get('ezviz-camera-transport')){
    const Native=customElements.get('webrtc-camera');
    if(!Native)throw Error('WebRTC Camera unavailable');
    const core=Object.getPrototypeOf(Native.prototype);
    if(typeof core?.onconnect!=='function')throw Error('Unsupported WebRTC Camera');
    // Use the existing native playback engine and signed HA proxy. Override
    // only this subclass's signing lifecycle and domestic-direct STUN servers
    // (avoiding overseas proxy hijacking of Google/Cloudflare STUN into TCP fallback).
    customElements.define('ezviz-camera-transport',class extends Native{
      onconnect(){
        if(!this.config||!this.hass||!this.isConnected||this.ws||this.pc||this._signing)return false;
        this.pcConfig={...(this.pcConfig||{}),iceServers:DOMESTIC_ICE_SERVERS};
        this._signing=true;const seq=this._signSeq=(this._signSeq||0)+1;
        try{this.setStatus('Loading..');}catch(_){}
        const path='/api/webrtc/ws?'+new URLSearchParams({url:this.config.url});
        bounded(this.hass.callWS({type:'auth/sign_path',path}),8000).then(data=>{
          if(seq!==this._signSeq||!this.isConnected)return;
          const signature=data?.path?.match(/[?&]((authSig|embed)=[^&]*)$/)?.[1];
          if(!signature)throw Error('signature_missing');
          const absolute=this.hass.hassUrl(path+'&'+signature);
          this.wsURL='ws'+absolute.substring(4);
          this.pcConfig={...(this.pcConfig||{}),iceServers:DOMESTIC_ICE_SERVERS};
          this._signing=false;
          if(core.onconnect.call(this))this.setStatus('Loading...');else this.setStatus('error','unable to connect');
        }).catch(()=>{if(seq===this._signSeq&&this.isConnected){try{this.setStatus('error','signaling failed');}catch(_){}}}).finally(()=>{if(seq===this._signSeq)this._signing=false;});
        return true;
      }
      ondisconnect(){this._signSeq=(this._signSeq||0)+1;this._signing=false;return super.ondisconnect();}
    });
  }
  return document.createElement('ezviz-camera-transport');
}
const VERSION = "1.5.2";
// Page-lifetime device capabilities, never current playback state or credentials.
const DEVICE_QUALITY_CACHE = new Map();
const ICON_PLAY = '<svg viewBox="0 0 32 32" aria-hidden="true"><path d="M12.1 6.7 C10.2 5.6 9.3 6.9 9.3 9.2 L9.3 22.8 C9.3 25.1 10.2 26.4 12.1 25.3 L25.1 18 C27.7 16.5 27.7 15.5 25.1 14 Z"/></svg>';
const HTML = `
    <style>
      :host{display:block;width:100%;min-width:0;color:#e9edf2;box-sizing:border-box}
      .card{position:relative;overflow:hidden;isolation:isolate;border:0;border-radius:14px;
        background:#03070a;box-shadow:none}
      .viewport{position:relative;aspect-ratio:16/9;min-width:0;overflow:hidden;
        background:#03070a}
      .frame-slot,.video{position:absolute;inset:0;width:100%;height:100%;border:0}
      .video > *{display:block;width:100%;height:100%}
      .video{transform-origin:50% 50%}
      .gesture-surface{position:absolute;inset:0;z-index:1;display:none;touch-action:pan-y;user-select:none;-webkit-user-select:none;-webkit-tap-highlight-color:transparent}
      .viewport.live:not([data-pip="active"]):not([data-pip="pending"]):not(.native-fullscreen) .gesture-surface{display:block}
      .viewport.zoomed .gesture-surface{touch-action:none;cursor:grab}
      .viewport.zoomed .gesture-surface:active{cursor:grabbing}
      /* The floating physical PTZ panel is independent of the digital video layer. */
      .viewport.ptz-open #controls{visibility:hidden!important;opacity:0!important;pointer-events:none!important}
      .viewport.ptz-open #shade{opacity:0!important}
      #ptz-panel{position:absolute;z-index:7;aspect-ratio:1;border-radius:50%;background:rgba(32,38,44,.74);
        -webkit-backdrop-filter:blur(9px);backdrop-filter:blur(9px);transform:translate(-50%,-50%);
        touch-action:none;user-select:none;-webkit-user-select:none;-webkit-tap-highlight-color:transparent;
        box-shadow:0 3px 14px #0003;cursor:grab}
      #ptz-panel:active{cursor:grabbing}
      #ptz-sector{position:absolute;inset:0;border-radius:50%;pointer-events:none}
      .ptz-arrow{position:absolute;width:30%;height:30%;padding:0;border:0;border-radius:50%;display:grid;
        place-items:center;background:transparent;color:#dce1e6;cursor:pointer;touch-action:none;appearance:none}
      .ptz-arrow svg{width:38%;height:38%;fill:none;stroke:currentColor;stroke-width:2.4;stroke-linecap:round;
        stroke-linejoin:round;pointer-events:none}
      .ptz-arrow.active{color:#d7ebff}
      .ptz-arrow:focus-visible{outline:2px solid #d7ebff;outline-offset:-2px}
      .ptz-arrow[data-direction="UP"]{left:35%;top:0}
      .ptz-arrow[data-direction="DOWN"]{left:35%;bottom:0}
      .ptz-arrow[data-direction="LEFT"]{left:0;top:35%}
      .ptz-arrow[data-direction="RIGHT"]{right:0;top:35%}
      #ptz-ball{position:absolute;z-index:2;left:50%;top:50%;width:27%;aspect-ratio:1;
        background:#a7abb0;border-radius:50%;transform:translate(-50%,-50%);touch-action:none;cursor:grab}
      #ptz-ball.active{background:#c4dcff;box-shadow:0 0 12px #8dbfff99}
      #ptz-panel[hidden],.ptz-arrow[hidden]{display:none!important}
      /* The same native video remains active below the PiP placeholder. */
      .pip-placeholder{position:absolute;inset:0;z-index:2;display:flex;flex-direction:column;
        align-items:center;justify-content:center;gap:8px;padding:18px;text-align:center;
        background:radial-gradient(ellipse at 50% 42%,#172536 0%,#080e16 72%,#03070a 100%);
        color:#e5edf6;pointer-events:none;user-select:none}
      .pip-placeholder[hidden]{display:none!important}
      .pip-placeholder-icon{width:42px;height:42px;display:flex;align-items:center;justify-content:center;
        border:1px solid rgba(205,221,240,.22);border-radius:50%;
        background:rgba(210,225,244,.07);color:#d5e2f2}
      .pip-placeholder-icon svg{width:22px;height:22px;display:block;fill:none;stroke:currentColor;
        stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round}
      .pip-placeholder-title{font-size:14px;line-height:1.4;font-weight:500;letter-spacing:.02em}
      .pip-placeholder-subtitle{font-size:11px;line-height:1.5;color:#91a1b5}
      .overlay{position:absolute;inset:0;z-index:3;display:flex;flex-direction:column;
        align-items:center;justify-content:center;gap:10px;text-align:center;
        padding:16px;pointer-events:none;background:#03070a}
      .overlay.hide,.overlay[hidden]{display:none!important}
      .main-button{pointer-events:auto;appearance:none;display:inline-flex;align-items:center;justify-content:center;
        width:clamp(40px,5.5vw,54px);height:clamp(40px,5.5vw,54px);padding:0;border:0;border-radius:50%;
        background:rgba(255,255,255,.15);color:#fff;cursor:pointer;
        -webkit-tap-highlight-color:transparent;touch-action:manipulation;
        transition:background .16s ease,transform .16s ease}
      .main-button:hover{background:rgba(255,255,255,.25)}
      .main-button:active{transform:scale(.96)}
      .main-button:focus-visible{outline:2px solid #ccd9eb;outline-offset:3px}
      .main-button[hidden]{display:none}
      .main-button svg{width:24px;height:24px;display:block;fill:currentColor;stroke:none;margin-left:2px}
      .spinner{width:29px;height:29px;box-sizing:border-box; padding:0;background:transparent;cursor:pointer;border-radius:50%;border:2px solid rgba(255,255,255,.22);
        border-top-color:#fff;animation:spin 1s linear infinite;display:none}
      .viewport[data-state="loading"] .spinner:not([hidden]){display:block;pointer-events:auto}
      .viewport[data-state="loading"] .main-button{display:none!important}
      .viewport[data-state="loading"] .overlay{pointer-events:auto}
      @keyframes spin{to{transform:rotate(360deg)}}
      .identity{position:absolute;top:10px;left:12px;z-index:4;max-width:calc(100% - 24px);box-sizing:border-box;
        display:flex;align-items:center;gap:8px;padding:7px 10px;border-radius:12px;background:rgba(10,14,20,.34);pointer-events:none;user-select:none}
      .identity-image,.identity-icon{display:block;flex:0 0 40px;width:40px;height:42px;object-fit:contain}
      .identity-icon{color:#e6edf3;box-sizing:border-box;padding:4px}
      .identity-text{display:flex;flex-direction:column;gap:2px;min-width:0;text-align:left}
      .identity-name{font-size:15px;font-weight:600;color:#fff;line-height:1.22;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
      .identity-model{font-size:12px;font-weight:450;color:rgba(255,255,255,.58);line-height:1.25;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
      @media(max-width:599px){.identity{top:8px;left:8px;max-width:calc(100% - 16px);gap:7px;padding:6px 8px;border-radius:10px}.identity-image,.identity-icon{flex-basis:32px;width:32px;height:32px}.identity-name{font-size:14px}.identity-model{font-size:11px}}
      .message{color:rgba(255,255,255,.77);font-size:12px;line-height:1.5;max-width:94%;
        overflow-wrap:anywhere;text-shadow:0 1px 2px rgba(0,0,0,.3)}
      .viewport[data-state="error"] .message{color:#eab8ad}
      @media(max-width:599px){.card{border-radius:12px}.main-button{width:clamp(40px,5.5vw,54px);height:clamp(40px,5.5vw,54px)}}
      @media(prefers-reduced-motion:reduce){.spinner{animation-duration:1.8s}.main-button{transition:none}}
        #shade{position:absolute;bottom:0;left:0;right:0;height:78px;z-index:4;
      background:linear-gradient(transparent,rgba(0,0,0,.48));opacity:0;pointer-events:none;
      transition:opacity .22s ease}
    #controls{position:absolute;left:8px;right:8px;bottom:7px;
      z-index:5;display:flex;align-items:center;justify-content:space-between;
      opacity:0;visibility:hidden;transform:translateY(3px);pointer-events:none;
      transition:opacity .20s ease,transform .20s ease,visibility 0s linear .20s}
    .viewport.live.controls-visible #controls{opacity:1;visibility:visible;transform:translateY(0);
      transition:opacity .18s ease,transform .18s ease;pointer-events:auto}
    .viewport.live.controls-visible #shade{opacity:1}
     .viewport[data-pip="pending"] #controls,.viewport[data-pip="active"] #controls{
       visibility:hidden!important;opacity:0!important;pointer-events:none!important;transition:none!important}
     .viewport[data-pip="pending"] #shade,.viewport[data-pip="active"] #shade{
       opacity:0!important;transition:none!important}
    /* Card mode does not use the phone safe-area; real fullscreen does. */
    .viewport.fullscreen-active #controls{bottom:max(7px,env(safe-area-inset-bottom))}
    .cluster{display:flex;align-items:center;gap:4px}
    .control{appearance:none;display:inline-flex;align-items:center;justify-content:center;
      flex:0 0 36px;width:36px;height:36px;margin:0;padding:0;cursor:pointer;
      color:#fff;background:transparent;border:0;border-radius:8px;
      touch-action:manipulation;-webkit-tap-highlight-color:transparent}
    .control:disabled{opacity:.55;cursor:default}
    .control:hover,.control:focus-visible{background:rgba(255,255,255,.14)}
    .control:focus-visible{outline:2px solid rgba(255,255,255,.86);outline-offset:1px}
    .control svg{display:block;flex:none;width:22px;height:22px;stroke:currentColor;
      stroke-width:2.05;fill:none;stroke-linejoin:round;stroke-linecap:round;pointer-events:none}
    #fullscreen svg{width:22px;height:22px}
    #screenshot svg{width:23px;height:23px;stroke-width:1.98}
    #pip svg{width:26px;height:26px;stroke-width:1.75}
     #ptz svg{width:24px;height:24px;stroke-width:1.65}
    .control[hidden]{display:none!important}
    #quality{flex:0 0 auto;width:auto;min-width:36px;padding:0 5px;font-size:13px;font-weight:500;white-space:nowrap;cursor:pointer;user-select:none}
    #quality:hover,#quality:focus-visible{background:transparent}
    #quality-label{display:inline-block;border:1px solid rgba(255,255,255,.86);border-radius:4px;padding:3px 6px;line-height:1.2;pointer-events:none}
    #quality-anchor{position:relative;flex:none;display:flex;align-items:center}
    #quality-menu{position:absolute;bottom:calc(100% + 8px);left:50%;transform:translateX(-50%);
      min-width:80px;width:max-content;max-width:140px;padding:4px;box-sizing:border-box;
      border-radius:10px;background:rgba(23,29,35,.70);-webkit-backdrop-filter:blur(8px);backdrop-filter:blur(8px);color:white;box-shadow:0 2px 12px #0004;
      display:flex;flex-direction:column;gap:2px;z-index:2;max-height:var(--quality-max-height,140px);overflow-y:auto;overscroll-behavior:contain}
     .quality-option{flex-shrink:0;appearance:none;border:0;background:transparent;color:inherit;min-height:32px;
      padding:5px 12px;border-radius:7px;font:inherit;font-size:13px;font-weight:500;cursor:pointer;white-space:nowrap}
    .quality-option[aria-checked="true"]{color:#83c5ff;background:transparent}
    .quality-option:hover,.quality-option:active,.quality-option:focus-visible{background:transparent}
    .quality-option:focus-visible{outline:1px solid #ffffffa0;outline-offset:-2px}
    .quality-option:disabled{opacity:.55;cursor:default}
    .quality-note{font-size:12px;padding:6px;text-align:center;white-space:nowrap}
    #quality-menu[hidden]{display:none!important}
    #sound svg{width:23px;height:23px}
    #talk svg{width:22px;height:22px;stroke-width:2.05}
    #talk[data-talk-state="starting"] svg{animation:talk-pulse 1.1s ease-in-out infinite}
    #talk-badge{display:none!important}
    @keyframes talk-pulse{0%,100%{opacity:1}50%{opacity:.4}}
    #toast{position:absolute;top:10px;left:50%;transform:translateX(-50%);z-index:6;
      max-width:92%;padding:6px 10px;border-radius:7px;background:rgba(12,20,31,.8);
      font:12px/1.4 -apple-system,BlinkMacSystemFont,sans-serif;color:#f0f3f8;
      pointer-events:none;opacity:0;transition:opacity .2s ease}
    #toast.on{opacity:1}

.viewport:fullscreen,.viewport:-webkit-full-screen{width:100vw!important;height:100vh!important;height:100dvh!important;aspect-ratio:auto;background:#03070a}
.viewport:fullscreen .video,.viewport:-webkit-full-screen .video{height:100%;width:100%}
[hidden]{display:none!important}

</style>
    <div class="card shell">
      <div class="viewport" data-state="idle">
        <div class="frame-slot video"></div>
        <div class="gesture-surface" aria-hidden="true"></div>
        <div class="pip-placeholder" hidden aria-live="polite" aria-label="画中画播放中">
          <div class="pip-placeholder-icon" aria-hidden="true">
            <svg viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="14" rx="2"></rect><path d="M13 12h6v5h-6z"></path></svg>
          </div>
          <div class="pip-placeholder-title">画中画播放中</div>
          <div class="pip-placeholder-subtitle">关闭悬浮窗口后自动恢复实时画面</div>
        </div>
          <div id="shade" aria-hidden="true"></div>
  <div id="controls" aria-label="视频控制">
    <div class="cluster">
      <button class="control" id="fullscreen" type="button" aria-label="全屏" title="全屏">
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 8V5a2 2 0 0 1 2-2h3"/><path d="M16 3h3a2 2 0 0 1 2 2v3"/><path d="M21 16v3a2 2 0 0 1-2 2h-3"/><path d="M8 21H5a2 2 0 0 1-2-2v-3"/></svg>
      </button>
      <button class="control" id="screenshot" type="button" aria-label="保存当前画面截图" title="截图">
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14.25 4h-4.5L7.5 7H5a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-2.5z"/><circle cx="12" cy="13.5" r="3"/></svg>
      </button>
      <button class="control" id="pip" type="button" aria-label="进入画中画" title="画中画">
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M21 9V7a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v10a2 2 0 0 0 2 2h7"/><rect x="12" y="12" width="9" height="7" rx="1"/></svg>
      </button>
      <div id="quality-anchor">
        <button class="control" id="quality" type="button" aria-label="画质" aria-haspopup="menu" aria-expanded="false"><span id="quality-label">画质</span></button>
        <div id="quality-menu" role="menu" aria-label="可用画质" hidden></div>
      </div>
      <button class="control" id="ptz" type="button" aria-label="云台控制" title="云台控制" aria-expanded="false" hidden>
        <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="3.3"/><path d="M8.7 4.2 12 1.6 15.3 4.2 M8.7 19.8 12 22.4 15.3 19.8 M4.2 8.7 1.6 12 4.2 15.3 M19.8 8.7 22.4 12 19.8 15.3"/></svg>
      </button>
    </div>
    <div class="cluster">
      <button class="control" id="stop" type="button" aria-label="停止播放" title="停止播放">
        <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="5.2" y="5.2" width="13.6" height="13.6" rx="1.8"/></svg>
      </button>
      <button class="control" id="talk" type="button" aria-label="开启语音对讲" title="开启语音对讲" aria-pressed="false" hidden>
        <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0"/><path d="M12 18v3"/><path d="M8.5 21h7"/><path d="m4 4 16 16"/></svg>
      </button>
      <button class="control" id="sound" type="button" aria-label="开启声音" title="开启声音" aria-pressed="false" hidden>
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M11 5 6 9H3v6h3l5 4z"/><path d="m16 9 5 6m0-6-5 6"/></svg>
      </button>
    </div>
  </div>
  <div id="toast" role="status" aria-live="polite"></div>
  <button id="talk-badge" type="button" aria-label="结束语音对讲" title="点击挂断对讲" hidden><span class="talk-dot" aria-hidden="true"></span><span id="talk-timer">通话中 00:00</span></button>
  <div id="ptz-panel" role="group" aria-label="云台控制" hidden>
    <div id="ptz-sector" aria-hidden="true"></div>
    <button type="button" class="ptz-arrow" data-direction="UP" aria-label="向上"><svg viewBox="0 0 12 12"><path d="M2 8l4-4 4 4"/></svg></button>
    <button type="button" class="ptz-arrow" data-direction="DOWN" aria-label="向下"><svg viewBox="0 0 12 12"><path d="M2 4l4 4 4-4"/></svg></button>
    <button type="button" class="ptz-arrow" data-direction="LEFT" aria-label="向左"><svg viewBox="0 0 12 12"><path d="M8 2L4 6l4 4"/></svg></button>
    <button type="button" class="ptz-arrow" data-direction="RIGHT" aria-label="向右"><svg viewBox="0 0 12 12"><path d="M4 2l4 4-4 4"/></svg></button>
    <div id="ptz-ball" aria-label="云台摇杆"></div>
  </div>

<div class="identity" hidden>
          <img class="identity-image" alt="" decoding="async" draggable="false" referrerpolicy="no-referrer" hidden>
          <svg class="identity-icon" viewBox="0 0 40 42" aria-hidden="true"><rect x="5" y="6" width="30" height="24" rx="9" fill="#e9edf2"/><circle cx="20" cy="18" r="9" fill="#202832"/><circle cx="20" cy="18" r="5" fill="#536575"/><circle cx="18" cy="16" r="1.6" fill="#c7e1f0"/><path d="M16 30h8v5h6v3H10v-3h6z" fill="#c7d0d9"/></svg>
          <div class="identity-text"><div class="identity-name"></div><div class="identity-model" hidden></div></div>
        </div>
<div class="overlay" aria-live="polite">
          <button type="button" class="main-button" aria-label="播放萤石摄像机">${ICON_PLAY}</button>
          <button type="button" class="spinner" aria-label="取消加载" title="取消加载"></button>
          <div class="message" hidden></div>
        </div>
      </div>
    </div>`;

// Select only entities explicitly belonging to this integration; never use a
// friendly-name/suffix fallback or the first available camera.
function resolveCamera(hass, config) {
  const states = hass?.states || {};
  const serial = String(config.device_serial || '').trim().toUpperCase();
  const channel = Number(config.channel ?? 1);
  const match = s => s?.entity_id?.startsWith('camera.') &&
    s.attributes?.ezviz_app_integration_version &&
    (!serial || String(s.attributes.ezviz_app_device_serial || '').toUpperCase() === serial) &&
    (!serial && config.channel == null || Number(s.attributes.ezviz_app_device_channel) === channel);
  const explicit = config.entity || (String(config.camera || '').startsWith('camera.') ? config.camera : '');
  if (explicit) return match(states[explicit]) ? {entity:explicit} : {error:'指定的 App 摄像头不存在或设备不匹配'};
  if (!serial) return {error:'请配置 device_serial 或 camera 实体'};
  const found = Object.values(states).filter(match);
  return found.length === 1 ? {entity:found[0].entity_id} :
    {error:found.length ? '设备匹配不唯一，请指定 camera 实体' : '尚未添加此设备的 App 直连集成'};
}

// Digital viewport only: no changes to media, player, stream or camera.
class VideoViewportGesture {
  constructor(card, stage, layer, surface) {
    this.card=card;this.stage=stage;this.layer=layer;this.surface=surface;
    this.scale=1;this.x=0;this.y=0;this.touch=null;this.mouse=null;
    this.tap=null;this.tapTimer=null;this.lastTouch=-Infinity;this.suppressDoubleUntil=0;
    this.onResize=()=>this.clamp();
    const listen=(name,fn,options)=>surface.addEventListener(name,fn,options);
    listen('touchstart',e=>this.touchStart(e),{passive:false});
    listen('touchmove',e=>this.touchMove(e),{passive:false});
    listen('touchend',e=>this.touchEnd(e),{passive:false});
    listen('touchcancel',()=>this.cancel(),{passive:true});
    listen('wheel',e=>this.wheel(e),{passive:false});
    listen('pointerdown',e=>this.mouseDown(e));
    listen('pointermove',e=>this.mouseMove(e));
    listen('pointerup',e=>this.mouseEnd(e));
    listen('pointercancel',e=>this.mouseEnd(e));
    listen('lostpointercapture',e=>this.mouseEnd(e));
    listen('dblclick',e=>{
      if(!this.active()||e.sourceCapabilities?.firesTouchEvents||performance.now()-this.lastTouch<700||performance.now()<this.suppressDoubleUntil)return;
      e.preventDefault();this.toggleAt(this.point(e));this.card._showControls(true);
    });
  }
  active(){return this.stage.classList.contains('live')&&!this.card._pipBlocksControls()&&!this.stage.classList.contains('native-fullscreen');}
  connect(){
    if(typeof ResizeObserver==='function'&&!this.observer){this.observer=new ResizeObserver(this.onResize);this.observer.observe(this.stage);}
    window.addEventListener('resize',this.onResize);
  }
  disconnect(){this.observer?.disconnect();this.observer=null;window.removeEventListener('resize',this.onResize);this.reset();}
  point(e){const r=this.stage.getBoundingClientRect();return {x:e.clientX-r.left-r.width/2,y:e.clientY-r.top-r.height/2};}
  limits(scale=this.scale){
    const w=this.stage.clientWidth,h=this.stage.clientHeight,v=this.card._media;
    const vw=v?.videoWidth||w,vh=v?.videoHeight||h;
    const fit=vw>0&&vh>0?Math.min(w/vw,h/vh):0;
    return {x:Math.max(0,(vw*fit*scale-w)/2),y:Math.max(0,(vh*fit*scale-h)/2)};
  }
  set(scale,x=this.x,y=this.y){
    if(![scale,x,y].every(Number.isFinite))return;
    this.scale=Math.min(4,Math.max(1,scale));
    if(this.scale<=1.0001)this.scale=1;
    const b=this.limits();
    this.x=Math.max(-b.x,Math.min(b.x,x));this.y=Math.max(-b.y,Math.min(b.y,y));
    if(this.scale===1){this.x=0;this.y=0;}
    this.stage.classList.toggle('zoomed',this.scale>1);
    const transform=this.scale===1?'':'translate3d('+this.x+'px,'+this.y+'px,0) scale('+this.scale+')';
    if(this.layer.style.transform!==transform)this.layer.style.transform=transform;
  }
  clamp(){this.set(this.scale);}
  zoomAt(scale,from,to=from){
    scale=Math.min(4,Math.max(1,scale));
    const ratio=scale/this.scale;
    this.set(scale,to.x-(from.x-this.x)*ratio,to.y-(from.y-this.y)*ratio);
  }
  toggleAt(p){if(this.scale>1)this.set(1);else this.zoomAt(2,p);}
  clearTap(){clearTimeout(this.tapTimer);this.tapTimer=null;this.tap=null;}
  cancel(){
    this.touch=null;
    const id=this.mouse?.id;this.mouse=null;
    try{if(id!=null&&this.surface.hasPointerCapture(id))this.surface.releasePointerCapture(id);}catch(_){}
    this.clearTap();
  }
  reset(){this.cancel();this.suppressDoubleUntil=0;this.set(1);}
  wheel(e){
    if(!this.active()||!e.deltaY)return;
    if(this.scale===1&&e.deltaY>0&&!e.ctrlKey)return; // allow scroll down at original size
    e.preventDefault();this.clearTap();
    const unit=e.deltaMode===1?16:e.deltaMode===2?this.stage.clientHeight:1;
    this.zoomAt(this.scale*Math.exp(-Math.max(-400,Math.min(400,e.deltaY*unit))*.003),this.point(e));
  }
  mouseDown(e){
    if(!this.active()||e.pointerType==='touch'||e.button!==0||this.scale===1)return;
    this.mouse={id:e.pointerId,p:this.point(e),moved:false};
    try{this.surface.setPointerCapture(e.pointerId);}catch(_){}
  }
  mouseMove(e){
    const m=this.mouse;if(!m||m.id!==e.pointerId||!this.active())return;
    const p=this.point(e),dx=p.x-m.p.x,dy=p.y-m.p.y;
    if(Math.abs(dx)+Math.abs(dy)>0){m.moved=true;this.set(this.scale,this.x+dx,this.y+dy);}
    m.p=p;e.preventDefault();
  }
  mouseEnd(e){
    const m=this.mouse;if(!m||m.id!==e.pointerId)return;
    this.mouse=null;if(m.moved)this.suppressDoubleUntil=performance.now()+350;
    try{if(this.surface.hasPointerCapture(e.pointerId))this.surface.releasePointerCapture(e.pointerId);}catch(_){}
  }
  touches(e){return Array.from(e.touches).slice(0,2).map(t=>({...this.point(t),id:t.identifier}));}
  pair(points){const [a,b]=points;return {p:{x:(a.x+b.x)/2,y:(a.y+b.y)/2},d:Math.max(1,Math.hypot(a.x-b.x,a.y-b.y))};}
  touchStart(e){
    if(!this.active())return;
    this.lastTouch=performance.now();const points=this.touches(e);
    if(points.length>=2){
      if(e.cancelable)e.preventDefault();this.clearTap();
      this.touch={kind:'pinch',...this.pair(points),multi:true};return;
    }
    if(points.length===1){
      if(this.scale>1&&e.cancelable)e.preventDefault();
      const p=points[0];this.touch={kind:'single',p,start:p,at:performance.now(),moved:false,multi:false};
    }
  }
  touchMove(e){
    if(!this.active()||!this.touch)return;
    this.lastTouch=performance.now();const points=this.touches(e),t=this.touch;
    if(points.length>=2){
      if(e.cancelable)e.preventDefault();this.clearTap();
      const next=this.pair(points);
      if(t.kind==='pinch')this.zoomAt(this.scale*next.d/t.d,t.p,next.p);
      this.touch={kind:'pinch',...next,multi:true};return;
    }
    if(points.length!==1)return;
    const p=points[0];
    if(t.kind!=='single'||t.p.id!==p.id){this.touch={kind:'single',p,start:p,at:performance.now(),moved:true,multi:true};return;}
    if(Math.hypot(p.x-t.start.x,p.y-t.start.y)>8){t.moved=true;this.clearTap();}
    if(this.scale>1){
      if(e.cancelable)e.preventDefault();
      this.set(this.scale,this.x+p.x-t.p.x,this.y+p.y-t.p.y);
    }
    t.p=p;
  }
  touchEnd(e){
    if(!this.touch)return;
    this.lastTouch=performance.now();const t=this.touch,points=this.touches(e);
    if((t.multi||this.scale>1)&&e.cancelable)e.preventDefault();
    if(points.length>=2){this.touch={kind:'pinch',...this.pair(points),multi:true};return;}
    if(points.length===1){const p=points[0];this.touch={kind:'single',p,start:p,at:performance.now(),moved:true,multi:true};return;}
    this.touch=null;
    if(t.kind!=='single'||t.multi||t.moved||performance.now()-t.at>350||!this.active())return;
    const p=t.p,now=performance.now();
    if(this.tap&&now-this.tap.at<=300&&Math.hypot(p.x-this.tap.p.x,p.y-this.tap.p.y)<=28){
      this.clearTap();this.toggleAt(p);this.card._showControls(true);return;
    }
    this.clearTap();this.tap={p,at:now};
    this.tapTimer=setTimeout(()=>{
      this.tap=null;this.tapTimer=null;if(!this.active())return;
      if(this.card._qualityOpen){this.card._closeQuality();return;}
      if(this.card._ptz?.opened){this.card._ptz.close();return;}
      if(this.stage.classList.contains('controls-visible'))this.stage.classList.remove('controls-visible');
      else this.card._showControls(true);
    },300);
  }
}

const PTZ_VECTORS={UP:[0,-1],DOWN:[0,1],LEFT:[-1,0],RIGHT:[1,0]};
const PTZ_ANGLES={UP:0,RIGHT:90,DOWN:180,LEFT:270};
class PtzOverlay {
  constructor(card,stage,surface){
    this.card=card;this.stage=stage;this.surface=surface;this.panel=card._q('#ptz-panel');
    this.ball=card._q('#ptz-ball');this.sector=card._q('#ptz-sector');this.button=card._q('#ptz');
    this.arrows=[...this.panel.querySelectorAll('.ptz-arrow')];
    this.allowed=new Set();this.positions=new Map();this.opened=false;this.gesture=null;this.tx=null;
    this.onResize=()=>{if(this.opened)this.place();};this.onBlur=()=>this.close();
    this.button.addEventListener('click',()=>this.open());
    this.panel.addEventListener('pointerdown',e=>this.down(e));
    this.panel.addEventListener('pointermove',e=>this.move(e));
    for(const name of ['pointerup','pointercancel','lostpointercapture'])this.panel.addEventListener(name,e=>{
      if(this.gesture?.id===e.pointerId)this.finish();
    });
    this.panel.addEventListener('contextmenu',e=>e.preventDefault());
    this.panel.addEventListener('keydown',e=>{
      if(e.key==='Escape'){e.preventDefault();this.close();return;}
      const b=e.target.closest?.('.ptz-arrow');
      if(!b||![' ','Enter'].includes(e.key))return;
      e.preventDefault();if(e.repeat||this.gesture||this.tx)return;
      this.gesture={kind:'arrow',id:'keyboard'};
      this.arrow(b.dataset.direction);
    });
    this.panel.addEventListener('keyup',e=>{
      if(this.gesture?.id==='keyboard'&&[' ','Enter'].includes(e.key)){e.preventDefault();this.finish();}
    });
    this.panel.addEventListener('focusout',e=>{if(this.gesture?.id==='keyboard')this.finish();});
    // Accessible programmatic click. Pointer presses are handled above.
    this.panel.addEventListener('click',e=>{
      const b=e.target.closest?.('.ptz-arrow');
      if(e.detail===0&&b&&!this.gesture&&!this.tx&&this.opened){this.arrow(b.dataset.direction);this.finish();}
    });
    surface.addEventListener('click',e=>{
      if(!this.opened||e.sourceCapabilities?.firesTouchEvents||performance.now()-card._zoom.lastTouch<700||
         performance.now()<card._zoom.suppressDoubleUntil)return;
      this.close();
    });
  }
  connect(){
    if(typeof ResizeObserver==='function'&&!this.observer){this.observer=new ResizeObserver(this.onResize);this.observer.observe(this.stage);}
    window.addEventListener('resize',this.onResize);window.addEventListener('blur',this.onBlur);
  }
  disconnect(){this.close();this.observer?.disconnect();this.observer=null;window.removeEventListener('resize',this.onResize);window.removeEventListener('blur',this.onBlur);}
  update(live){
    const a=this.card._hass?.states?.[this.card._config?.entity]?.attributes||{};
    const raw=a.ezviz_app_integration_version===VERSION?a.ezviz_app_ptz_directions:null;
    const allowed=new Set(Array.isArray(raw)?raw.filter(d=>Object.hasOwn(PTZ_VECTORS,d)):[]);
    const changed=[...allowed].sort().join(',')!==[...this.allowed].sort().join(',');
    this.allowed=allowed;
    if(changed){
      for(const b of this.arrows)b.hidden=!allowed.has(b.dataset.direction);
      if(this.opened)this.close();
    }
    const available=allowed.size>0&&!this.card._pip&&!this.stage.classList.contains('native-fullscreen');
    this.button.hidden=!available;
    if(this.opened&&(!available||!live))this.close();
  }
  open(){
    if(this.opened||!this.allowed.size||!this.stage.classList.contains('live')||this.card._pip||this.stage.classList.contains('native-fullscreen'))return;
    this.card._zoom.cancel();clearTimeout(this.card._hideTimer);
    this.opened=true;this.entity=this.card._config.entity;this.panel.hidden=false;
    this.button.setAttribute('aria-expanded','true');this.button.blur();
    this.stage.classList.remove('controls-visible');this.stage.classList.add('ptz-open');this.place();
  }
  close(){
    this.finish();
    if(!this.opened)return;
    this.opened=false;this.panel.hidden=true;this.button.setAttribute('aria-expanded','false');
    this.stage.classList.remove('ptz-open','controls-visible');
    this.entity=null;
  }
  place(){
    if(!this.opened)return;
    const r=this.stage.getBoundingClientRect();
    if(r.width<=0||r.height<=0)return;
    const size=Math.max(1,Math.min(148,Math.max(112,r.width*.29),r.width-8,r.height-8));
    this.panel.style.width=size+'px';
    const p=this.positions.get(this.entity)||[.76,.56],rad=size/2+4;
    const x=Math.max(rad,Math.min(r.width-rad,p[0]*r.width));
    const y=Math.max(rad,Math.min(r.height-rad,p[1]*r.height));
    this.panel.style.left=x+'px';this.panel.style.top=y+'px';
  }
  paint(x,y,d,animate=false){
    this.ball.style.transition=animate?'transform .16s ease-out,background .16s':'none';
    this.ball.style.transform='translate(calc(-50% + '+x+'px),calc(-50% + '+y+'px))';
    this.ball.classList.toggle('active',!!d);
    this.sector.style.background=d?'conic-gradient(from '+(PTZ_ANGLES[d]-35)+'deg,#9ec7ff88,#a2caff33 70deg,transparent 70deg)':'none';
    for(const b of this.arrows)b.classList.toggle('active',b.dataset.direction===d);
  }
  arrow(d){
    if(!this.allowed.has(d))return;
    const v=PTZ_VECTORS[d],dist=this.panel.offsetWidth*.28;
    this.paint(v[0]*dist,v[1]*dist,d);this.intent(d);
  }
  down(e){
    if(!this.opened||this.gesture||e.button!==0)return;
    const r=this.panel.getBoundingClientRect(),b=e.target.closest?.('.ptz-arrow');
    const kind=b?'arrow':e.target===this.ball?'ball':'panel';
    if(kind!=='panel'&&this.tx)return;
    this.gesture={id:e.pointerId,kind,dx:e.clientX-r.left-r.width/2,dy:e.clientY-r.top-r.height/2,direction:null};
    try{this.panel.setPointerCapture(e.pointerId);}catch(_){}
    if(b)this.arrow(b.dataset.direction);
    e.preventDefault();e.stopPropagation();
  }
  move(e){
    const g=this.gesture;
    if(!g||g.id!==e.pointerId||g.kind==='arrow')return;
    const r=this.panel.getBoundingClientRect(),s=this.stage.getBoundingClientRect();
    if(g.kind==='panel'){
      const rad=r.width/2+4,x=Math.max(rad,Math.min(s.width-rad,e.clientX-s.left-g.dx));
      const y=Math.max(rad,Math.min(s.height-rad,e.clientY-s.top-g.dy));
      this.positions.set(this.entity,[x/s.width,y/s.height]);this.place();return;
    }
    const x=e.clientX-r.left-r.width/2-g.dx,y=e.clientY-r.top-r.height/2-g.dy;
    const len=Math.hypot(x,y),f=Math.min(1,r.width*.33/Math.max(1,len));
    let d=null;
    if(len>=Math.max(8,r.width*.075)){
      d=Math.abs(x)>Math.abs(y)?(x>0?'RIGHT':'LEFT'):(y>0?'DOWN':'UP');
      // Hysteresis around the diagonal: do not bounce between two axes.
      if(g.direction&&d!==g.direction){
        const old=PTZ_VECTORS[g.direction],next=PTZ_VECTORS[d];
        const oldProjection=x*old[0]+y*old[1],newProjection=x*next[0]+y*next[1];
        if(oldProjection>0&&newProjection<oldProjection*1.25)d=g.direction;
      }
      if(!this.allowed.has(d))d=null;
    }
    g.direction=d;this.paint(x*f,y*f,d);this.intent(d);
  }
  intent(d){
    if(d&&!this.allowed.has(d))return;
    let t=this.tx;
    if(!t&&d){
      const viewer=crypto.randomUUID?.()||Array.from(crypto.getRandomValues(new Uint8Array(16)),x=>x.toString(16).padStart(2,'0')).join('');
      t=this.tx={entity:this.entity,hass:this.card._hass,viewer,desired:null,sent:null,running:false,ended:false,timer:null};
      // The server has its own independent watchdog; UI also stops at 5 s.
      t.timer=setTimeout(()=>{if(this.tx===t){this.finish();this.card._toast('已达到单次云台控制时限');}},5000);
    }
    if(!t)return;
    if(t.ended&&d)return;
    t.desired=d;void this.pump(t);
  }
  async ws(t,d){
    return await bounded(t.hass.callWS({type:'ezviz_app/ptz',entity_id:t.entity,viewer:t.viewer,direction:d||'STOP'}),16000);
  }
  async pump(t){
    if(t.running)return;t.running=true;
    try{
      while(t.desired!==t.sent){
        const d=t.desired;
        const response=await this.ws(t,d);
        if(response?.state!==(d?'moving':'idle'))throw Error('ptz_unconfirmed');
        t.sent=d;
      }
    }catch(err){
      // START may have been applied even when the reply is lost. Always ask
      // the same server-side owner to STOP; another owner's motion is untouched.
      t.ended=true;t.desired=null;
      this.card._toast('云台控制失败，请检查设备是否已停止');
      if(this.tx===t){this.releaseGesture();this.paint(0,0,null,true);}
      try{await this.ws(t,null);}catch(_){}
      t.sent=null;
    }finally{
      t.running=false;
      if(t.ended&&t.desired===null&&t.sent===null){clearTimeout(t.timer);if(this.tx===t)this.tx=null;}
    }
  }
  releaseGesture(){
    const id=this.gesture?.id;this.gesture=null;
    try{if(typeof id==='number'&&this.panel.hasPointerCapture(id))this.panel.releasePointerCapture(id);}catch(_){}
  }
  finish(){
    this.releaseGesture();this.paint(0,0,null,true);
    const t=this.tx;if(!t)return;
    clearTimeout(t.timer);t.ended=true;t.desired=null;void this.pump(t);
  }
}

function pcm16ToBase64(samples){
  const bytes=new Uint8Array(samples.buffer,samples.byteOffset,samples.byteLength);
  let bin='';
  for(let i=0;i<bytes.length;i+=2048){
    bin+=String.fromCharCode(...bytes.subarray(i,Math.min(bytes.length,i+2048)));
  }
  return btoa(bin);
}

const TALK_WORKLET_CODE=`class EzvizPcmCapture extends AudioWorkletProcessor{process(inputs){const ch=inputs[0]&&inputs[0][0];if(ch&&ch.length){this.port.postMessage(new Float32Array(ch));}return true;}}registerProcessor('ezviz-pcm-capture',EzvizPcmCapture);`;

class TalkOverlay {
  constructor(card, stage) {
    this.card=card;this.stage=stage;
    this.button=card._q('#talk');this.badge=card._q('#talk-badge');this.timerEl=card._q('#talk-timer');
    this.supported=false;this.mode='none';this.active=false;this.starting=false;
    this.tx=null;this.onBlur=()=>this.stop('blur');
    this.button.addEventListener('click',()=>void this.toggle());
    this.badge.addEventListener('click',()=>void this.stop('user'));
  }
  connect(){window.addEventListener('blur',this.onBlur);}
  disconnect(){this.stop('disconnect');window.removeEventListener('blur',this.onBlur);}
  update(live){
    // Strict API-driven capability check; never hardcoded by model, name or serial.
    const a=this.card._hass?.states?.[this.card._config?.entity]?.attributes||{};
    const matched=a.ezviz_app_integration_version===VERSION;
    const supported=matched&&a.ezviz_app_talk_supported===true;
    const mode=supported&&['full_duplex','half_duplex'].includes(a.ezviz_app_talk_mode)?a.ezviz_app_talk_mode:(supported?'full_duplex':'none');
    const changed=supported!==this.supported||mode!==this.mode;
    this.supported=supported;this.mode=mode;
    if(changed&&this.tx)this.stop('capability_changed');
    const available=supported&&!this.card._pip&&!this.stage.classList.contains('native-fullscreen');
    this.button.hidden=!available;
    this.button.disabled=this.starting;
    if(this.tx&&(!available||!live))this.stop('unavailable');
    if(this.tx&&this.active&&matched&&a.ezviz_app_talk_state==='idle'&&performance.now()-this.tx.startedPerf>1500){
      const err=a.ezviz_app_talk_error;
      this.stop('remote_ended',err==='idle_timeout'?'对讲空闲超时已自动挂断':'对讲已结束');
    }
    this._renderButton();
  }
  _renderButton(){
    const on=this.active||this.starting;
    const label=this.starting?'正在连接对讲…':this.active?'结束语音对讲':'开启语音对讲';
    this.button.title=label;this.button.setAttribute('aria-label',label);
    this.button.setAttribute('aria-pressed',String(on));
    this.button.dataset.talkState=this.starting?'starting':this.active?'talking':'idle';
    const svg=this.button.querySelector('svg');
    if(svg)svg.innerHTML=on?'<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0"/><path d="M12 18v3"/><path d="M8.5 21h7"/>':'<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0"/><path d="M12 18v3"/><path d="M8.5 21h7"/><path d="m4 4 16 16"/>';
    if(this.badge)this.badge.hidden=true;
  }
  async toggle(){
    if(this.active||this.starting){this.stop('user');this.card._scheduleHide(3000);return;}
    await this.start();
  }
  async start(){
    if(!this.supported||this.active||this.starting||!this.stage.classList.contains('live')||this.card._pipBlocksControls())return;
    if(!window.isSecureContext||!navigator.mediaDevices?.getUserMedia){
      this.card._toast('浏览器限制：语音对讲需通过 HTTPS 安全连接访问');return;
    }
    const entity=this.card._config?.entity,hass=this.card._hass;
    if(!entity||!hass)return;
    this.card._enforceCrossDeviceAudioMutex();
    const viewer=crypto.randomUUID?.()||Array.from(crypto.getRandomValues(new Uint8Array(16)),x=>x.toString(16).padStart(2,'0')).join('');
    const tx={entity,hass,viewer,ended:false,stream:null,ctx:null,source:null,node:null,sink:null,
      startedPerf:performance.now(),targetRate:8000,restoreMute:null,inFlight:0,pcmAcc:[],accLen:0};
    this.tx=tx;this.starting=true;this._renderButton();clearTimeout(this.card._hideTimer);
    try{
      const media=await bounded(navigator.mediaDevices.getUserMedia({
        audio:{echoCancellation:true,noiseSuppression:true,autoGainControl:true,channelCount:1}
      }),12000);
      if(this.tx!==tx||tx.ended){for(const tr of media.getTracks())tr.stop();return;}
      tx.stream=media;
      const reply=await bounded(hass.callWS({type:'ezviz_app/talk_start',entity_id:entity,viewer}),14000);
      if(this.tx!==tx||tx.ended)return;
      tx.targetRate=reply?.sample_rate===16000?16000:8000;
      await this._startCapture(tx);
      if(this.tx!==tx||tx.ended)return;
      this.starting=false;this.active=true;tx.startedPerf=performance.now();
      this.card._enforceCrossDeviceAudioMutex();
      // Keep speaker independent on full-duplex devices; only half-duplex mutes while transmitting to avoid howling.
      const v=this.card._media;
      if(v&&this.mode==='half_duplex'&&!v.muted){
        tx.restoreMute=false;this.card._suppressMuteSync=true;v.muted=true;if(this.card._view)this.card._view.muted=true;this.card._suppressMuteSync=false;
      }
      this._renderButton();
      this.card._scheduleHide(3000);
    }catch(err){
      if(this.tx!==tx)return;
      const code=String(err?.code||''),name=String(err?.name||'');
      const msg=name==='NotAllowedError'||name==='PermissionDeniedError'?'麦克风权限被拒绝，请在浏览器设置中允许麦克风':
        name==='NotFoundError'?'未检测到可用的麦克风设备':
        code==='busy'?'其他用户正在对讲中，请稍后再试':
        code==='unauthorized'?'当前账号无对讲控制权限':
        code==='not_supported'?'该设备不支持语音对讲':
        '对讲连接失败，请稍后重试';
      this.stop('error',msg);
    }
  }
  async _startCapture(tx){
    const Ctx=window.AudioContext||window.webkitAudioContext;
    if(typeof Ctx!=='function')throw Error('audio_context_unavailable');
    let ctx;
    try{ctx=new Ctx({sampleRate:tx.targetRate,latencyHint:'interactive'});}catch(_){ctx=new Ctx();}
    tx.ctx=ctx;
    if(ctx.state==='suspended')await ctx.resume();
    const src=ctx.createMediaStreamSource(tx.stream);
    const sink=ctx.createGain();sink.gain.value=0;sink.connect(ctx.destination);
    tx.source=src;tx.sink=sink;
    const onFloat=input=>this._pushFloatFrame(tx,input,ctx.sampleRate);
    if(ctx.audioWorklet&&typeof Blob==='function'&&typeof URL?.createObjectURL==='function'){
      let blobUrl='';
      try{
        blobUrl=URL.createObjectURL(new Blob([TALK_WORKLET_CODE],{type:'application/javascript'}));
        await ctx.audioWorklet.addModule(blobUrl);
        const node=new AudioWorkletNode(ctx,'ezviz-pcm-capture',{numberOfInputs:1,numberOfOutputs:1,channelCount:1});
        node.port.onmessage=e=>{if(e.data)onFloat(e.data);};
        src.connect(node);node.connect(sink);tx.node=node;
        return;
      }catch(_){
      }finally{if(blobUrl)URL.revokeObjectURL(blobUrl);}
    }
    const proc=ctx.createScriptProcessor(1024,1,1);
    proc.onaudioprocess=e=>onFloat(e.inputBuffer.getChannelData(0));
    src.connect(proc);proc.connect(sink);tx.node=proc;
  }
  _pushFloatFrame(tx,floatData,inRate){
    if(this.tx!==tx||tx.ended||!floatData?.length)return;
    const outRate=tx.targetRate;
    let outLen=floatData.length;
    let pcm;
    if(inRate===outRate){
      pcm=new Int16Array(outLen);
      for(let i=0;i<outLen;i++){
        const s=Math.max(-1,Math.min(1,floatData[i]));
        pcm[i]=s<0?s*32768:s*32767;
      }
    }else{
      const ratio=inRate/outRate;
      outLen=Math.max(1,Math.round(floatData.length/ratio));
      pcm=new Int16Array(outLen);
      for(let i=0;i<outLen;i++){
        const pos=i*ratio,idx=Math.floor(pos),frac=pos-idx;
        const a=floatData[Math.min(idx,floatData.length-1)];
        const b=floatData[Math.min(idx+1,floatData.length-1)];
        const s=Math.max(-1,Math.min(1,a+(b-a)*frac));
        pcm[i]=s<0?s*32768:s*32767;
      }
    }
    tx.pcmAcc.push(pcm);tx.accLen+=pcm.length;
    // Batch ~100 ms per WebSocket frame (800 samples @ 8 kHz, 1600 @ 16 kHz)
    const batchSamples=outRate===16000?1600:800;
    if(tx.accLen<batchSamples)return;
    const merged=new Int16Array(tx.accLen);
    let offset=0;
    for(const part of tx.pcmAcc){merged.set(part,offset);offset+=part.length;}
    tx.pcmAcc=[];tx.accLen=0;
    if(tx.inFlight>=3)return;
    tx.inFlight++;
    const b64=pcm16ToBase64(merged);
    tx.hass.callWS({type:'ezviz_app/talk_audio',entity_id:tx.entity,viewer:tx.viewer,pcm_b64:b64,sample_rate:outRate})
      .catch(err=>{
        if(this.tx===tx&&!tx.ended&&err?.code==='not_active')this.stop('remote_ended','对讲连接已断开');
      })
      .finally(()=>{tx.inFlight=Math.max(0,tx.inFlight-1);});
  }
  stop(reason='user',toastMessage=''){
    const tx=this.tx;
    this.tx=null;this.active=false;this.starting=false;
    if(tx){
      tx.ended=true;
      try{if(tx.node?.port)tx.node.port.onmessage=null;tx.node?.disconnect?.();}catch(_){}
      try{tx.source?.disconnect?.();tx.sink?.disconnect?.();}catch(_){}
      try{if(tx.ctx&&tx.ctx.state!=='closed')void tx.ctx.close().catch(()=>{});}catch(_){}
      if(tx.stream){for(const tr of tx.stream.getTracks()){try{tr.stop();}catch(_){}}}
      if(tx.restoreMute===false&&!this.card._soundMuted&&this.card._media&&this.card._hasPlayableAudio()){
        this.card._suppressMuteSync=true;this.card._media.muted=false;if(this.card._view)this.card._view.muted=false;this.card._suppressMuteSync=false;
      }
      void tx.hass.callWS({type:'ezviz_app/talk_stop',entity_id:tx.entity,viewer:tx.viewer}).catch(()=>{});
    }
    this._renderButton();
    if(toastMessage)this.card._toast(toastMessage);
  }
}

class EzvizCameraCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({mode:"open"});
    this._generation=0;this._isPlaying=false;this._activePlayer="none";this._view=null;this._status="点击播放";
    this._attempts=[];this._recoveries=0;this._firstFrameMs=null;this._timer=null;
    this.shadowRoot.innerHTML = HTML;
    this._requested = null;
    this._bindingError = '';
    this._media = null;
    this._mediaListeners = [];
    this._hideTimer = this._toastTimer = this._offTimer = this._detachTimer = null;
    this._presentationTimer = null;
    this._pipRequest=null;this._fullIntent=null;this._fullReturn=null;
    this._qualityOpen=false;this._qualityBusy=false;this._qualityRequest=0;this._qualityRevision=null;this._qualityCycle=null;
    this._pip = false; this._nativeFull = false; this._presentationPending = false;
    this._offscreen = false;
    this._soundMuted = true;
    this._suppressMuteSync = false;
    this._readySince = null;
    this._rtcAudioStatsKnown = false;
    this._rtcAudioPackets = null;
    this._rtcAudioBytes = null;
    this._rtcStatsAt = 0;
    this._rtcStatsPending = false;
    this._routeAtStart = '';
    this._resumeIntent = null;
    this._identityImage = '';
    this._identityCandidates = [];
    this._identityIndex = -1;
    this._mobile = /Android|iPhone|iPad|iPod/i.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
    this._onRoute = () => {
      if ((this._isPlaying || this._resumeIntent) && this._routeAtStart !== location.pathname) void this.stopForNavigation();
    };
    this._onVisibility = () => {
      if (document.hidden) {
        this._closeQuality();this._ptz.close();this._talk.stop('hidden');
        if (this._mobile && this._isPlaying && !this._isPresented()) this._suspend();
      } else {
        this._lastAdvance=performance.now();
        this._resumeIfVisible();this._recoverFullscreen();
      }
    };
    this._onFullscreen = () => {this._syncPresentation();};
    const identityImage=this._q('.identity-image');
    identityImage.addEventListener('error',()=>{this._showNextIdentityImage();});
    this._q('.main-button').addEventListener('click', () => this._begin());
    this._q('.spinner').addEventListener('click', () => this._stop('cancel')); 
    this._q('#stop').addEventListener('click', () => this._stop('user'));
    this._q('#sound').addEventListener('click', () => this._toggleSound());
    this._q('#screenshot').addEventListener('click', () => this._screenshot());
    this._q('#pip').addEventListener('click', () => this._togglePiP());
    this._q('#fullscreen').addEventListener('click', () => this._toggleFullscreen());
    const stage=this._q('.viewport');
    stage.addEventListener('pointermove', e => {if(e.pointerType==='mouse')this._showControls(false);}, {passive:true});
    stage.addEventListener('pointerenter', e => {if(e.pointerType==='mouse')this._showControls(false);});
    stage.addEventListener('pointerleave', e => {if(e.pointerType==='mouse')this._scheduleHide(800);});
    this._zoom = new VideoViewportGesture(this, stage, this._q('.video'), this._q('.gesture-surface'));
    this._ptz = new PtzOverlay(this,stage,this._q('.gesture-surface'));
    this._talk = new TalkOverlay(this,stage);
    this._q('#quality').addEventListener('click',()=>void this._toggleQuality());
    stage.addEventListener('pointerdown',e=>{
      if(this._qualityOpen&&!e.composedPath().includes(this._q('#quality-anchor')))this._closeQuality();
    },true);
    stage.addEventListener('click',e=>{if(this._qualityOpen&&!e.composedPath().includes(this._q('#quality-anchor')))this._closeQuality();},true);
    this._q('#quality-menu').addEventListener('keydown',e=>{if(e.key==='Escape'){this._closeQuality();this._q('#quality').focus();}});
    stage.addEventListener('focusin',()=>this._showControls(true));
    stage.addEventListener('focusout',()=>this._scheduleHide(800));
    this._status='点击播放';this._updateStatus();
  }
  _q(s) {return this.shadowRoot.querySelector(s);}
  static getStubConfig(){return {device_serial:'',channel:1,muted:true,autoplay:false};}
  setConfig(config){
    if(!config||typeof config!=='object')throw Error('EZVIZ 卡片配置错误');
    if(!config.entity&&!config.camera&&!config.device_serial)throw Error('请配置 device_serial 或 entity');
    const channel=Number(config.channel??1);
    if(!Number.isInteger(channel)||channel<1||channel>255)throw Error('channel 配置错误');
    const next={...config,muted:config.muted!==false};
    const changed=JSON.stringify(next)!==JSON.stringify(this._requested);
    if(changed&&(this._isPlaying||this._resumeIntent))this._stop('config_changed');
    this._requested=next;
    if(changed){this._qualityCycle=null;this._autoplayStarted=false;this._config=null;this._diag=null;this._bindingError='';this._status='点击播放';this._updateQuality();}
    if(this._hass)this.hass=this._hass;
    this._updateStatus();
  }
  set hass(hass){
    this._hass=hass;
    if(!this._requested)return;
    const bound=resolveCamera(hass,this._requested);
    if(!bound.entity){
      if(this._isPlaying||this._resumeIntent)this._stop('binding_lost');
      this._config=null;this._diag=null;this._bindingError=bound.error;this._updateIdentity();this._updateStatus();this._updateQuality();return;
    }
    if(this._config?.entity!==bound.entity){
      if(this._isPlaying||this._resumeIntent)this._stop('binding_changed');
      this._config={...this._requested,entity:bound.entity,};
      this._diag=null;this._qualityRevision=null;this._status='点击播放';
    }
    this._bindingError='';
    this._diag=this._findDiagnostics(hass);
    if(this._needsReauth() && this._isPlaying && !this._ready){
      const record=this._attempts.at(-1);
      if(record)record.result='needs_auth_verification';
      this._stop('reauth');
    }
    const revision=hass.states?.[this._config.entity]?.attributes?.ezviz_app_quality_revision;
    if(Number.isInteger(revision)){
      if(this._qualityRevision!==null&&revision>this._qualityRevision&&this._isPlaying&&!this._qualityBusy){
        // Other clients may have changed quality. Retain the known options but
        // remove the stale selection until new source diagnostics arrive.
        if(this._qualityCycle?.snapshot){
          this._qualityCycle.snapshot={...this._qualityCycle.snapshot,current_video_level:null};
          this._qualityCycle.observed=this._diag?.attributes?.ezviz_app_camera_quality_observed_at_utc??this._qualityCycle.observed;
        }
        this._qualityRevision=revision;this._restartQuality();
      }else if(!this._qualityBusy&&(!this._isPlaying||this._qualityRevision===null))this._qualityRevision=revision;
    }
    this._updateIdentity();
    if(this._view)this._view.hass=hass;
    this._maybeAutoplay();
    this._updateStatus();
    this._updateQuality();
    this._updateSound();
  }

  _mergedAttrs(){
    const cam=this._hass?.states?.[this._config?.entity]?.attributes||{};
    const diag=this._diag?.attributes||{};
    return {...cam,...diag};
  }
  _deviceMutexKey(){
    const a=this._mergedAttrs();
    const serial=String(a.ezviz_app_device_serial||this._requested?.device_serial||'').trim().toUpperCase();
    if(serial)return 'serial:'+serial;
    const eid=String(this._config?.entity||this._requested?.entity||'').trim();
    return eid?'entity:'+eid:'';
  }
  _enforceCrossDeviceAudioMutex(){
    const myKey=this._deviceMutexKey();
    for(const other of (window.__ezvizCameraInstances||[])){
      if(!other||other===this)continue;
      const otherKey=other._deviceMutexKey?.()||'';
      if(myKey&&otherKey&&myKey===otherKey)continue;
      if(!other._soundMuted||(other._media&&!other._media.muted)){
        other._soundMuted=true;
        if(other._media){other._suppressMuteSync=true;other._media.muted=true;other._suppressMuteSync=false;}
        if(other._view)other._view.muted=true;
        other._updateSound?.();
      }
      if(other._talk?.active||other._talk?.starting||other._talk?.tx){
        other._talk.stop('device_mutex');
      }
    }
  }

  _normalizeIdentityImage(value){
    if(typeof value!=='string')return '';
    const v=value.trim();
    if(!v||v.length>1024||v.includes('..'))return '';
    if(/^\/local\/[A-Za-z0-9_./%-]+\.(?:png|webp|jpe?g|svg)$/i.test(v))return v;
    if(/^\/ezviz_app\/static\/[A-Za-z0-9_./%-]+\.(?:png|webp|jpe?g|svg)$/i.test(v))return v;
    try{
      const url=new URL(v);
      if(url.protocol!=='https:')return '';
      return url.href;
    }catch(_){return '';}
  }
  _defaultProductImage(name,model){
    const ptz='/ezviz_app/static/assets/ezviz-outdoor-ptz.webp',bullet='/ezviz_app/static/assets/ezviz-outdoor-bullet.webp';
    const m=String(model||'').trim();
    if(/^(?:CS-)?(?:C6|C7|C8|H8)[A-Z0-9-]*/i.test(m)||/\b(ptz|pan|tilt)\b/i.test(m))return ptz;
    if(/^(?:CS-)?(?:H3|H5)[A-Z0-9-]*/i.test(m)||/\bbullet\b/i.test(m))return bullet;
    // Legacy labels remain a fallback only when the model cannot classify the camera.
    const text=String(name||'');
    if(text.includes('屋前')||text.includes('云台')||text.includes('球机')||/\b(ptz|pan|tilt)\b/i.test(text))return ptz;
    if(text.includes('屋后')||text.includes('枪机')||text.includes('筒机')||/\bbullet\b/i.test(text))return bullet;
    return '';
  }
  _setIdentityCandidates(list){
    const next=[];
    for(const item of list){const v=this._normalizeIdentityImage(item);if(v&&!next.includes(v))next.push(v);}
    if(JSON.stringify(next)===JSON.stringify(this._identityCandidates))return;
    this._identityCandidates=next;this._identityIndex=-1;this._identityImage='';
    this._showNextIdentityImage(true);
  }
  _showNextIdentityImage(reset=false){
    const img=this._q('.identity-image'),icon=this._q('.identity-icon');
    if(reset)this._identityIndex=-1;
    let src='';
    while(++this._identityIndex<this._identityCandidates.length){
      src=this._identityCandidates[this._identityIndex];
      if(src)break;
    }
    if(!src){
      this._identityImage='';
      try{img.removeAttribute('src');}catch(_){ }
      img.hidden=true;icon.toggleAttribute('hidden',false);return;
    }
    this._identityImage=src;
    icon.toggleAttribute('hidden',true);img.hidden=false;
    if(img.src!==src)img.src=src;
  }
  _updateIdentity(){
    const a=this._hass?.states?.[this._config?.entity]?.attributes||{};
    const cfg=this._requested||{};
    const entity=this._hass?.entities?.[this._config?.entity];
    const device=this._hass?.devices?.[entity?.device_id];
    const clean=v=>typeof v==='string'?v.trim():'';
    const name=clean(cfg.name)||clean(device?.name_by_user)||clean(a.ezviz_app_device_name)||clean(device?.name)||clean(a.friendly_name).replace(/\s*实时画面$/,'')||'萤石摄像头';
    const model=clean(cfg.model)||clean(a.ezviz_app_device_model)||clean(device?.model);
    const interfaceImage=clean(a.ezviz_app_product_image);
    const identity=this._q('.identity'), nameEl=this._q('.identity-name'), modelEl=this._q('.identity-model');
    if(nameEl.textContent!==name)nameEl.textContent=name;
    if(modelEl.textContent!==model)modelEl.textContent=model;
    modelEl.hidden=!model;
    this._setIdentityCandidates([interfaceImage, clean(cfg.product_image), this._defaultProductImage(name,model)]);
    identity.hidden=!this._config||this._q('.viewport').dataset.state==='live';
  }
  _needsReauth(){
    if(!this._config)return false;
    const camera=this._hass?.states?.[this._config.entity];
    return [camera,this._diag].some(s=>{
      const a=s?.attributes;
      if(!a||s.state==='unavailable'||s.state==='unknown')return false;
      // Older backends lack the attribute; newer ones only block on a rejected refresh.
      const refresh=a.ezviz_app_auth_refresh_state;
      if(refresh!==undefined&&!['rejected','unmanaged'].includes(refresh))return false;
      return a.ezviz_app_cloud_probe_state==='needs_auth_verification' ||
        (a.ezviz_app_video_stage==='stream_error' && [401,403].includes(a.ezviz_app_cloud_http_status));
    });
  }
  _findDiagnostics(hass){
    const states=hass?.states||{}, cam=states[this._config?.entity];
    const a=cam?.attributes||{};
    const matches=s=>s?.entity_id?.startsWith('sensor.')&&s.attributes?.ezviz_app_integration_version&&
      !!a.ezviz_app_device_serial&&s.attributes.ezviz_app_device_serial===a.ezviz_app_device_serial&&
      Number(s.attributes.ezviz_app_device_channel)===Number(a.ezviz_app_device_channel);
    const explicit=states[this._config?.diagnostic];
    if(matches(explicit))return explicit;
    const found=Object.values(states).filter(matches);
    // Camera itself exposes the same backend health; fail safe on ambiguity.
    return found.length===1?found[0]:cam||null;
  }
  getCardSize(){return 4;}
  connectedCallback(){
    (window.__ezvizCameraInstances ||= new Set()).add(this);
    window.addEventListener('location-changed',this._onRoute);window.addEventListener('popstate',this._onRoute);
    window.addEventListener('pagehide',this._onPageHide ||= ()=>this._stop('pagehide'));
    document.addEventListener('visibilitychange',this._onVisibility);
    document.addEventListener('fullscreenchange',this._onFullscreen);document.addEventListener('webkitfullscreenchange',this._onFullscreen);
    this.shadowRoot.addEventListener('fullscreenchange',this._onFullscreen);
    if(typeof IntersectionObserver==='function'&&!this._intersection){
      this._intersection=new IntersectionObserver(entries=>{
        this._offscreen=(entries[0]?.intersectionRatio??1)<.03;
        clearTimeout(this._offTimer);
        if(this._offscreen&&this._isPlaying)this._offTimer=setTimeout(()=>{
          if(this._offscreen&&!document.hidden&&!this._isPresented())this._stop('offscreen');
        },1800);
        if(!this._offscreen){this._resumeIfVisible();this._maybeAutoplay();}
      },{threshold:[0,.03]});this._intersection.observe(this);
    }
    this._zoom.connect();this._ptz.connect();this._talk.connect();
    if(typeof ResizeObserver==='function'){this._qualityResize=new ResizeObserver(()=>this._sizeQualityMenu());this._qualityResize.observe(this._q('.viewport'));}
    this._maybeAutoplay();
  }
  disconnectedCallback(){
    this._qualityResize?.disconnect();this._qualityResize=null;
    this._talk.disconnect();this._ptz.disconnect();this._zoom.disconnect();
    window.removeEventListener('location-changed',this._onRoute);window.removeEventListener('popstate',this._onRoute);
    window.removeEventListener('pagehide',this._onPageHide);
    document.removeEventListener('visibilitychange',this._onVisibility);
    document.removeEventListener('fullscreenchange',this._onFullscreen);document.removeEventListener('webkitfullscreenchange',this._onFullscreen);
    this.shadowRoot.removeEventListener('fullscreenchange',this._onFullscreen);
    this._intersection?.disconnect();this._intersection=null;clearTimeout(this._offTimer);
    this._stop('detached');window.__ezvizCameraInstances?.delete(this);
  }
  async stopForNavigation(){this._stop('navigation');}
  _suspend(){
    const intent={route:location.pathname,entity:this._config?.entity,muted:this._soundMuted};
    this._stop('hidden');this._resumeIntent=intent;
  }
  _resumeIfVisible(){
    const intent=this._resumeIntent;
    if(!intent||document.hidden||this._offscreen||!this.isConnected)return;
    this._resumeIntent=null;
    if(intent.route===location.pathname&&intent.entity===this._config?.entity&&!this._isPlaying)this._begin(intent.muted);
    else this._qualityCycle=null;
  }
  _maybeAutoplay(){if(this.isConnected&&this._config?.autoplay===true&&!this._needsReauth()&&!this._autoplayStarted&&!document.hidden&&!this._offscreen){this._autoplayStarted=true;this._begin();}}
  _findVideo(host){
    if(!host)return null;
    if(host.video?.tagName==='VIDEO')return host.video;
    const visit=(n,d=0)=>{if(!n||d>15)return null;if(n.tagName==='VIDEO')return n;for(const c of (n.shadowRoot||n).children||[]){const v=visit(c,d+1);if(v)return v;}return null;};
    return visit(host);
  }
  _capabilities(){
    let rtc=false,mse=false,hevcRTC=false,hevcMSE=false;
    try{rtc=typeof RTCPeerConnection==='function';hevcRTC=!!window.RTCRtpReceiver?.getCapabilities?.('video')?.codecs?.some(c=>/video\/(h265|hevc)/i.test(c.mimeType));}catch(_){}
    for(const engine of [window.MediaSource,window.ManagedMediaSource]){try{if(engine?.isTypeSupported('video/mp4; codecs="avc1.640029"'))mse=true;if(engine?.isTypeSupported('video/mp4; codecs="hvc1.1.6.L153.B0"'))hevcMSE=true;}catch(_){}}
    return {rtc,mse,hevcRTC,hevcMSE};
  }
  _begin(resumeMuted,preferredMode,preferredAttempt){
    this._resumeIntent=null;
    if(this._isPlaying){const v=this._findVideo(this._view);if(v?.paused&&v.readyState>=2){Promise.resolve(v.play()).catch(()=>this._toast('无法开始播放，请重试'));return;}this._stop('cancel');return;}
    if(!this._config||!this._hass||!this.isConnected)return;
    if(this._needsReauth()){this._updateStatus();return;}
    const a=this._hass.states?.[this._config.entity]?.attributes||{};
    if(a.ezviz_app_integration_version!==VERSION){this._status='前后端版本不一致，请更新集成并刷新页面';this._updateStatus();return;}
    this._ensureQualityCycle();
    this._routeAtStart=location.pathname;this._soundMuted=typeof resumeMuted==='boolean'?resumeMuted:this._config.muted!==false;
    this._leaseId=crypto.randomUUID?.()||Array.from(crypto.getRandomValues(new Uint8Array(16)),x=>x.toString(16).padStart(2,'0')).join('');
    this._leaseEntity=this._config.entity;this._leaseActive=false;this._keepaliveAt=0;
    if(!preferredMode)this._qualityRevision=this._hass.states?.[this._config.entity]?.attributes?.ezviz_app_quality_revision??null;
    this._isPlaying=true;this._firstFrameMs=null;this._playStarted=performance.now();this._attempts=[];this._recoveries=0;this._audioRecoveryAttempts=0;this._audioRecoveryState='monitoring';this._audioMissingSince=null;this._ready=false;this._fps=null;this._mediaAdvance=null;
    this._plan=[];const c=this._capabilities();
    const preferMseForWanTcp=!preferredMode&&c.mse&&Date.now()<wanTcpCongestedUntil;
    if(preferMseForWanTcp){
      this._plan.push({mode:'mse',hevc:c.hevcMSE,timeout:25000});
      if(c.rtc)this._plan.push({mode:'webrtc',hevc:c.hevcRTC,timeout:22000});
    }else{
      if(c.rtc)this._plan.push({mode:'webrtc',hevc:c.hevcRTC,timeout:22000});
      if(c.mse)this._plan.push({mode:'mse',hevc:c.hevcMSE,timeout:25000});
    }
    // Native HLS compatibility uses H264; existing HA HLS is the final fallback.
    this._plan.push({mode:'hls',hevc:false,timeout:30000},{mode:'ha_hls',hevc:false,timeout:40000});
    if(preferredMode){const i=this._plan.findIndex(x=>x.mode===preferredMode);if(i>=0){const chosen=this._plan.splice(i,1)[0];if(preferredAttempt&&chosen.mode===preferredAttempt.mode)chosen.hevc=preferredAttempt.hevc;this._plan.unshift(chosen);}}
    this._index=0;const gen=++this._generation;void this._runAttempt(gen);
  }
  _current(gen){return this._isPlaying&&this.isConnected&&gen===this._generation;}
  async _runAttempt(gen){
    if(!this._current(gen))return;
    this._closeView();this._ready=false;this._readySince=null;this._rtcAudioStatsKnown=false;this._rtcAudioPackets=null;this._rtcAudioBytes=null;this._rtcStatsAt=0;this._rtcStatsPending=false;this._rtcTcpChokedStrikes=0;this._rtcPrevVideoSample=null;this._activePlayer='none';this._lastAdvance=null;this._lastTime=null;this._audioCheckAt=null;this._audioMissingSince=null;
    const attempt=this._plan[this._index];
    if(!attempt){this._fail('所有播放方式均失败，请重试');return;}
    this._status=`正在连接 ${attempt.mode==='ha_hls'?'HA HLS':attempt.mode.toUpperCase()}…`;this._updateStatus();
    const record={mode:attempt.mode,hevc:attempt.hevc,started_ms:Math.round(performance.now()-this._playStarted),result:'connecting'};this._attempts.push(record);
    try{
      let view;
      if(attempt.mode==='ha_hls'){
        this._releaseLease();
        if(!customElements.get('ha-hls-player')&&typeof window.loadCardHelpers==='function'){
          const helpers=await bounded(window.loadCardHelpers(),5000);if(!this._current(gen))return;
          // Creating the standard card loads HA's built-in camera components.
          const card=await bounded(helpers.createCardElement({type:'picture-entity',entity:this._config.entity,camera_view:'live',show_name:false,show_state:false}),5000);
          if(!this._current(gen))return;
          if(!customElements.get('ha-hls-player')&&!customElements.get('ha-camera-stream'))view=card;
        }
        if(!view){if(customElements.get('ha-hls-player')){view=document.createElement('ha-hls-player');view.entityid=this._config.entity;view.autoPlay=true;view.playsInline=true;view.fitMode='contain';view.controls=false;view.allowExoPlayer=false;view.muted=this._soundMuted;}
          else if(customElements.get('ha-camera-stream')){view=document.createElement('ha-camera-stream');view.stateObj=this._hass.states[this._config.entity];view.controls=false;view.allowExoPlayer=false;view.muted=this._soundMuted;view.fitMode='contain';}
          else throw Error('HA HLS unavailable');}
      }else{
        if(!customElements.get('webrtc-camera'))await bounded(customElements.whenDefined('webrtc-camera'),3000);
        if(!this._current(gen))return;
        const prepared=await bounded(this._hass.callWS({type:'ezviz_app/prepare_playback',entity_id:this._config.entity,mode:attempt.mode,hevc:attempt.hevc,viewer:this._leaseId,...(attempt.audioRefresh?{refresh_audio:true}:{})}),12000);
        if(!this._current(gen))return;
        if(!/^ezviz_app_[a-f0-9]+_[a-f0-9]+(?:_h264)?(?:_rtc)?$/.test(prepared?.stream||''))throw Error('Invalid stream alias');
        this._leaseActive=true;this._keepaliveAt=performance.now()+25000;
        if(Number.isInteger(prepared.quality_revision))this._qualityRevision=prepared.quality_revision;
        view=createTransport();
        view.setConfig({url:prepared.stream,mode:attempt.mode,media:'video,audio',muted:this._soundMuted,background:true,intersection:0,ui:false,digital_ptz:false,live_indicator:false,style:'ha-card { border:0!important; border-radius:0!important; box-shadow:none!important; background:black!important; } .header { display:none!important; } video { width:100%!important;height:100%!important;object-fit:contain!important; }'});
        view.visibilityCheck=false;record.compatible=!!prepared.compatible;if(attempt.audioRefresh)record.audio_refresh=true;
      }
      if(!this._current(gen))return;
      view.style.cssText='display:block;width:100%;height:100%;';view.hass=this._hass;
      this._view=view;this._activePlayer=attempt.mode;this._q('.video').replaceChildren(view);
      const started=performance.now();let lastSample=started;let lastFrames=null;let lastMedia=null;
      this._timer=setInterval(()=>{
        if(!this._current(gen))return;
        this._bindMedia();const v=this._media,now=performance.now();
        if(this._leaseActive&&now>=this._keepaliveAt){
          this._keepaliveAt=now+25000;
          void this._hass.callWS({type:'ezviz_app/keepalive',entity_id:this._leaseEntity,viewer:this._leaseId}).catch(()=>{});
        }
        const hasFrame=!!(v&&v.videoWidth>0&&v.readyState>=2&&!v.paused);
        const time=v?.currentTime;let frames=null;try{frames=v?.getVideoPlaybackQuality?.()?.totalVideoFrames??v?.webkitDecodedFrameCount??null;}catch(_){}
        const advancing=hasFrame&&((Number.isFinite(time)&&this._lastTime!=null&&time>this._lastTime+.02)||(frames!=null&&this._lastFrames!=null&&frames>this._lastFrames));
        if(advancing){this._lastAdvance=now;if(!this._ready){this._ready=true;this._readySince=now;record.result='playing';record.first_frame_ms=Math.round(now-this._playStarted);if(this._firstFrameMs==null)this._firstFrameMs=record.first_frame_ms;this._status='视频播放中';this._audioCheckAt=now+2500;}}
        this._lastTime=Number.isFinite(time)?time:null;this._lastFrames=frames;
        if(v&&now-lastSample>=4000){const seconds=(now-lastSample)/1000;this._fps=frames!=null&&lastFrames!=null?(frames-lastFrames)/seconds:null;this._mediaAdvance=Number.isFinite(time)&&lastMedia!=null?(time-lastMedia)/seconds:null;lastSample=now;lastFrames=frames;lastMedia=Number.isFinite(time)?time:null;}
        // Confirm actual media advancement, not merely a successful WebSocket.
        if(this._ready){
          this._sampleRtcAudioStats(gen,now);
          if(this._audioCheckAt!=null&&now>=this._audioCheckAt){this._audioCheckAt=now+2500;if(this._checkAudioRecovery(gen,attempt,v,now))return;}
          if(!document.hidden&&now-(this._lastAdvance??started)>18000){this._next(gen,'playback_stalled',true);return;}
        }else{
          const pc=this._view?.pc;
          if(attempt.mode==='webrtc'&&pc?.connectionState==='connected')this._sampleRtcAudioStats(gen,now);
          if(attempt.mode==='webrtc'&&pc&&(pc.connectionState==='failed'||pc.iceConnectionState==='failed')&&now-started>1500){this._next(gen,'rtc_ice_failed');return;}
          if(!document.hidden&&now-started>attempt.timeout){this._next(gen,'first_frame_timeout');return;}
        }
        // Only a deterministic codec rejection justifies skipping the native wait.
        const message=String(view.shadowRoot?.querySelector('.status')?.textContent||'');
        if(!this._ready&&/codec.*(?:not match|not support|unsupported)|unsupported.*codec|no matching codec/i.test(message)){
          if(attempt.hevc){this._plan.splice(this._index+1,0,{...attempt,hevc:false});}
          this._next(gen,'codec_incompatible');return;
        }
        this._updateStatus();
      },500);
    }catch(_){if(this._current(gen))this._next(gen,'connection_failed');}
  }
  _sampleRtcAudioStats(gen,now){
    if(this._activePlayer!=='webrtc'||this._rtcStatsPending||now-this._rtcStatsAt<900)return;
    const pc=this._view?.pc;
    if(typeof pc?.getStats!=='function')return;
    this._rtcStatsPending=true;this._rtcStatsAt=now;
    Promise.resolve(pc.getStats()).then(stats=>{
      if(!this._current(gen)||this._view?.pc!==pc||!stats||typeof stats.forEach!=='function')return;
      let sawRtp=false,audioPkts=0,audioBytes=0,sawAudioRtp=false,videoRtp=null,activePair=null;
      const locals=new Map();
      stats.forEach(r=>{
        if(r?.type==='local-candidate')locals.set(r.id,r);
        else if(r?.type==='candidate-pair'&&(r.nominated||r.selected||Number(r.bytesReceived||0)>Number(activePair?.bytesReceived||0)))activePair=r;
        else if(r?.type==='inbound-rtp'){
          sawRtp=true;
          const kind=r.kind||r.mediaType;
          if(kind==='audio'){sawAudioRtp=true;audioPkts+=Number(r.packetsReceived||0);audioBytes+=Number(r.bytesReceived||0);}
          else if(kind==='video')videoRtp=r;
        }
      });
      if(sawRtp){
        const prev=this._rtcAudioPackets;
        this._rtcAudioStatsKnown=true;
        this._rtcAudioPackets=sawAudioRtp?audioPkts:0;
        this._rtcAudioBytes=sawAudioRtp?audioBytes:0;
        if(prev!==this._rtcAudioPackets||this._rtcAudioPackets===0)this._updateSound();
      }
      // Detect severe WAN WebRTC-over-TCP congestion (multi-second RTT + NACK storm / 0-FPS freeze)
      // and seamlessly hand off to native MSE so 2K/3K video plays smoothly without TCP NACK head-of-line blocking.
      if(activePair&&!document.hidden&&!this._offscreen&&!this._isPresented()){
        const lc=locals.get(activePair.localCandidateId);
        const proto=String(lc?.protocol||'').toLowerCase();
        const rtt=Number(activePair.currentRoundTripTime??0);
        const handoffToMse=()=>{
          const curAttempt=this._plan?.[this._index];
          const mseIdx=this._plan?.findIndex((p,idx)=>idx>this._index&&p.mode==='mse'&&(!curAttempt?.hevc||p.hevc))??-1;
          if(mseIdx>this._index){
            wanTcpCongestedUntil=Date.now()+WAN_TCP_MSE_HINT_MS;
            this._rtcTcpChokedStrikes=0;
            this._index=mseIdx-1;
            this._next(gen,'rtc_tcp_congested');
            return true;
          }
          return false;
        };
        if(!this._ready&&proto==='tcp'&&rtt>=1.5){
          handoffToMse();
        }else if(videoRtp){
          const sample={at:performance.now(),decoded:Number(videoRtp.framesDecoded||0),nack:Number(videoRtp.nackCount||0)};
          const prevV=this._rtcPrevVideoSample;
          this._rtcPrevVideoSample=sample;
          if(prevV&&sample.at-prevV.at>=800){
            const dt=(sample.at-prevV.at)/1000;
            const fps=(sample.decoded-prevV.decoded)/dt;
            const nackRate=(sample.nack-prevV.nack)/dt;
            if(proto==='tcp'&&rtt>=2.0&&(fps<4||nackRate>=4))this._rtcTcpChokedStrikes=(this._rtcTcpChokedStrikes||0)+1;
            else this._rtcTcpChokedStrikes=0;
            if(this._rtcTcpChokedStrikes>=2)handoffToMse();
          }
        }
      }
    }).catch(()=>{}).finally(()=>{this._rtcStatsPending=false;});
  }
  _rtcAudioStatus(v=this._media){
    const pc=this._view?.pc;
    if(!pc)return {known:false,tracks:null,direction:null,packets:null,missing:false};
    let tracks=null,direction=null;
    try{const media=v?.srcObject?.getAudioTracks?.();if(Array.isArray(media))tracks=media.filter(t=>t.readyState!=='ended').length;
      const audio=pc.getTransceivers?.()?.filter(t=>t.receiver?.track?.kind==='audio')||[];
      if(audio.length)direction=audio.some(t=>['recvonly','sendrecv'].includes(t.currentDirection))?'receiving':audio.every(t=>t.currentDirection==='inactive'||t.currentDirection==='sendonly'||t.stopped)?'inactive':null;
    }catch(_){}
    const zeroPackets=this._rtcAudioStatsKnown&&this._ready&&this._readySince!=null&&(performance.now()-this._readySince>=2500)&&(this._rtcAudioPackets??0)===0;
    return {known:tracks!==null||direction!==null||this._rtcAudioStatsKnown,tracks,direction,packets:this._rtcAudioPackets,missing:direction==='inactive'||tracks===0||zeroPackets};
  }
  _checkAudioRecovery(gen,attempt,v,now){
    // Observe only active, advancing RTC sessions; user mute is not a missing track.
    if(attempt.mode!=='webrtc'||document.hidden||this._offscreen||this._isPresented()||v?.paused||now-(this._lastAdvance??0)>3000){this._audioMissingSince=null;return false;}
    const a=this._mergedAttrs();
    const views=a.ezviz_app_http_active_details;
    const backendReady=a.ezviz_app_audio_output_enabled===true&&a.ezviz_app_audio_decode_probe==='passed'&&a.ezviz_app_audio_input_ended!==true&&(a.ezviz_app_video_stage==='media_output_ready'||(Array.isArray(views)&&views.some(t=>t.phase==='streaming'&&t.audio===true&&t.first_http_write_ms!=null)));
    const audio=this._rtcAudioStatus(v);
    if(audio.known&&!audio.missing){this._audioMissingSince=null;if(this._audioRecoveryAttempts||this._audioRecoveryState==='video_only'){this._audioRecoveryState='track_present';this._updateSound();}return false;}
    if(!backendReady||!audio.known||!audio.missing){this._audioMissingSince=null;return false;}
    if(this._audioMissingSince==null){this._audioMissingSince=now;return false;}
    if(now-this._audioMissingSince<3000)return false;
    if(this._audioRecoveryAttempts>=1){this._audioRecoveryState='video_only';this._updateSound();return false;}
    this._audioRecoveryAttempts++;this._audioRecoveryState='reconnecting';this._audioMissingSince=null;
    const record=this._attempts.at(-1);if(record)record.result='rtc_audio_recovery';
    // Use a separate pair of go2rtc aliases, preserving other viewers and mute.
    this._plan[this._index]={...attempt,audioRefresh:true};
    const next=++this._generation;void this._runAttempt(next);return true;
  }
  _next(gen,reason,recover=false){
    if(!this._current(gen))return;
    const r=this._attempts.at(-1);if(r)r.result=reason;
    const attempt=this._plan[this._index];
    // If the fresh topology cannot play, retry the original RTC alias first.
    if(attempt?.audioRefresh&&!this._ready){this._plan[this._index]={...attempt,audioRefresh:false};this._audioRecoveryState='rollback';const n=++this._generation;void this._runAttempt(n);return;}
    if(recover){this._recoveries++;if(this._recoveries>3){this._fail('视频恢复次数已达上限，请重试');return;}if(!this._plan[this._index].retried){this._plan[this._index].retried=true;const n=++this._generation;void this._runAttempt(n);return;}}
    this._index++;const n=++this._generation;void this._runAttempt(n);
  }
  _releaseLease(){
    const viewer=this._leaseId,entity=this._leaseEntity;
    this._leaseId=null;this._leaseEntity=null;this._leaseActive=false;
    if(viewer&&entity&&this._hass)void this._hass.callWS({type:'ezviz_app/release_playback',entity_id:entity,viewer}).catch(()=>{});
  }
  _closeView(){
    this._clearPiPRequest();this._clearFullscreenReturn();this._fullIntent=null;
    this._q('.viewport').dataset.pip='inactive';
    clearInterval(this._timer);this._timer=null;
    this._closeQuality();this._ptz.close();this._talk.stop('view_closed');this._zoom.reset();
    const media=this._media;this._unbindMedia();
    try{if(media?.webkitPresentationMode&&media.webkitPresentationMode!=='inline')media.webkitSetPresentationMode('inline');}catch(_){}
    try{if(media&&document.pictureInPictureElement===media)void document.exitPictureInPicture().catch(()=>{});}catch(_){}
    this._pip=false;this._nativeFull=false;this._q('.pip-placeholder').hidden=true;
    const view=this._view;this._view=null;this._lastFrames=null;
    if(view){try{view.ondisconnect?.();}catch(_){}try{view.stopLiveIndicator?.();}catch(_){}view.remove();}
    this._q('.video')?.replaceChildren();
  }
  _fail(message){this._stop('failure');this._status=message;this._updateStatus();}
  get playbackDiagnostics(){return {entity:this._config?.entity,playing:this._isPlaying,mode:this._activePlayer,ready:this._ready,first_frame_ms:this._firstFrameMs,recoveries:this._recoveries,audio_recovery_attempts:this._audioRecoveryAttempts||0,audio_recovery_state:this._audioRecoveryState||'idle',rtc_audio_tracks:this._rtcAudioStatus().tracks,rtc_audio_direction:this._rtcAudioStatus().direction,fps:this._fps??null,media_advance:this._mediaAdvance??null,attempts:this._attempts.map(x=>({...x})),ptz_open:this._ptz.opened,ptz_directions:[...this._ptz.allowed],talk_supported:this._talk.supported,talk_mode:this._talk.mode,talk_active:this._talk.active,digital_zoom:this._zoom.scale,digital_pan:{x:this._zoom.x,y:this._zoom.y},resolution:this._media?`${this._media.videoWidth}x${this._media.videoHeight}`:null,rtc_state:this._view?.pc?.connectionState||null,muted:this._media?.muted??null};}
  _updateStatus(){
    const stage=this._q('.viewport');if(!stage)return;
    const v=this._findVideo(this._view);
    const ready=!!(v&&v.videoWidth>0&&v.readyState>=2);
    const recovering=!!((this._fullIntent?.entered&&this._fullIntent.wasPlaying&&this._fullIntent.video===v&&this._fullIntent.generation===this._generation)||(this._fullReturn&&this._fullReturn.video===v&&this._fullReturn.generation===this._generation&&!this._fullReturn.failed));
    const live=!!(this._isPlaying&&ready&&this._ready&&(v.paused!==true||recovering));
    const resume=this._isPlaying&&ready&&v.paused===true&&!live;
    const authError=!this._isPlaying && this._needsReauth()
      ? (this._hass.user?.is_admin?'萤石授权异常，请在 HA 设置 → 修复中重新认证':'萤石授权异常，请联系管理员重新认证')
      : '';
    const err=!!authError||!!this._bindingError||(!this._isPlaying&&/失败|错误|超时|不一致|不可用|不兼容/.test(this._status||''));
    const state=live?'live':resume?'resume':this._isPlaying?'loading':err?'error':'idle';
    stage.dataset.state=state;stage.classList.toggle('live',live);
    const overlay=this._q('.overlay');overlay.hidden=live;overlay.classList.toggle('hide',live);
    this._q('.identity').hidden=live||!this._config;
    const btn=this._q('.main-button');btn.hidden=live||state==='loading';btn.disabled=!!this._bindingError||!!authError;
    btn.classList.toggle('resume',resume);
    btn.setAttribute('aria-label',resume?'继续播放':this._isPlaying?'取消连接':err?'重新播放':'播放萤石摄像机');
    const message=this._q('.message');const text=this._bindingError||authError||(resume?'点击继续播放':state==='loading'?'正在加载...':state==='error'?String(this._status||'连接失败，请重试'):'');
    if(message.textContent!==text)message.textContent=text;message.hidden=!text;
    this._q('.spinner').hidden=state!=='loading';
    if(!live){this._closeQuality();stage.classList.remove('controls-visible');this._zoom.cancel();}
    this._ptz.update(live);
    this._talk.update(live);
    this._updateSound();
    this._updateQuality();
  }
  _bindMedia(){
    const v=this._findVideo(this._view);if(v===this._media)return;
    const old=this._media;
    this._unbindMedia();
    if(old&&old!==v){
      this._clearPiPRequest();this._clearFullscreenReturn();this._fullIntent=null;
      this._q('.viewport').dataset.pip='inactive';
      try{if(old.webkitPresentationMode==='picture-in-picture'||old.webkitPresentationMode==='fullscreen')old.webkitSetPresentationMode('inline');}catch(_){}
      try{if(document.pictureInPictureElement===old)Promise.resolve(document.exitPictureInPicture()).catch(()=>{});}catch(_){}
      this._pip=false;this._nativeFull=false;this._q('.pip-placeholder').hidden=true;
    }
    if(!v)return;
    this._media=v;v.controls=false;
    // Preserve original per-camera mute preference across recovery mounts.
    this._suppressMuteSync=true;
    v.muted=this._soundMuted;
    if(this._view)this._view.muted=this._soundMuted;
    this._suppressMuteSync=false;
    const on=(name,fn)=>{v.addEventListener(name,fn);this._mediaListeners.push([name,fn]);};
    on('volumechange',()=>{if(v===this._media&&!this._suppressMuteSync){this._soundMuted=Boolean(v.muted);if(!this._soundMuted)this._enforceCrossDeviceAudioMutex();this._updateSound();}});
    on('loadedmetadata',()=>{this._updateSound();this._updateQuality();});
    on('enterpictureinpicture',()=>{this._pip=true;this._syncPresentation();});
    on('leavepictureinpicture',()=>{this._pip=false;this._syncPresentation();});
    on('webkitpresentationmodechanged',()=>this._syncPresentation());
    on('webkitbeginfullscreen',()=>{this._nativeFull=true;this._syncPresentation();});
    on('webkitendfullscreen',()=>{this._nativeFull=false;this._syncPresentation();});
    on('resize',()=>this._zoom.clamp());
    on('playing',()=>this._updateStatus());
    on('pause',()=>{this._recoverFullscreen();this._updateStatus();});
    this._q('#pip').hidden=!(typeof v.webkitSetPresentationMode==='function'||(document.pictureInPictureEnabled&&typeof v.requestPictureInPicture==='function'));
    this._updateSound();
  }
  _unbindMedia(){
    const v=this._media;if(v)for(const [name,fn] of this._mediaListeners)v.removeEventListener(name,fn);
    this._mediaListeners=[];this._media=null;
  }
  _qualityLabel(snapshot){
    const allowed=new Set(['流畅','均衡','标清','高清','超清','极清','3K','4K']);
    if(snapshot?.state!=='available')return '';
    const matches=(snapshot.quality_options||[]).filter(o=>o?.video_level===snapshot.current_video_level);
    const names=new Set(matches.map(o=>o.name));
    return names.size===1?(allowed.has([...names][0])?[...names][0]:`档位 ${snapshot.current_video_level}`):'';
  }
  _effectiveQualityLevel(snapshot,a){
    if(snapshot?.state!=='available')return null;
    const opts=Array.isArray(snapshot.quality_options)?snapshot.quality_options:[];
    let level=snapshot.current_video_level;
    const activeStream=a.ezviz_app_vtm_stream_index;
    if(Number.isInteger(activeStream)&&opts.length){
      const curMatches=opts.filter(q=>q?.video_level===level);
      if(curMatches.length&&curMatches.every(q=>Number.isInteger(q.stream_type)&&q.stream_type!==activeStream)){
        const byStream=opts.filter(q=>q?.stream_type===activeStream).sort((x,y)=>y.video_level-x.video_level);
        if(byStream.length)level=byStream[0].video_level;
        else return null;
      }
    }
    if(this._isPlaying&&this._ready&&opts.length){
      const srcW=Number.isInteger(a.ezviz_app_source_video_width)&&a.ezviz_app_source_video_width>0?a.ezviz_app_source_video_width:null;
      const transcoded=typeof a.ezviz_app_output_mode==='string'&&!a.ezviz_app_output_mode.endsWith('_copy')&&Number.isInteger(a.ezviz_app_output_max_width)&&a.ezviz_app_output_max_width>0;
      const deliveredW=transcoded&&srcW!==null?Math.min(srcW,a.ezviz_app_output_max_width):(transcoded?a.ezviz_app_output_max_width:srcW);
      const curOpt=opts.find(q=>q?.video_level===level);
      if(deliveredW!==null&&curOpt){
        if(deliveredW<=960&&(curOpt.stream_type===1||['高清','超清','极清','3K','4K'].includes(curOpt.name))){
          const low=opts.filter(q=>q?.stream_type===2||['流畅','均衡','标清'].includes(q?.name)).sort((x,y)=>y.video_level-x.video_level);
          if(low.length)level=low[0].video_level;
        }else if(transcoded&&deliveredW<=1280&&['超清','极清','3K','4K'].includes(curOpt.name)){
          const hd=opts.find(q=>q?.name==='高清')||opts.filter(q=>q?.stream_type===2||['流畅','均衡','标清'].includes(q?.name)).sort((x,y)=>y.video_level-x.video_level)[0];
          if(hd)level=hd.video_level;
        }else if(transcoded&&deliveredW<=1920&&['极清','3K','4K'].includes(curOpt.name)){
          const fhd=opts.find(q=>q?.name==='超清')||opts.find(q=>q?.name==='高清');
          if(fhd)level=fhd.video_level;
        }
      }
    }
    return level;
  }
  _updateQuality(){
    const badge=this._q('#quality'),d=this._diag,a=this._mergedAttrs();
    let snapshot={state:a.ezviz_app_camera_quality_state,current_video_level:a.ezviz_app_camera_current_video_level,quality_options:a.ezviz_app_camera_quality_options};
    const valid=!!(d&&!['unknown','unavailable','stream_error','connecting'].includes(d.state));
    if(this._isPlaying&&valid&&snapshot.state!=='available'&&this._qualityCycle?.snapshot?.state==='available'&&this._qualityCycle.snapshot.current_video_level!=null){
      snapshot=this._qualityCycle.snapshot;
    }
    const effectiveLevel=valid?this._effectiveQualityLevel(snapshot,a):null;
    const effectiveSnapshot=effectiveLevel!=null?{...snapshot,current_video_level:effectiveLevel}:null;
    const label=(valid&&effectiveSnapshot&&this._qualityLabel(effectiveSnapshot))||'画质';
    // The bootstrap snapshot belongs to the active source, not a speculative write.
    const text=this._q('#quality-label');
    if(text.textContent!==label){text.textContent=label;badge.setAttribute('aria-label','画质：'+label);}
    this._captureQuality();
    if(badge.disabled!==this._qualityBusy)badge.disabled=this._qualityBusy;
  }
  _qualityDeviceKey(){
    const entity=this._config?.entity,a=this._hass?.states?.[entity]?.attributes||{};
    const serial=a.ezviz_app_device_serial,channel=Number(a.ezviz_app_device_channel);
    // Entity identity distinguishes account/config instances; never key by a label.
    if(!entity||typeof serial!=='string'||!serial||!Number.isInteger(channel)||channel<1||channel>255)return null;
    return JSON.stringify([this._hass?.user?.id||'',entity,serial,channel]);
  }
  _ensureQualityCycle(){
    const entity=this._config?.entity,key=this._qualityDeviceKey();
    if(this._qualityCycle?.entity===entity&&this._qualityCycle.key===key)return this._qualityCycle;
    let device=key?DEVICE_QUALITY_CACHE.get(key):null;
    if(!device){
      device={options:null,version:0,pending:null};
      if(key)DEVICE_QUALITY_CACHE.set(key,device);
    }
    const cycle=this._qualityCycle={entity,key,device,baseline:this._diag?.attributes?.ezviz_app_camera_quality_observed_at_utc??null,
      snapshot:null,observed:null};
    this._hydrateQuality(cycle);
    return cycle;
  }
  _hydrateQuality(cycle){
    if(!cycle?.device.options)return;
    const current=cycle.snapshot?.current_video_level;
    cycle.snapshot={state:'available',quality_options:cycle.device.options,
      current_video_level:cycle.device.options.some(q=>q.video_level===current)?current:null};
  }
  _storeQualityOptions(device,snapshot){
    const options=this._qualityOptions(snapshot).map(q=>({video_level:q.video_level,stream_type:q.stream_type,name:q.name})).sort((a,b)=>b.video_level-a.video_level);
    if(!options.length)return false;
    // Bump the observation version even for identical data, so older
    // in-flight read responses cannot replace a newer source observation.
    device.version++;
    if(JSON.stringify(device.options)!==JSON.stringify(options))device.options=options;
    return true;
  }
  _qualityOptions(snapshot){
    if(snapshot?.state!=='available'||!Array.isArray(snapshot.quality_options))return [];
    const options=snapshot.quality_options;
    return options.filter(o=>o&&Number.isInteger(o.video_level)&&o.video_level>=0&&o.video_level<=9&&[1,2].includes(o.stream_type)&&
      options.filter(x=>x?.video_level===o.video_level).length===1);
  }
  _cacheQuality(cycle,snapshot){
    if(!cycle||this._qualityCycle!==cycle||cycle.key!==this._qualityDeviceKey()||!this._storeQualityOptions(cycle.device,snapshot))return false;
    cycle.snapshot={state:'available',current_video_level:snapshot.current_video_level,quality_options:cycle.device.options};
    this._hydrateQuality(cycle);
    return true;
  }
  _captureQuality(){
    const cycle=this._qualityCycle,d=this._diag,a=this._mergedAttrs();
    if(!cycle||!this._isPlaying||cycle.entity!==this._config?.entity||cycle.key!==this._qualityDeviceKey()||this._qualityBusy||
       !d||['unknown','unavailable','stream_error','connecting'].includes(d.state))return;
    const observed=a.ezviz_app_camera_quality_observed_at_utc;
    // A diagnostic from the previous user playback is not fresh enough.
    // Only accept a new source observation, not repeated HA state delivery.
    if(!observed||observed===cycle.baseline||observed===cycle.observed)return;
    const snapshot={state:a.ezviz_app_camera_quality_state,current_video_level:a.ezviz_app_camera_current_video_level,
      quality_options:a.ezviz_app_camera_quality_options};
    const previous=JSON.stringify(cycle.snapshot);
    if(this._cacheQuality(cycle,snapshot)){
      cycle.observed=observed;
      if(this._qualityOpen&&JSON.stringify(cycle.snapshot)!==previous)this._renderQuality(cycle.snapshot);
    }
  }
  _closeQuality(){
    this._qualityOpen=false;this._qualityRequest++;
    const menu=this._q('#quality-menu'),button=this._q('#quality');
    if(!menu.hidden)menu.hidden=true;
    if(button.getAttribute('aria-expanded')!=='false')button.setAttribute('aria-expanded','false');
  }
  _sizeQualityMenu(){
    if(!this._qualityOpen)return;
    const top=this._q('#quality-anchor').getBoundingClientRect().top-this._q('.viewport').getBoundingClientRect().top;
    this._q('#quality-menu').style.setProperty('--quality-max-height',Math.max(32,Math.floor(top-12))+'px');
  }
  _renderQuality(snapshot){
    const menu=this._q('#quality-menu');menu.replaceChildren();
    const labels=new Set(['流畅','均衡','标清','高清','超清','极清','3K','4K']);
    const unique=this._qualityOptions(snapshot).sort((a,b)=>b.video_level-a.video_level);
    if(!unique.length){const n=document.createElement('div');n.className='quality-note';n.textContent='暂无可用画质';menu.append(n);this._sizeQualityMenu();return;}
    for(const q of unique){
      const b=document.createElement('button');b.type='button';b.className='quality-option';
      b.setAttribute('role','menuitemradio');b.setAttribute('aria-checked',String(q.video_level===snapshot.current_video_level));
      b.textContent=labels.has(q.name)?q.name:`档位 ${q.video_level}`;b.dataset.level=String(q.video_level);b.addEventListener('click',()=>void this._chooseQuality(q.video_level));menu.append(b);
    }
    this._sizeQualityMenu();
  }
  async _toggleQuality(){
    if(this._qualityOpen){this._closeQuality();this._scheduleHide();return;}
    if(this._qualityBusy||!this._q('.viewport').classList.contains('live')||this._pipBlocksControls()||this._ptz.opened)return;
    this._qualityOpen=true;this._q('#quality-menu').hidden=false;this._q('#quality').setAttribute('aria-expanded','true');
    clearTimeout(this._hideTimer);this._sizeQualityMenu();
    const cycle=this._ensureQualityCycle();
    this._captureQuality();
    this._hydrateQuality(cycle);
    if(cycle.snapshot){this._renderQuality(cycle.snapshot);return;}
    const menu=this._q('#quality-menu');menu.replaceChildren();
    const note=document.createElement('div');note.className='quality-note';note.textContent='获取中…';menu.append(note);
    const request=++this._qualityRequest;
    // All cards for the same verified entity share one in-flight read.
    // It may fill capability cache after a stop, but never the next cycle's
    // current selection or a different device.
    const device=cycle.device,observed=cycle.observed,ownsRead=!device.pending;
    if(!device.pending){
      const version=device.version,hass=this._hass;
      device.pending=(async()=>{
        await Promise.resolve();
        try{
          const result=await bounded(hass.callWS({type:'ezviz_app/quality',entity_id:cycle.entity}),12000);
          const accepted=device.version===version&&this._storeQualityOptions(device,result?.snapshot);
          return {result,accepted};
        }finally{device.pending=null;}
      })();
    }
    try{
      const {result,accepted}=await device.pending;
      if(this._qualityCycle!==cycle||cycle.key!==this._qualityDeviceKey())return;
      this._hydrateQuality(cycle);
      if(accepted&&ownsRead&&cycle.observed===observed&&cycle.snapshot){
        cycle.snapshot={...cycle.snapshot,current_video_level:result.snapshot.current_video_level};
        this._hydrateQuality(cycle);
      }
      if(this._qualityOpen&&request===this._qualityRequest)this._renderQuality(cycle.snapshot||result?.snapshot);
    }catch(_){if(this._qualityCycle===cycle&&this._qualityOpen&&request===this._qualityRequest){
      this._hydrateQuality(cycle);
      if(cycle.snapshot)this._renderQuality(cycle.snapshot);else note.textContent='获取失败';
    }}
  }
  _restartQuality(){
    if(!this._isPlaying||!this.isConnected)return;
    const muted=this._soundMuted, mode=this._activePlayer, attempt=this._plan?.[this._index];
    this._stop('quality_restart');this._begin(muted,mode,attempt);
  }
  async _chooseQuality(level){
    if(this._qualityBusy||!this._qualityOpen||!this._isPlaying)return;
    const entity=this._config.entity,gen=this._generation,oldRevision=this._qualityRevision,cycle=this._qualityCycle;
    this._closeQuality();this._qualityBusy=true;this._updateQuality();this._hideControlsNow();
    try{
      const result=await bounded(this._hass.callWS({type:'ezviz_app/quality',entity_id:entity,video_level:level}),45000);
      if(!this._current(gen)||this._config?.entity!==entity||this._qualityCycle!==cycle)return;
      if(['changed','unchanged'].includes(result?.status)&&result?.snapshot&&this._cacheQuality(cycle,result.snapshot)){
        cycle.observed=this._mergedAttrs().ezviz_app_camera_quality_observed_at_utc??cycle.observed;
      }
      if(Number.isInteger(result?.revision)&&(oldRevision===null||result.revision>oldRevision)){
        this._qualityRevision=result.revision;this._restartQuality();
      }
      if(!['changed','unchanged'].includes(result?.status))this._toast('画质切换未确认');
    }catch(_){if(this._current(gen))this._toast('画质切换失败，请重试');}
    finally{
      this._qualityBusy=false;this._updateQuality();
      // A revision may arrive while the request is busy or timed out.
      const revision=this._hass?.states?.[this._config?.entity]?.attributes?.ezviz_app_quality_revision;
      if(this._isPlaying&&this._config?.entity===entity&&Number.isInteger(revision)&&(this._qualityRevision===null||revision>this._qualityRevision)){this._qualityRevision=revision;this._restartQuality();}
    }
  }
  _hasPlayableAudio(v=this._media){
    if(!this._isPlaying||!this._ready||!v)return false;
    const a=this._mergedAttrs();
    if(a.ezviz_app_audio_output_enabled===false||a.ezviz_app_audio_input_ended===true)return false;
    if(['mpegts_output_ready','audio_fallback_to_video'].includes(a.ezviz_app_video_stage))return false;
    if(this._activePlayer==='webrtc'){
      if(this._audioRecoveryState==='video_only')return false;
      const rtc=this._rtcAudioStatus(v);
      if(rtc.known&&rtc.missing)return false;
      if(this._rtcAudioStatsKnown&&(this._rtcAudioPackets??0)===0)return false;
      return true;
    }
    if(this._activePlayer==='mse'){
      const mc=this._view?.mseCodecs;
      if(typeof mc==='string'&&mc&&!/(?:mp4a|flac|opus)/i.test(mc))return false;
    }else if(this._activePlayer==='hls'){
      const src=String(v.currentSrc||v.src||'');
      if(src.startsWith('data:application/vnd.apple.mpegurl;base64,')){
        if(v.__ezvizHlsSrc!==src){
          v.__ezvizHlsSrc=src;v.__ezvizHlsHasAudio=null;
          try{
            const m3u8=atob(src.slice(src.indexOf(',')+1));
            const m=m3u8.match(/CODECS="([^"]*)"/i);
            if(m)v.__ezvizHlsHasAudio=/(?:mp4a|flac|opus)/i.test(m[1]);
          }catch(_){}
        }
        if(v.__ezvizHlsHasAudio===false)return false;
      }
    }
    if(v.readyState>=2){
      if(v.mozHasAudio===false)return false;
      if(v.audioTracks&&typeof v.audioTracks.length==='number'&&this._readySince!=null&&(performance.now()-this._readySince>=1200)&&v.audioTracks.length===0)return false;
    }
    return true;
  }
  _updateSound(){
    const b=this._q('#sound');if(!b)return;
    const v=this._media,playable=this._hasPlayableAudio(v);
    if(b.hidden!==!playable)b.hidden=!playable;
    if(v){
      if(!playable&&!v.muted){
        this._suppressMuteSync=true;v.muted=true;if(this._view)this._view.muted=true;this._suppressMuteSync=false;
      }else if(playable&&!this._soundMuted&&v.muted&&!(this._talk?.active&&this._talk?.mode==='half_duplex')){
        this._suppressMuteSync=true;v.muted=false;if(this._view)this._view.muted=false;this._suppressMuteSync=false;
        this._enforceCrossDeviceAudioMutex();
      }
    }
    const on=playable&&!this._soundMuted;
    b.title=on?'关闭声音':'开启声音';b.setAttribute('aria-label',b.title);b.setAttribute('aria-pressed',String(on));
    b.querySelector('svg').innerHTML=on?'<path d="M11 5 6 9H3v6h3l5 4z"/><path d="M15.5 8a5 5 0 0 1 0 8"/><path d="M18 5a9 9 0 0 1 0 14"/>':'<path d="M11 5 6 9H3v6h3l5 4z"/><path d="m16 9 5 6m0-6-5 6"/>';
  }
  _toggleSound(){
    const v=this._media;if(!v||!this._hasPlayableAudio(v))return;
    this._soundMuted=!this._soundMuted;
    this._suppressMuteSync=true;
    v.muted=this._soundMuted;if(this._view)this._view.muted=this._soundMuted;
    this._suppressMuteSync=false;
    if(!this._soundMuted)this._enforceCrossDeviceAudioMutex();
    this._updateSound();this._scheduleHide(3000);
  }
  _hideControlsNow(){
    clearTimeout(this._hideTimer);this._hideTimer=null;
    this._q('.viewport').classList.remove('controls-visible');
    const focused=this.shadowRoot.activeElement;
    if(focused&&this._q('#controls').contains(focused))focused.blur();
  }
  _pipBlocksControls(){return !!(this._pipRequest||this._pip||this._media?.webkitPresentationMode==='picture-in-picture');}
  _scheduleHide(ms=3000){clearTimeout(this._hideTimer);this._hideTimer=null;if(this._pipBlocksControls()||this._qualityOpen)return;this._hideTimer=setTimeout(()=>{
    if(!this._q('#controls:focus-within'))this._q('.viewport').classList.remove('controls-visible');},ms);}
  _showControls(touch){const s=this._q('.viewport');if(!s.classList.contains('live')||this._ptz.opened||this._pipBlocksControls())return;s.classList.add('controls-visible');clearTimeout(this._hideTimer);if(touch)this._scheduleHide(3000);}
  _toast(text){const t=this._q('#toast');t.textContent=text;t.classList.add('on');clearTimeout(this._toastTimer);this._toastTimer=setTimeout(()=>t.classList.remove('on'),2300);}
  _screenshot(){
    const v=this._media;if(!v||v.readyState<2||!v.videoWidth)return;
    try{const canvas=document.createElement('canvas');canvas.width=v.videoWidth;canvas.height=v.videoHeight;
      canvas.getContext('2d').drawImage(v,0,0);canvas.toBlob(blob=>{
        if(!blob){this._toast('截图失败');return;}
        const url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download='ezviz-'+new Date().toISOString().replace(/[:.]/g,'-')+'.png';
        this.shadowRoot.appendChild(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),30000);this._toast('截图已请求保存，请检查下载或照片');
      },'image/png');
    }catch(_){this._toast('截图失败，请重试');}this._scheduleHide(3000);
  }
  _isFullscreen(){const v=this._media,s=this._q('.viewport');return !!(this._nativeFull||v?.webkitDisplayingFullscreen||v?.webkitPresentationMode==='fullscreen'||this.shadowRoot.fullscreenElement===s||document.fullscreenElement===s||document.webkitFullscreenElement===s||document.fullscreenElement===this);}
  _isPresented(){return this._presentationPending||!!this._pipRequest||this._pip||this._media?.webkitPresentationMode==='picture-in-picture'||this._isFullscreen();}
  _pendingPresentation(){this._presentationPending=true;clearTimeout(this._presentationTimer);this._presentationTimer=setTimeout(()=>{this._presentationPending=false;this._syncPresentation();},1200);}
  _clearPiPRequest(){
    const request=this._pipRequest;this._pipRequest=null;
    if(request)clearTimeout(request.timer);
  }
  _finishPiPRequest(request,message){
    if(this._pipRequest!==request)return;
    this._clearPiPRequest();this._syncPresentation();
    if(message){this._showControls(true);this._toast(message);}
  }
  _clearFullscreenReturn(){
    const recovery=this._fullReturn;this._fullReturn=null;
    if(recovery)clearTimeout(recovery.timer);
  }
  _rememberFullscreen(v){
    if(!v||!this._isPlaying||!this._ready)return;
    if(this._fullIntent?.video===v&&this._fullIntent.generation===this._generation&&this._fullIntent.entered)return;
    this._clearFullscreenReturn();
    this._fullIntent={video:v,generation:this._generation,wasPlaying:!v.paused,entered:false};
  }
  _recoverFullscreen(){
    const r=this._fullReturn;
    if(!r||r.failed||r.inFlight||!this._current(r.generation)||this._media!==r.video||
       document.hidden||this._offscreen||this._isFullscreen()||this._pipBlocksControls())return;
    const v=r.video;
    if(!v.paused||r.attempts>=2)return;
    r.inFlight=true;r.attempts++;
    const failed=err=>{
      if(this._fullReturn!==r)return;
      r.inFlight=false;
      if(err?.name==='AbortError'&&r.attempts<2)return;
      r.failed=true;this._updateStatus();
    };
    try{Promise.resolve(v.play()).then(()=>{
      if(this._fullReturn!==r)return;
      r.inFlight=false;this._updateStatus();
    },failed);}catch(err){failed(err);}
  }
  _syncFullscreenReturn(v,full){
    if(full){
      if(!this._fullIntent||this._fullIntent.video!==v||this._fullIntent.generation!==this._generation)this._rememberFullscreen(v);
      if(this._fullIntent)this._fullIntent.entered=true;
      return;
    }
    const intent=this._fullIntent;
    if(!intent?.entered)return;
    this._fullIntent=null;
    if(!intent.wasPlaying||intent.video!==v||!this._current(intent.generation))return;
    this._clearFullscreenReturn();
    const r=this._fullReturn={video:v,generation:intent.generation,attempts:0,inFlight:false,failed:false,timer:null};
    this._lastAdvance=performance.now();
    // A pause may arrive after the browser has exited native fullscreen.
    r.timer=setTimeout(()=>{
      if(this._fullReturn!==r)return;
      this._recoverFullscreen();
      this._clearFullscreenReturn();this._updateStatus();
    },1500);
    this._recoverFullscreen();
  }
  _syncPresentation(){
    const v=this._media,s=this._q('.viewport');
    if(v&&typeof v.webkitPresentationMode==='string')this._pip=v.webkitPresentationMode==='picture-in-picture'||document.pictureInPictureElement===v;
    const full=this._isFullscreen();
    if(this._pip)this._clearPiPRequest();
    s.dataset.pip=this._pip?'active':this._pipRequest?'pending':'inactive';
    if(this._pipBlocksControls()||full)this._closeQuality();
    if(this._pipBlocksControls())this._hideControlsNow();
    this._syncFullscreenReturn(v,full);
    s.classList.toggle('fullscreen-active',full);this._q('.pip-placeholder').hidden=!this._pip;
    s.classList.toggle('native-fullscreen',!!(this._nativeFull||v?.webkitDisplayingFullscreen||v?.webkitPresentationMode==='fullscreen'));
    this._ptz.close();this._zoom.cancel();this._zoom.clamp();
    if(this._pip||this.shadowRoot.querySelector('.viewport')?.classList.contains('native-fullscreen'))this._talk.stop('presentation');
    const p=this._q('#pip'),f=this._q('#fullscreen');p.title=this._pip?'退出画中画':'画中画';p.setAttribute('aria-label',p.title);p.setAttribute('aria-pressed',String(this._pip));
    f.title=full?'退出全屏':'全屏';f.setAttribute('aria-label',f.title);f.setAttribute('aria-pressed',String(full));
    f.querySelector('svg').innerHTML=full?'<path d="M8 3v5H3"/><path d="M16 3v5h5"/><path d="M21 16h-5v5"/><path d="M3 16h5v5"/>':'<path d="M3 8V5a2 2 0 0 1 2-2h3"/><path d="M16 3h3a2 2 0 0 1 2 2v3"/><path d="M21 16v3a2 2 0 0 1-2 2h-3"/><path d="M8 21H5a2 2 0 0 1-2-2v-3"/>';
    this._updateStatus();
    if(this._isPlaying&&!this._isPresented()){if(document.hidden&&this._mobile)this._suspend();else if(!document.hidden&&this._offscreen)this._stop('presentation_exit_offscreen');}
  }
  _togglePiP(){
    const v=this._media;if(!v||v.readyState<2||this._pipRequest)return;
    if(this._pip||v.webkitPresentationMode==='picture-in-picture'||document.pictureInPictureElement===v){
      this._pendingPresentation();
      try{
        if(v.webkitPresentationMode==='picture-in-picture')v.webkitSetPresentationMode('inline');
        else if(typeof document.exitPictureInPicture==='function')Promise.resolve(document.exitPictureInPicture()).catch(()=>this._toast('无法退出画中画'));
      }catch(_){this._toast('无法退出画中画');}
      return;
    }
    this._closeQuality();this._pendingPresentation();
    const request=this._pipRequest={video:v,generation:this._generation,timer:null};
    this._q('.viewport').dataset.pip='pending';this._hideControlsNow();
    const fail=()=>this._finishPiPRequest(request,'当前环境无法进入画中画');
    request.timer=setTimeout(()=>{
      if(this._pipRequest!==request)return;
      this._syncPresentation();
      if(this._pipRequest===request)fail();
    },5000);
    try{
      if(typeof v.webkitSetPresentationMode==='function'&&(!v.webkitSupportsPresentationMode||v.webkitSupportsPresentationMode('picture-in-picture'))){
        v.webkitSetPresentationMode('picture-in-picture');this._syncPresentation();
      }else if(typeof v.requestPictureInPicture==='function'){
        Promise.resolve(v.requestPictureInPicture()).then(()=>{
          if(this._pipRequest===request){
            if(document.pictureInPictureElement===v)this._pip=true;
            this._syncPresentation();
          }
        },fail);
      }else fail();
    }catch(_){fail();}
  }
  _toggleFullscreen(){
    const v=this._media,s=this._q('.viewport');if(!v)return;
    this._closeQuality();
    if(!this._isFullscreen())this._rememberFullscreen(v);
    this._pendingPresentation();
    try{
      if(this._isFullscreen()){
        if((this._nativeFull||v.webkitDisplayingFullscreen)&&typeof v.webkitExitFullscreen==='function')v.webkitExitFullscreen();
        else if(v.webkitPresentationMode==='fullscreen')v.webkitSetPresentationMode('inline');
        else {const exit=document.exitFullscreen||document.webkitExitFullscreen;if(exit)Promise.resolve(exit.call(document)).catch(()=>this._toast('无法退出全屏'));}
      }else if(/iPhone|iPod/i.test(navigator.userAgent)&&typeof v.webkitEnterFullscreen==='function'){v.webkitEnterFullscreen();}
      else {const req=s.requestFullscreen||s.webkitRequestFullscreen;if(req)Promise.resolve(req.call(s)).catch(()=>this._toast('当前环境无法进入全屏'));
        else if(typeof v.webkitEnterFullscreen==='function')v.webkitEnterFullscreen();else this._toast('当前环境不支持全屏');}
    }catch(_){this._toast('当前环境无法进入全屏');}this._scheduleHide(3000);
  }
  _stop(reason='user'){
    if(reason!=='quality_restart'&&reason!=='hidden')this._qualityCycle=null;
    this._resumeIntent=null;
    // Close only this card's media and presentation; HA owns shared stream lifetime.
    const v=this._media;const full=this._isFullscreen();this._clearPiPRequest();this._clearFullscreenReturn();this._fullIntent=null;this._unbindMedia();
    clearTimeout(this._hideTimer);clearTimeout(this._toastTimer);clearTimeout(this._offTimer);clearTimeout(this._presentationTimer);
    this._presentationPending=false;this._pip=false;this._nativeFull=false;
    try{if(v?.webkitPresentationMode&&v.webkitPresentationMode!=='inline')v.webkitSetPresentationMode('inline');else if(v?.webkitDisplayingFullscreen)v.webkitExitFullscreen?.();}catch(_){}
    try{if(v&&document.pictureInPictureElement===v)Promise.resolve(document.exitPictureInPicture()).catch(()=>{});}catch(_){}
    try{if(full&&(this.shadowRoot.fullscreenElement===this._q('.viewport')||document.fullscreenElement===this||document.fullscreenElement===this._q('.viewport')))Promise.resolve(document.exitFullscreen?.()).catch(()=>{});}catch(_){}
    this._q('.pip-placeholder').hidden=true;this._q('.viewport').classList.remove('fullscreen-active','controls-visible','native-fullscreen');this._q('.viewport').dataset.pip='inactive';
    ++this._generation;this._isPlaying=false;this._ready=false;this._closeView();this._releaseLease();this._activePlayer="none";this._status="播放已停止";this._updateStatus();
  }
}
if(!customElements.get('ezviz-camera-card'))customElements.define('ezviz-camera-card',EzvizCameraCard);
window.customCards=window.customCards||[];
if(!window.customCards.some(c=>c.type==='ezviz-camera-card'))window.customCards.push({type:'ezviz-camera-card',name:'EZVIZ Camera',description:'萤石 App 账号实时监控'});
