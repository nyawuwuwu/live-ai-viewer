import { EventEmitter } from 'node:events';
import vm from 'node:vm';

const scenario = JSON.parse(process.env.SYNTHETIC_ROOM);
const note = message => process.stderr.write(JSON.stringify(message) + '\n');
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
      getBoundingClientRect: () => ({ width: 10, height: 10, right: 10, bottom: 10, left: 0, top: 0 }) };
    const video = { paused: false, ended: false, readyState: 4, videoWidth: 1280, videoHeight: 720,
      clientWidth: 1280, clientHeight: 720, currentTime: 10, checkVisibility: () => true,
      getBoundingClientRect: () => ({ width: 1280, height: 720, right: 1280, bottom: 720, left: 0, top: 0 }) };
    const pausedVideo = { ...video, paused:true, play: async () => {} };
    const authNodes = (selector, actor) => {
      const editor = actor === 'child' ? scenario.childLoggedIn : scenario.writeProbe || scenario.scanProbe;
      if (selector.includes('#chat-control-panel-vm textarea') && editor) {
        const field = {...chat, maxLength:40, disabled:!!scenario.disabled, readOnly:!!scenario.readOnly,
          matches: () => false, closest: () => scenario.inert ? chat : null};
        return scenario.twoEditors ? [field, {...field}] : [field];
      }
      if (selector.includes('header-entry-avatar') && editor && !scenario.noProfile) {
        const a = {...chat, href:'https://space.bilibili.com/123', checkVisibility:() => !scenario.hiddenProfile};
        return scenario.conflictingProfiles ? [a, {...a, href:'https://space.bilibili.com/124'}] : [a];
      }
      if (selector.includes('.visitor-hint') && (scenario.visitor || (actor === 'top' && scenario.topVisitor))) return [chat];
      if (selector.includes('.pay-panel') && actor === 'top' && scenario.topPayment) return [chat];
      return null;
    };
    let processor, pumped = false, inScan = false;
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
      document: { body: { innerText: scenario.bodyOfflineNoise ? '推荐主播 未开播 休息中' : '' }, querySelectorAll: selector => {
        note({ type: 'capture', mode, afterNavigation: moved, selector });
        if (selector === 'video' && scenario.preview) return [video];
        if (selector === 'video' && scenario.topPaused) return [pausedVideo];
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
    const frame = {
      url: () => origin + path,
      isDetached: () => false,
      async syntheticDelivery() {
        note({type:'synthetic-delivery'});
        if (scenario.afterDelivery === 'changed') w.__NEPTUNE_IS_MY_WAIFU__ = claims('43');
        if (scenario.afterDelivery === 'navigated') page.emit('framenavigated', frame);
        return 'submitted';
      },
      async syntheticScan(active) {
        inScan = true;
        note({type:'scan-start'});
        await new Promise(r => setTimeout(r, 420));
        note({type:'scan-end', current:!!active()});
        inScan = false;
        return [{name:'synthetic menu item', unit:2, index:0}];
      },
      async evaluate(fn, arg) {
        if (arg.mode === 'sample' && scenario.scanProbe) {
          video.currentTime += 1;
          if (processor?.onaudioprocess && arg.captureAudio) {
            const blocks = pumped ? 1 : 20;
            pumped = true;
            for (let i = 0; i < blocks; i++)
              processor.onaudioprocess({inputBuffer:{getChannelData:() => new Float32Array(4096)}});
          }
        }
        dom.arg = arg;
        mode = arg.mode;
        const result = vm.runInContext('(' + fn.toString() + ')(arg)', dom);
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
      window: embed, location: embed.location, innerWidth: 1280, innerHeight: 720, URL, btoa,
      document: { body: { innerText: '' }, querySelectorAll: selector => {
        note({ type:'capture', actor:'child', mode, selector });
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
    const childFrame = {
      url: () => embed.location.href,
      isDetached: () => false,
      async frameElement() {
        note({type:'frame-handle', event:'acquired', actor:'child'});
        return {
          async scrollIntoViewIfNeeded() { if (scenario.failScroll) throw Error('synthetic scroll failure'); },
          async dispose() { note({type:'frame-handle', event:'disposed', actor:'child'}); },
        };
      },
      async evaluate(fn, arg) {
        mode = arg.mode;
        if (mode === 'identity') note({type:'identity', actor:'child'});
        extra.arg = arg;
        const out = vm.runInContext('(' + fn.toString() + ')(arg)', extra);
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
          return vm.runInContext('(' + fn.toString() + ')(arg)', peer);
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
