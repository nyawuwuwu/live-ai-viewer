import { chromium } from 'playwright-core';
import { createInterface } from 'node:readline';
import { scan, deliver } from './outputs.mjs';

const MAX_B64 = 300 * 1024;
const TICK_MS = 3000;
const profileDir = process.argv[2];
const target = process.argv[3];
const isWriter = process.argv[4] === 'writer';

let context = null;
let timer = null;
let closed = false;

const emit = (payload) => {
  process.stdout.write(`${JSON.stringify(payload)}\n`);
};

const cleanup = async (code = 0) => {
  if (closed) return;
  closed = true;
  if (timer) clearInterval(timer);
  if (context) {
    await Promise.race([
      context.close().catch(() => {}),
      new Promise((r) => setTimeout(r, 3000)),
    ]);
  }
  if (isWriter) emit({ writer: true, writerReady: false, exactRoom: false, writerStatus: 'closed' });
  else emit({ status: 'closed' });
  process.exit(code);
};

process.stdin.resume();
process.stdin.on('end', () => cleanup(0));
process.stdin.on('close', () => cleanup(0));
process.on('SIGINT', () => cleanup(0));
process.on('SIGTERM', () => cleanup(0));
process.on('uncaughtException', () => {
  if (isWriter) emit({ writer: true, writerReady: false, exactRoom: false, writerStatus: 'error' });
  else emit({ status: 'error' });
  cleanup(1);
});
process.on('unhandledRejection', () => {
  if (isWriter) emit({ writer: true, writerReady: false, exactRoom: false, writerStatus: 'error' });
  else emit({ status: 'error' });
  cleanup(1);
});

if (!profileDir || !target || (target !== 'login' && !/^\d+$/.test(target))) {
  emit({ status: 'error' });
  process.exit(1);
}

