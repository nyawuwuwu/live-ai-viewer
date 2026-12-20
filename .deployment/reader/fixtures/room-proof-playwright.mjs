import { EventEmitter } from 'node:events';
import vm from 'node:vm';

const scenario = JSON.parse(process.env.SYNTHETIC_ROOM);
const note = message => process.stderr.write(JSON.stringify(message) + '\n');
let observedPrimary = false;
let syntheticProfile = 'original', scanFinished = false;
let accountMutation = null;
function switchSyntheticProfile(next) {
  syntheticProfile = next;
  note({type:'synthetic-profile-change', state:next});
}
const writePrimary = process.stdout.write;
process.stdout.write = function (chunk, ...rest) {
  try {
    const row = JSON.parse(String(chunk));
    if (row.exactRoom && (row.status === 'playing' || row.status === 'chat_only')) observedPrimary = true;
    if (row.menu && scenario.accountProbe === 'between-ticks') switchSyntheticProfile('other');
    if (row.menu && scenario.accountProbe === 'without-profile') switchSyntheticProfile('absent');
    if (row.menu && scenario.accountProbe === 'new-document') accountMutation?.();
    if (row.status === 'playing' && scanFinished && scenario.accountProbe === 'before-menu' &&
        syntheticProfile === 'original') {
      scanFinished = false;
      switchSyntheticProfile('other');
    }
    if (row.roomRejection === 'account_changed') switchSyntheticProfile('original');
  } catch { /* Only instrumentation for the synthetic child IPC. */ }
  return writePrimary.call(this, chunk, ...rest);
};
const origin = 'https://live.bilibili.com/';
const claims = (id, other, shortId = '') => ({
  roomInitRes: { data: { room_id: id, ...(shortId ? { short_id: shortId } : {}) } },
  ...(other ? { roomInfoRes: { data: { room_info: { room_id: other } } } } : {}),
});
export const chromium = {
  async launchPersistentContext() {
    // Let the real polling callback run repeatedly without a three-second wall clock.
    const schedule = globalThis.setInterval;
    globalThis.setInterval = (fn, _ms, ...args) => schedule(fn, 150, ...args);
    if (scenario.closeDuringLaunch) {
      note({type:'launch-pending'});
      await (scenario.closeDuringLaunch === 'unresolved'
        ? new Promise(() => {})
        : new Promise(resolve => setTimeout(resolve, 200)));
    }
    const page = new EventEmitter(), context = new EventEmitter(), browser = new EventEmitter();
    const initialRoom = scenario.canonicalId || '42';
    const shortId = scenario.shortId || '';
    let path = scenario.startPath || (shortId || '42'), moved = false, mode = '', name = 'verified before navigation';
    const playerId = scenario.childForeign ? '43' : initialRoom;
    const w = { location: new URL(origin + path),
      ...(scenario.activity ? { __BILIACT_ENV__: 'PC' } : {}),
      __NEPTUNE_IS_MY_WAIFU__: (scenario.missing || scenario.activity) ? undefined : claims(initialRoom, scenario.conflict ? '43' : '', shortId) };
    w.top = w;
    const chat = { className: 'danmaku-item', querySelector: () => null,
      get dataset() {return {danmaku: name};},
      checkVisibility: () => true,
      get ownerDocument() { return dom.document; },
      getClientRects: () => [{width:10,height:10}],
      getBoundingClientRect: () => ({ width: 10, height: 10, right: 10, bottom: 10, left: 0, top: 0 }) };
    // Synthetic document geometry used only for DOM balance fixtures. Browser,
    // layout and positions default to visibly owned; each test can vary them.
    const box = (x, y, width, height) => ({left:x, top:y, width,height,right:x+width,bottom:y+height});
    const inside = (r,x,y) => x >= r.left && y >= r.top && x < r.right && y < r.bottom;
    const matches = (sel, ...tags) => sel.split(',').some(s => tags.includes(s.trim()));
    const layout = new Map();
    function buildWallet(doc, view, entries) {
      const hits = [];
      layout.set(doc, hits);
      doc.defaultView = view;
      paintObserver(view);
      view.getComputedStyle = el => ({
        visibility: 'visible',
        color: el.fakeColor || 'rgb(17, 17, 17)',
        getPropertyValue: () => el.fakeFill || el.fakeColor || 'rgb(17, 17, 17)',
      });
      view.innerWidth = 1280;
      view.innerHeight = 720;
      doc.elementFromPoint = (x,y) => {
        const h = [...(layout.get(doc) || [])].reverse().find(i => inside(i.hit,x,y));
        return h ? (h.overlay ? foreign : h.el) : foreign;
      };
      doc.createRange = () => ({
        selectNodeContents(node) {this.node = node;},
        getClientRects() {return [this.node.rect];},
      });
      function value(rect, tags, row, data={}) {
        const el = {
          ownerDocument: doc, nodeType: 1, innerText:data.text ?? '', childNodes:[],
          paintVisible: !data.hidden && !data.pointerCover && !(view !== w && scenario.framePointerCover),
          fakeColor: data.transparent ? 'rgba(17, 17, 17, 0)' : undefined,
          fakeFill: data.transparentFill ? 'rgba(17, 17, 17, 0)' : undefined,
          getBoundingClientRect: () => rect,
          checkVisibility: () => !data.hidden,
          matches: s => matches(s, ...tags),
          closest: s => data.ancestor && matches(s, data.ancestor) ? foreign
            : row && matches(s, row.walletTag) ? row : null,
          querySelector: s => data.inside && matches(s, data.inside) ? foreign : null,
          contains: n => n === el || (n && n.closest?.(row?.walletTag || '.') === el),
          previousElementSibling:null,
        };
        const textRect = data.zeroGlyph ? box(rect.left,rect.top,0,0)
          : data.textClip ? box(rect.left+10,rect.top,rect.width,rect.height) : rect;
        if (data.text) el.childNodes.push({nodeType:3, nodeValue:data.text, rect:textRect});
        if (data.collapsedWhitespace)
          el.childNodes.push({nodeType:3, nodeValue:' \r\n ', rect:box(rect.left,rect.top,0,0)});
        const hit = data.clipped ? box(rect.left,rect.top,rect.width/2,rect.height) : rect;
        if (!data.hidden) hits.push({el,hit,overlay:data.overlay});
        return el;
      }
      const rows = entries.filter(entry => !entry.unscoped).map((entry,i) => {
        const col = i % 4, line = Math.floor(i / 4), left = 120 + col*135, top = 430 + line*38;
        const row = value(box(left,top,125,34), [], null, entry.atRoot ? entry : {});
        row.walletTag = entry.row || '.wallet-bar';
        row.matches = s => matches(s,row.walletTag);
        row.closest = s => matches(s,row.walletTag) ? row
          : entry.rowBlocked && matches(s,entry.rowBlocked) ? foreign : null;
        const tag = entry.tag || '.wallet-battery';
        const display = value(box(left+63,top+5,54,22),[tag,'span'],row,entry);
        if (entry.label) {
          display.previousElementSibling = value(box(left+3,top+5,60,22),['span'],row,{
            text:entry.label,hidden:entry.hiddenLabel,overlay:entry.overlayLabel,clipped:entry.clippedLabel,
            pointerCover:entry.pointerCoverLabel,transparent:entry.transparentLabel,zeroGlyph:entry.zeroLabel,
          });
        }
        row.querySelectorAll = s => !entry.atRoot && display.matches(s) ? [display] : [];
        row.contains = el => el === row || (!entry.atRoot && el === display);
        return row;
      });
      const unscoped = entries.filter(e=>e.unscoped).map(e=>{
        const el = value(box(10,380,100,35),[e.tag || '.battery','span'],null);
        Object.defineProperty(el,'innerText',{get:()=>{throw Error('outside wallet');}});
        return el;
      });
      return [{...chat, closest:() => null, matches:s=>matches(s,'#gift-control-vm'),
        contains:el=>rows.includes(el),
        querySelectorAll: s => [...rows.filter(row=>row.matches(s)),...unscoped.filter(el=>el.matches(s))]}];
    }
    const foreign = {closest: () => null};
    function paintObserver(view) {
      if (scenario.walletNoObserver) return;
      view.IntersectionObserver = class {
        constructor(callback, options) {
          if (options.trackVisibility !== true || options.delay < 100) throw Error('unsafe observer');
          this.callback = callback;
          this.targets = new Set();
          this.timer = null;
        }
        observe(el) {
          this.targets.add(el);
          if (scenario.walletObserverStalls || this.timer !== null) return;
          this.timer = setTimeout(() => this.callback([...this.targets].map(target => ({
            target, isIntersecting:true, intersectionRatio:1, boundingClientRect:target.getBoundingClientRect(),
            ...(scenario.walletObserverV1 ? {} : {isVisible:target.paintVisible}),
          }))), 5);
        }
        disconnect() {
          clearTimeout(this.timer);
          this.targets.clear();
          note({type:'wallet-observer-disconnected'});
        }
      };
    }
    const video = { paused: false, ended: false, readyState: 4, videoWidth: 1280, videoHeight: 720,
      clientWidth: 1280, clientHeight: 720, currentTime: 10, checkVisibility: () => true,
      getBoundingClientRect: () => ({ width: 1280, height: 720, right: 1280, bottom: 720, left: 0, top: 0 }) };
    const pausedVideo = { ...video, paused:true, play: async () => {} };
    const authNodes = (selector, actor) => {
      const editor = actor === 'child' ? scenario.childLoggedIn :
        scenario.writeProbe || scenario.scanProbe || scenario.wallet || (scenario.accountProbe && scenario.accountProbe !== 'guest');
      if (selector.includes('#chat-control-panel-vm textarea') && editor) {
        const field = {...chat, ownerDocument:actor === 'child' ? extra.document : dom.document,
          maxLength:40, disabled:!!scenario.disabled, readOnly:!!scenario.readOnly,
          matches: () => false, closest: () => scenario.inert ? chat : null};
        return scenario.twoEditors ? [field, {...field}] : [field];
      }
      if (selector.includes('header-entry-avatar') && editor && !scenario.noProfile) {
        if (syntheticProfile === 'absent') return [];
        const href = syntheticProfile === 'other' ? 'https://space.bilibili.com/7410053' : 'https://space.bilibili.com/7410052';
        const a = {...chat, href, checkVisibility:() => !scenario.hiddenProfile};
        return scenario.conflictingProfiles ? [a, {...a, href:'https://space.bilibili.com/124'}] : [a];
      }
      if (selector.includes('.visitor-hint') && (scenario.visitor || (actor === 'top' && scenario.topVisitor))) return [chat];
      if (selector.includes('.pay-panel') && actor === 'top' && scenario.topPayment) return [chat];
      return null;
    };
    let processor, pumped = false, inScan = false, scanCount = 0;
    class SyntheticAudio {
      sampleRate = 16000;
      state = 'running';
      destination = {};
      createMediaElementSource() { return { connect() {} }; }
      createScriptProcessor() { return (processor = { connect() {} }); }
      createGain() { return { gain: {}, connect() {} }; }
    }
    const dom = vm.createContext({
      window: w, location: w.location, innerWidth: 1280, innerHeight: 720, URL, btoa, AudioContext: SyntheticAudio,
      setTimeout, clearTimeout, performance,
      document: { body: { innerText: scenario.bodyOfflineNoise ? '推荐主播 未开播 休息中' : '' }, querySelectorAll: selector => {
        note({ type: 'capture', mode, afterNavigation: moved, selector });
        if (selector === 'video' && scenario.preview) return [video];
        if (selector === 'video' && scenario.topPaused) return [pausedVideo];
        if (selector === '#gift-control-vm, .gift-control-panel' && scenario.wallet)
          return buildWallet(dom.document, w, scenario.walletEntries);
        const auth = authNodes(selector, 'top');
        if (auth) return auth;
        if (selector.startsWith('.geetest_panel') && scenario.challenge) return [chat];
        if (selector.startsWith('.login-panel-popover') && scenario.loginModal) return [chat];
        return selector === '#chat-items > *' ? [chat] : [];
      }, createElement(tag) {
        if (tag !== 'canvas') throw new Error('not a canvas');
        return { getContext() {return { drawImage(media) {
          if (media !== video) throw new Error('not video pixels');
          if (scenario.tainted) throw new Error('canvas tainted');
          note({type:'pixels',mode});
        } }; }, toDataURL: () => 'data:image/jpeg;base64,/9hzeW50aGV0aWMtb25seS1waXhlbHP/2Q==' };
      } },
    });
    w.document = dom.document;
    dom.document.defaultView = w;
    w.getComputedStyle = () => ({visibility:'visible'});
    w.innerWidth = 1280;
    w.innerHeight = 720;
    // Emulate only opaque renderer handle transport for the real account guards.
    const handles = new WeakMap();
    const unwrap = arg => {
      if (!arg) return arg;
      const out = {...arg};
      for (const [k,v] of Object.entries(out)) if (v && typeof v === 'object' && handles.has(v)) out[k] = handles.get(v);
      return out;
    };
    async function getHandle(frame, fn, arg) {
      const value = await frame.evaluate(fn, arg);
      const handle = {async dispose() { handles.delete(handle); }};
      handles.set(handle, value);
      if (arg.op === 'bind') note({type:'synthetic-account-binding'});
      return handle;
    }
    const frame = {
      url: () => origin + path,
      isDetached: () => false,
      evaluateHandle(fn, arg) { return getHandle(this, fn, arg); },
      async syntheticDelivery() {
        note({type:'synthetic-delivery'});
        if (scenario.afterDelivery === 'changed') w.__NEPTUNE_IS_MY_WAIFU__ = claims('43');
        if (scenario.afterDelivery === 'navigated') page.emit('framenavigated', frame);
        if (scenario.accountProbe === 'after-click') switchSyntheticProfile('other');
        return 'submitted';
      },
      async syntheticScan(active) {
        inScan = true;
        const number = ++scanCount;
        note({type:'scan-start', number});
        await new Promise(r => setTimeout(r, 420));
        scanFinished = true;
        if (scenario.accountProbe === 'before-scan-completion') switchSyntheticProfile('other');
        note({type:'scan-end', number, current:!!active()});
        inScan = false;
        return [{name:'synthetic menu item' + (scenario.mediaEpochDuringScan ? ' ' + number : ''), unit:2, index:0}];
      },
      async evaluate(fn, arg) {
        if (arg.mode === 'wallet') note({type:'wallet-probe-entered', observedPrimary});
        if (arg.mode === 'wallet' && scenario.walletEvaluateStalls) return new Promise(() => {});
        if (arg.mode === 'wallet' && scenario.walletEvaluationArrivesLate)
          await new Promise(r => setTimeout(r, 360));
        if (arg.mode === 'sample' && (scenario.scanProbe || scenario.accountProbe)) {
          video.currentTime += 1;
          if (processor?.onaudioprocess && arg.captureAudio) {
            const blocks = pumped ? 1 : 20;
            pumped = true;
            for (let i = 0; i < blocks; i++)
              processor.onaudioprocess({inputBuffer:{getChannelData:() => new Float32Array(4096)}});
          }
        }
        dom.arg = unwrap(arg);
        mode = arg.mode || arg.op;
        const result = await vm.runInContext('(' + fn.toString() + ')(arg)', dom);
        if (mode === 'sample' && inScan && result.wav) note({type:'audio-drained-during-scan'});
        if (mode === 'local-preview' && scenario.duringPreview && !moved) {
          moved = true;
          path = '43';
          w.location.href = origin + path;
          page.emit('framenavigated', frame);
        }
        if (arg?.mode === 'check' && result && scenario.next && !moved) {
          setTimeout(() => {
            moved = true;
            path = scenario.next;
            w.location.href = origin + path;
            name = 'verified after navigation';
            if (scenario.foreign) w.__NEPTUNE_IS_MY_WAIFU__ = claims('43');
            note({ type: 'nav' });
            page.emit('framenavigated', frame);
          }, 50);
        }
        return result;
      },
    };
    accountMutation = () => {
      dom.document = {...dom.document};
      w.document = dom.document;
      page.emit('framenavigated', frame);
      note({type:'synthetic-document-replaced'});
    };
    const childBlancId = scenario.childWrongPath ? '43' : (scenario.childBlancId || playerId);
    const embed = { location: new URL(origin + 'blanc/' + childBlancId),
      top: w,
      frameElement: { tagName: 'IFRAME' },
      ...(scenario.childBilibiliLive ? {
        BilibiliLive: { ROOMID: Number(playerId), SHORT_ROOMID: Number(shortId || playerId) },
        __STORE__: { baseInfoRoom: { roomID: Number(playerId), liveStatus: scenario.childOffline ? 'PREPARING' : 'LIVE' } },
      } : {
        __NEPTUNE_IS_MY_WAIFU__: scenario.childUnproved ? undefined : claims(playerId, '', shortId),
      }) };
    const extra = vm.createContext({
      window: embed, location: embed.location, innerWidth: 1280, innerHeight: 720, URL, btoa, setTimeout, clearTimeout, performance,
      document: { body: { innerText: '' }, querySelectorAll: selector => {
        note({ type:'capture', actor:'child', mode, selector });
        if (selector === '#gift-control-vm, .gift-control-panel' && scenario.childWallet)
          return buildWallet(extra.document, embed, scenario.walletEntries);
        if (selector.startsWith('.geetest_panel') && scenario.childChallenge) return [chat];
        if (selector.startsWith('.login-panel-popover') && scenario.childLoginModal) return [chat];
        const auth = authNodes(selector, 'child');
        if (auth) return auth;
        if (selector === 'video' && !scenario.childOffline) return [video];
        if (selector === '#chat-items > *') return [{...chat, dataset:{danmaku: scenario.activity ? 'activity child chat' : 'secondary text must not escape'}}];
        return [];
      }, createElement(tag) {
        if (tag !== 'canvas') throw new Error('not a canvas');
        return { getContext() { return {drawImage(media) {
          if (media !== video) throw new Error('not embedded video');
          if (scenario.childTainted) throw new Error('canvas tainted');
          note({type:'pixels',actor:'child',mode});
        }}; }, toDataURL: () => 'data:image/jpeg;base64,/9h2ZXJpZmllZC1lbWJlZGRlZC1waXhlbHP/2Q==' };
      } },
    });
    embed.document = extra.document;
    extra.document.defaultView = embed;
    embed.getComputedStyle = () => ({visibility:'visible'});
    embed.innerWidth = 1280;
    embed.innerHeight = 720;
    if (scenario.childWallet) {
      const parentFrame = embed.frameElement;
      Object.assign(parentFrame,{ownerDocument:dom.document, clientWidth:1280,clientHeight:720,
        offsetWidth:1280,offsetHeight:720,clientLeft:0,clientTop:0,closest:()=>null,contains:()=>false,
        getBoundingClientRect:()=> box(0,0,1280,720),checkVisibility:()=> !scenario.frameHidden});
      dom.document.defaultView=w;
      dom.document.elementFromPoint = (x,y) =>
        scenario.frameOverlay || (scenario.frameClipped && x > 148) ? foreign : parentFrame;
    }
    const childFrame = {
      url: () => embed.location.href,
      isDetached: () => false,
      evaluateHandle(fn, arg) { return getHandle(this, fn, arg); },
      async frameElement() {
        note({type:'frame-handle', event:'acquired', actor:'child'});
        return {
          async scrollIntoViewIfNeeded() { if (scenario.failScroll) throw Error('synthetic scroll failure'); },
          async dispose() { note({type:'frame-handle', event:'disposed', actor:'child'}); },
        };
      },
      async evaluate(fn, arg) {
        mode = arg.mode || arg.op;
        if (mode === 'identity') note({type:'identity', actor:'child'});
        extra.arg = unwrap(arg);
        const out = await vm.runInContext('(' + fn.toString() + ')(arg)', extra);
        if (mode === 'media-only' && scenario.reloadChild) {
          // Same URL, so only the navigation generation can reject this sample.
          page.emit('framenavigated', childFrame);
        }
        return out;
      },
    };
    const peers = (scenario.peers || []).map((id, i) => {
      const actor = 'peer' + i;
      const win = {top:w, location:new URL(origin + 'blanc/' + id), frameElement:{tagName:'IFRAME'},
        __NEPTUNE_IS_MY_WAIFU__: claims(id)};
      const peer = vm.createContext({window:win, location:win.location, URL, innerWidth:1280, innerHeight:720,
        document:{querySelectorAll:() => []}});
      win.document = peer.document;
      return {url:() => win.location.href, isDetached:() => false,
        async frameElement() { note({type:'frame-handle', event:'unexpected', actor}); throw Error('unexpected scroll'); },
        async evaluate(fn, arg) {
          note({type:arg.mode, actor});
          peer.arg = arg;
          return await vm.runInContext('(' + fn.toString() + ')(arg)', peer);
        }};
    });
    page.url = frame.url;
    page.mainFrame = () => frame;
    page.frames = () => (scenario.child || scenario.activity) ? [frame, ...peers, childFrame] : [frame];
    page.goto = async () => { note({type:'synthetic-navigation'}); };
    page.setDefaultTimeout = () => {};
    page.setDefaultNavigationTimeout = () => {};
    context.pages = () => [page];
    let connected = true;
    browser.isConnected = () => connected;
    context.browser = () => browser;
    const disconnect = () => {
      connected = false;
      note({type:'browser-disconnected'});
      browser.emit('disconnected');
    };
    context.close = async () => {
      note({type:'context-close-request'});
      if (scenario.closeMode === 'refused') throw Error('synthetic close failure');
      if (scenario.closeMode === 'pending') await new Promise(() => {});
      if (scenario.closeMode !== 'no-context-event') {
        note({type:'context-closed'});
        context.emit('close');
      }
      if (scenario.closeMode === 'late-disconnect') setTimeout(disconnect, 50);
      else if (scenario.closeMode !== 'no-disconnect') disconnect();
    };
    return context;
  }
};