const isLogin = target === 'login';
// Applied only for the screenshot. Do not include account controls, messages or QR overlays.
const VIDEO_ONLY = 'html,body,body * { visibility:hidden!important } video { visibility:visible!important }';
const CHILD_HOST_VIDEO_ONLY = 'html,body,body * { visibility:hidden!important } iframe[src*="/blanc/"] { visibility:visible!important }';
const inRoom = (url) => /^https:\/\/live\.bilibili\.com\/\d+\/?(?:[?#]|$)/.test(url);
const blancRe = (ids) => {
  const escaped = ids.filter(Boolean).join('|');
  return new RegExp(`^https:\\/\\/live\\.bilibili\\.com\\/blanc\\/(?:${escaped})(?:[/?#]|$)`);
};

const inspectFrame = async (frame, captureAudio, writerMode) => frame.evaluate(({ captureAudio, writerMode }) => {
  const onScreen = el => {
    const rect = el.getBoundingClientRect();
    return rect.width > 1 && rect.height > 1 && rect.right > 0 && rect.bottom > 0 &&
      rect.left < innerWidth && rect.top < innerHeight &&
      el.checkVisibility({ opacityProperty: true, visibilityProperty: true });
  };
  const visible = (selector) => [...document.querySelectorAll(selector)].some(onScreen);
  const verify = visible('.geetest_panel, .geetest_popup_box, .geetest_captcha, .geetest_boxShow, .geetest_popup_ghost, [class*="bili-verify"], iframe[src*="captcha"], iframe[src*="geetest"]');
  const login = visible('.login-panel-popover, .passport-login-container, [class*="login-modal"], iframe[src*="passport.bilibili.com"]');
  const visitorHint = visible('.visitor-hint, .unlogin-popover');
  const video = [...document.querySelectorAll('video')].filter(onScreen).sort((a,b) => b.clientWidth*b.clientHeight - a.clientWidth*a.clientHeight)[0];

  let wav;
  let thumb;
  const playing = !!video && !video.paused && !video.ended && video.readyState >= 2;

  if (video) {
    if (!writerMode && captureAudio) {
      video.muted = false;
      video.volume = 1;
      try {
        const taps = (window.__liveAiAudioTaps ||= new WeakMap());
        let tap = taps.get(video);
        if (!tap) {
          const RATE = 16000;
          const CAP = RATE * 4;
          let ctx;
          try { ctx = new AudioContext({ sampleRate: RATE }); } catch { ctx = new AudioContext(); }
          const source = ctx.createMediaElementSource(video);
          const proc = ctx.createScriptProcessor(4096, 1, 1);
          proc.channelCount = 1;
          proc.channelCountMode = 'explicit';
          const gain = ctx.createGain();
          gain.gain.value = 0;
          const ring = new Float32Array(CAP);
          tap = { ctx, source, proc, gain, ring, writePos: 0, unread: 0, rate: RATE, cap: CAP };
          proc.onaudioprocess = (ev) => {
            const input = ev.inputBuffer.getChannelData(0);
            const sr = ctx.sampleRate;
            const len = sr === RATE ? input.length : Math.floor((input.length * RATE) / sr);
            const ratio = sr / RATE;
            for (let i = 0; i < len; i++) {
              const p = i * ratio;
              const idx = Math.floor(p);
              const a = input[idx] ?? 0;
              tap.ring[tap.writePos] = sr === RATE ? (input[i] ?? 0) : a + ((input[idx + 1] ?? a) - a) * (p - idx);
              tap.writePos = (tap.writePos + 1) % CAP;
              if (tap.unread < CAP) tap.unread++;
            }
          };
          source.connect(proc);
          proc.connect(gain);
          gain.connect(ctx.destination);
          taps.set(video, tap);
        }
        if (tap.ctx.state === 'suspended') tap.ctx.resume().catch(() => {});
        if (video.paused && !video.ended) {
          video.play().catch(() => {
            video.muted = true;
            video.play().catch(() => {});
          });
        }
        if (tap.unread >= 1600) {
          const count = tap.unread;
          const start = (tap.writePos - count + tap.cap) % tap.cap;
          const dataBytes = count * 2;
          const buf = new ArrayBuffer(44 + dataBytes);
          const v = new DataView(buf);
          const str = (o, s) => { for (let i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i)); };
          str(0, 'RIFF'); v.setUint32(4, 36 + dataBytes, true); str(8, 'WAVE'); str(12, 'fmt ');
          v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
          v.setUint32(24, tap.rate, true); v.setUint32(28, tap.rate * 2, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true);
          str(36, 'data'); v.setUint32(40, dataBytes, true);
          for (let i = 0; i < count; i++) {
            const s = Math.max(-1, Math.min(1, tap.ring[(start + i) % tap.cap] ?? 0));
            v.setInt16(44 + i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true);
          }
          const bytes = new Uint8Array(buf);
          let bin = '';
          for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
          wav = btoa(bin);
          tap.unread = 0;
        }
      } catch {
        video.muted = true;
        video.volume = 0;
      }
    } else {
      video.muted = true;
      video.volume = 0;
      if (video.paused && !video.ended) video.play().catch(() => {});
      const tap = window.__liveAiAudioTaps?.get(video);
      if (tap) tap.unread = 0;
    }

    if (!writerMode && playing) {
      try {
        const canvas = (window.__liveAiThumbCanvas ||= Object.assign(document.createElement('canvas'), { width: 16, height: 16 }));
        const ctx2d = canvas.getContext('2d');
        if (ctx2d) {
          ctx2d.drawImage(video, 0, 0, 16, 16);
          const rgba = ctx2d.getImageData(0, 0, 16, 16).data;
          const rgb = new Uint8Array(16 * 16 * 3);
          for (let i = 0, j = 0; i < rgba.length; i += 4, j += 3) {
            rgb[j] = rgba[i];
            rgb[j + 1] = rgba[i + 1];
            rgb[j + 2] = rgba[i + 2];
          }
          let bin = '';
          for (let i = 0; i < rgb.length; i++) bin += String.fromCharCode(rgb[i]);
          thumb = btoa(bin);
        }
      } catch { /* cross-origin canvas taint falls back to server comparison */ }
    }
  }

  const r = video ? video.getBoundingClientRect() : null;
  const bodyText = document.body?.innerText || '';
  const offline =
    (!video || video.paused || video.readyState === 0) &&
    (/未开播|已结束|直播已关闭|休息中/.test(bodyText) ||
      visible('.web-player-ending-panel, .live-room-offline'));

  const chatTa = [...document.querySelectorAll('#chat-control-panel-vm textarea, .chat-control-panel textarea, .chat-input-ctnr textarea, .chat-input-container textarea, .chat-input-panel textarea')].find(onScreen);
  const chatMaxLength = chatTa && Number.isFinite(chatTa.maxLength) && chatTa.maxLength > 0 ? chatTa.maxLength : 0;
  const hasControls = writerMode
    ? visible('#chat-control-panel-vm textarea, .chat-control-panel textarea, .chat-input-ctnr textarea, .chat-input-container textarea, .chat-input-panel textarea, #gift-control-vm .gift-item, .gift-control-panel .gift-item, .gift-panel .gift-item, .gift-list .gift-item')
    : false;
  const loggedIn = !login && !visitorHint && !!chatTa;
  const rawRoom = window.__NEPTUNE_IS_MY_WAIFU__?.roomInitRes?.data || window.__NEPTUNE_IS_MY_WAIFU__?.roomInfoRes?.data?.room_info || null;
  const roomMeta = rawRoom ? {
    roomId: rawRoom.room_id ? String(rawRoom.room_id) : '',
    shortId: rawRoom.short_id ? String(rawRoom.short_id) : '',
  } : null;

  const lines = [];
  const seen = new Set();
  for (const el of document.querySelectorAll('#chat-items > *')) {
    const box = el.getBoundingClientRect();
    if (box.width <= 0 || box.height <= 0) continue;
    const cls = String(el.className || '');
    let line = '';
    if (cls.includes('danmaku-item') || el.dataset?.danmaku) {
      const msg = (el.dataset?.danmaku || el.querySelector('.danmaku-content,.danmaku-item-right')?.textContent || '').trim();
      if (!msg) continue;
      const uname = (el.dataset?.uname || el.querySelector('.user-name')?.textContent || '').replace(/[:：\s]+$/g, '').trim();
      let role = '';
      if (el.querySelector('.anchor-icon,.up-icon,[class*="anchor"]')) role = '[主播]';
      else if (el.querySelector('.admin-icon,.manager-icon,[class*="admin"]')) role = '[房管]';
      else if (el.querySelector('.guard-icon,[class*="guard-level"]')) role = '[舰长]';
      line = uname ? `${role}${uname}: ${msg}` : `${role}${msg}`;
    } else if (/super[-_]?chat/i.test(cls) || el.querySelector('.superChat-card-detail,.super-chat-item')) {
      const sc = (el.innerText || '').trim().replace(/\s+/g, ' ');
      if (sc) line = `[SC] ${sc}`;
    } else if (/gift[-_]?item|guard[-_]?buy|welcome[-_]?guard/i.test(cls)) {
      const giftTxt = (el.innerText || '').trim().replace(/\s+/g, ' ');
      if (giftTxt) line = `${/guard/i.test(cls) ? '[上舰]' : '[礼物]'} ${giftTxt}`;
    }
    const bounded = line.slice(0, 280);
    if (bounded && !seen.has(bounded)) {
      seen.add(bounded);
      lines.push(bounded);
    }
  }

  return {
    verify, login, visitorHint, loggedIn, chatMaxLength, roomMeta,
    offline,
    hasControls,
    lines,
    wav,
    thumb,
    hasVideo: !!video && !!r && r.width > 10 && r.height > 10,
    playing: !!video && !video.paused && !video.ended && video.readyState >= 2,
    currentTime: video ? video.currentTime : 0,
    rect: r ? { x: r.x, y: r.y, width: r.width, height: r.height } : null,
  };
}, { captureAudio, writerMode });

const resolveLiveState = async (page, captureAudio, writerMode, allowedIds) => {
  const mainFrame = page.mainFrame();
  const mainState = await inspectFrame(mainFrame, captureAudio, writerMode);
  if (mainState.verify || mainState.login || mainState.hasVideo || mainState.hasControls || mainState.lines.length || mainState.offline) {
    return { frame: mainFrame, isChild: false, state: mainState, mainMeta: mainState.roomMeta };
  }
  const re = blancRe(allowedIds);
  const child = page.frames().find((f) => f !== mainFrame && !f.isDetached() && re.test(f.url()));
  if (!child) {
    return { frame: mainFrame, isChild: false, state: mainState, mainMeta: mainState.roomMeta };
  }
  try {
    const childState = await inspectFrame(child, captureAudio, writerMode);
    return {
      frame: child,
      isChild: true,
      mainMeta: mainState.roomMeta || childState.roomMeta,
      state: {
        ...childState,
        verify: mainState.verify || childState.verify,
        login: mainState.login || childState.login,
      },
    };
  } catch {
    return { frame: mainFrame, isChild: false, state: mainState, mainMeta: mainState.roomMeta };
  }
};

const captureVideoJpeg = async (page, frame, rect, isChild) => {
  const vp = page.viewportSize() || { width: 1280, height: 720 };
  let offsetX = 0;
  let offsetY = 0;
  if (isChild) {
    const el = await frame.frameElement();
    const box = el ? await el.boundingBox() : null;
    if (!box) return undefined;
    offsetX = box.x;
    offsetY = box.y;
  }
  const x = Math.max(0, Math.floor(offsetX + rect.x));
  const y = Math.max(0, Math.floor(offsetY + rect.y));
  const width = Math.min(vp.width - x, Math.floor(rect.width));
  const height = Math.min(vp.height - y, Math.floor(rect.height));
  if (width < 10 || height < 10) return undefined;
  if (isChild) {
    await frame.evaluate((css) => {
      let style = document.querySelector('style[data-live-ai-video-only]');
      if (!style) {
        style = document.createElement('style');
        style.setAttribute('data-live-ai-video-only', '1');
        (document.head || document.documentElement).appendChild(style);
      }
      style.textContent = css;
    }, VIDEO_ONLY);
  }
  try {
    for (const quality of [75, 55, 35, 20]) {
      if (!inRoom(page.url())) return undefined;
      const buf = await page.screenshot({
        clip: { x, y, width, height },
        type: 'jpeg',
        quality,
        style: isChild ? CHILD_HOST_VIDEO_ONLY : VIDEO_ONLY,
        timeout: 3500,
      });
      const b64 = buf.toString('base64');
      if (b64.length <= MAX_B64) return b64;
    }
    return undefined;
  } finally {
    if (isChild) {
      await frame.evaluate(() => {
        document.querySelector('style[data-live-ai-video-only]')?.remove();
      }).catch(() => {});
    }
  }
};

try {
  context = await chromium.launchPersistentContext(profileDir, {
    channel: 'msedge',
    chromiumSandbox: true,
    headless: !isLogin,
    viewport: isLogin ? null : { width: 1280, height: 720 },
    args: isLogin
      ? ['--no-first-run', '--no-default-browser-check']
      : ['--mute-audio', '--autoplay-policy=no-user-gesture-required', '--no-first-run'],
  });

  const page = context.pages()[0] ?? (await context.newPage());
  page.setDefaultTimeout(15000);
  page.setDefaultNavigationTimeout(20000);
  context.on('close', () => cleanup(0));
  page.on('close', () => {
    if (context.pages().length === 0) cleanup(0);
  });

  if (isWriter) emit({ writer: true, writerReady: false, exactRoom: false, writerStatus: 'opening' });
  else emit({ status: 'opening' });

  if (isLogin) {
    await page.goto('https://passport.bilibili.com/login', { waitUntil: 'domcontentloaded' });
    emit({ status: 'login' });
    timer = setInterval(() => {
      if (!closed) emit({ status: 'login' });
    }, TICK_MS);
  } else {
    await page.goto(`https://live.bilibili.com/${target}`, { waitUntil: 'domcontentloaded' });

    let lastTime = -1;
    let stallCount = 0;
    let lastReloadAt = 0;
    let resolvedRoomId = '';
    let busy = false;
    let previous = new Set();
    let boundRoom = '';
    let canWrite = false;
    let revision = -1;
    let offers = [];
    let sending = false;
    let scanning = false;
    let scanRequested = false;
    let audioEnabled = !isWriter;
    let activeFrame = page.mainFrame();
    const sameRoom = () => {
      if (!inRoom(page.url())) return false;
      const pid = new URL(page.url()).pathname.replaceAll('/', '');
      return pid === target || (Boolean(resolvedRoomId) && pid === resolvedRoomId);
    };
    createInterface({input:process.stdin}).on('line', async raw => {
      let cmd;
      try { cmd = JSON.parse(raw); } catch { return; }
      if (cmd.kind === 'media') {
        audioEnabled = !isWriter && cmd.audio === true;
        return;
      }
      if (cmd.kind === 'permissions') {
        revision = cmd.revision;
        scanRequested = cmd.scan === true;
        if (scanRequested) offers = [];
        return;
      }
      const active = () => !closed && canWrite && sameRoom() && cmd.revision === revision && !activeFrame.isDetached();
      if (!active() || sending || scanning) {
        emit({receipt:cmd.id, outcome:'blocked'});
        return;
      }
      sending = true;
      try {
        const outcome = await deliver(activeFrame, cmd, active, offers, page);
        emit({receipt:cmd.id, outcome});
      } finally { sending=false; }
    });
    page.on('framenavigated', frame => {
      if (frame === page.mainFrame()) {
        canWrite = false;
        revision = -1;
        offers = [];
        activeFrame = page.mainFrame();
      }
    });

    const emitWriter = (writerStatus, extra = {}) => {
      emit({
        writer: true,
        writerReady: writerStatus === 'ready' && sameRoom(),
        exactRoom: sameRoom(),
        writerStatus,
        ...extra,
      });
    };

    const tick = async () => {
      if (closed || busy || sending) return;
      busy = true;
      try {
        const url = page.url();
        canWrite = false;
        if (url.startsWith('https://passport.bilibili.com/')) {
          if (isWriter) emitWriter('login');
          else emit({ status: 'login' });
          return;
        }
        if (!inRoom(url) || (boundRoom && new URL(url).pathname !== boundRoom)) {
          if (isWriter) emitWriter('verify');
          else emit({ status: 'verify' });
          return;
        }

        const { frame, isChild, state, mainMeta } = await resolveLiveState(
          page,
          audioEnabled,
          isWriter,
          [target, resolvedRoomId],
        );
        if (
          !resolvedRoomId &&
          mainMeta?.roomId &&
          (mainMeta.roomId === target || mainMeta.shortId === target)
        ) {
          resolvedRoomId = mainMeta.roomId;
        }
        activeFrame = frame;

        if (state.verify || state.login) {
          const st = state.verify ? 'verify' : 'login';
          if (isWriter) emitWriter(st, { loggedIn: false });
          else emit({ status: st, loggedIn: false });
          return;
        }
        const lines = state.lines.slice(-20).filter(x => !previous.has(x));
        if (isWriter) {
          if (state.offline) {
            previous.clear();
            emitWriter('offline', { loggedIn: state.loggedIn });
            return;
          }
          const readyNow = sameRoom() && (state.hasVideo || state.hasControls);
          if (readyNow) {
            boundRoom = new URL(url).pathname;
            previous = new Set(state.lines);
            canWrite = state.loggedIn === true;
            emitWriter('ready', { lines, loggedIn: state.loggedIn, chatMaxLength: state.chatMaxLength });
            if (scanRequested && canWrite && !sending) {
              scanning = true;
              scanRequested = false;
              const before = revision;
              try {
                offers = await scan(frame, () => before === revision && sameRoom() && !closed && !frame.isDetached(), page);
                if (before === revision) {
                  emit({
                    menu: offers.map(({ name, unit, supportsQty }) => ({ name, unit, singleOnly: supportsQty === false })),
                    revision,
                  });
                }
              } finally { scanning = false; }
            }
          } else {
            emitWriter('opening', { lines, loggedIn: state.loggedIn });
          }
          return;
        }

        if (state.hasVideo && state.playing) {
          stallCount = lastTime >= 0 && Math.abs(state.currentTime - lastTime) < 0.05 ? stallCount + 1 : 0;
          lastTime = state.currentTime;
          if (stallCount >= 6 && Date.now() - lastReloadAt >= 60_000) {
            lastReloadAt = Date.now();
            stallCount = 0;
            lastTime = -1;
            emit({ status: 'stalled', loggedIn: state.loggedIn });
            await page.reload({ waitUntil: 'domcontentloaded' }).catch(() => {});
            return;
          }
          const status = stallCount >= 2 ? 'stalled' : 'playing';
          const out = { status, lines, exactRoom: sameRoom(), loggedIn: state.loggedIn, chatMaxLength: state.chatMaxLength };
          boundRoom = new URL(url).pathname;
          if (status === 'playing' && state.rect) {
            const jpeg = await captureVideoJpeg(page, frame, state.rect, isChild);
            if (jpeg) {
              out.jpeg = jpeg;
              if (state.thumb) out.thumb = state.thumb;
            }
          }
          if (status === 'playing' && audioEnabled && state.wav) {
            out.wav = state.wav;
          }
          if (page.url() === url) {
            if (status === 'playing') previous = new Set(state.lines);
            canWrite = status === 'playing' && sameRoom() && state.loggedIn === true;
            emit(out);
            if (scanRequested && canWrite && !sending) {
              scanning = true;
              scanRequested = false;
              const before = revision;
              try {
                offers = await scan(frame, () => before === revision && sameRoom() && !closed && !frame.isDetached(), page);
                if (before === revision) {
                  emit({
                    menu: offers.map(({ name, unit, supportsQty }) => ({ name, unit, singleOnly: supportsQty === false })),
                    revision,
                  });
                }
              } finally { scanning = false; }
            }
          }
        } else {
          lastTime = -1;
          stallCount = 0;
          if (url !== page.url()) return;
          if (!state.offline && state.lines.length && sameRoom()) {
            boundRoom = new URL(url).pathname;
            previous = new Set(state.lines);
            emit({ status: 'chat_only', lines, exactRoom: true, loggedIn: state.loggedIn, chatMaxLength: state.chatMaxLength });
          } else {
            previous.clear();
            emit({ status: state.offline ? 'offline' : 'waiting', loggedIn: state.loggedIn });
          }
        }
      } catch {
        if (!closed) {
          if (isWriter) emitWriter('error');
          else emit({ status: 'stalled' });
        }
      } finally {
        busy = false;
      }
    };

    await tick();
    timer = setInterval(tick, TICK_MS);
  }
} catch {
  if (isWriter) emit({ writer: true, writerReady: false, exactRoom: false, writerStatus: 'error' });
  else emit({ status: 'error' });
  await cleanup(1);
}
