import { chromium } from 'playwright-core';
import { createInterface } from 'node:readline';
import { scan, deliver } from './outputs.mjs';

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
const roomPathId = (url) => /^https:\/\/live\.bilibili\.com\/([1-9]\d{0,18})\/?(?:[?#]|$)/.exec(url)?.[1] || '';
const blancPathId = (url) => /^https:\/\/live\.bilibili\.com\/blanc\/([1-9]\d{0,18})\/?(?:[?#]|$)/.exec(url)?.[1] || '';
const blancRe = (ids) => {
  const escaped = [...new Set(ids.filter(Boolean))].join('|');
  return new RegExp(`^https:\\/\\/live\\.bilibili\\.com\\/blanc\\/(?:${escaped})(?:[/?#]|$)`);
};

const chatKey = row => typeof row === 'string' ? 'line:' + row : 'own:' + row.line;
const isRoomId = value => /^[1-9]\d{0,18}$/.test(value ?? '');
// Capture and authority are evaluated in the actual document, not inferred
// from a matching URL or an earlier asynchronous metadata lookup.
const inspectFrame = (frame, options) => frame.evaluate(({ mode, captureAudio, writerMode, audioEpoch, proof, expectedUrl }) => {
  const numericId = value => /^[1-9]\d{0,18}$/.test(value ?? '');
  const topRouteId = href => /^https:\/\/live\.bilibili\.com\/([1-9]\d{0,18})\/?(?:[?#]|$)/.exec(href ?? '')?.[1] || '';
  const blancRouteId = href => /^https:\/\/live\.bilibili\.com\/blanc\/([1-9]\d{0,18})\/?(?:[?#]|$)/.exec(href ?? '')?.[1] || '';
  const isActivityShell = win => Boolean(win && (win.__BILIACT_ENV__ || win.__BILIACT_PAGEINFO__ || win.__initialState));
  const roomIdentity = context => {
    const ids = new Set();
    const shorts = new Set();
    const addRoom = value => { const s = String(value ?? ''); if (numericId(s)) ids.add(s); };
    const addShort = (value, roomRef) => {
      const s = String(value ?? '');
      if (numericId(s) && s !== String(roomRef ?? '')) shorts.add(s);
    };
    const state = context.__NEPTUNE_IS_MY_WAIFU__;
    for (const row of [state?.roomInitRes?.data, state?.roomInfoRes?.data?.room_info]) {
      addRoom(row?.room_id);
      addShort(row?.short_id, row?.room_id);
    }
    const bl = context.BilibiliLive;
    if (bl && typeof bl === 'object') {
      addRoom(bl.ROOMID);
      addShort(bl.SHORT_ROOMID, bl.ROOMID);
    }
    const storeRoom = context.__STORE__?.baseInfoRoom;
    if (storeRoom && typeof storeRoom === 'object') {
      addRoom(storeRoom.roomID);
    }
    if (ids.size > 1 || shorts.size > 1) return { reason: 'metadata_conflict' };
    if (!ids.size) return { reason: 'metadata_missing' };
    const [roomId] = ids;
    const [shortId = ''] = shorts;
    return { roomId, shortId };
  };
  const onScreen = el => {
    const rect = el.getBoundingClientRect();
    return rect.width > 1 && rect.height > 1 && rect.right > 0 && rect.bottom > 0 &&
      rect.left < innerWidth && rect.top < innerHeight &&
      el.checkVisibility({ opacityProperty: true, visibilityProperty: true });
  };
  const visible = (selector) => [...document.querySelectorAll(selector)].some(onScreen);
  const checkChallenges = () => ({
    verify: visible('.geetest_panel, .geetest_popup_box, .geetest_captcha, .geetest_boxShow, .geetest_popup_ghost, [class*="bili-verify"], .bili-captcha, iframe[src*="captcha"], iframe[src*="geetest"]'),
    login: visible('.login-panel-popover, .passport-login-container, .bili-mini-login-wrapper, .bili-mini-content-wp, [class*="login-modal"], iframe[src*="passport.bilibili.com"]'),
  });
  const matchingContext = (binding, href) => {
    try {
      if (!binding || location.href !== href || window.top.location.href !== binding.topUrl) return false;
      const topPath = topRouteId(binding.topUrl);
      if (!topPath) return false;
      const host = roomIdentity(window.top);
      const source = roomIdentity(window);
      if (!source || source.reason || source.roomId !== binding.roomId) return false;
      const matchesSource = id => Boolean(id) && (id === source.roomId || (Boolean(source.shortId) && id === source.shortId));
      if (!matchesSource(binding.target) || !matchesSource(topPath)) return false;
      if (binding.activityShell) {
        if (window === window.top) return false;
        if (!host || host.reason !== 'metadata_missing' || !isActivityShell(window.top)) return false;
        const childPath = blancRouteId(href);
        if (!matchesSource(childPath)) return false;
        const frameEl = window.frameElement;
        if (!frameEl || frameEl.tagName !== 'IFRAME') return false;
        return true;
      }
      return !!host && !host.reason && host.roomId === binding.roomId &&
        (binding.target === host.roomId || (Boolean(host.shortId) && binding.target === host.shortId)) &&
        (!host.shortId || !source.shortId || host.shortId === source.shortId);
    } catch {
      return false; // Cannot prove the actual document and its parent are the same room.
    }
  };
  if (mode === 'identity') {
    if (location.href !== expectedUrl) return { reason: 'navigation_changed' };
    return { ...roomIdentity(window), activityShell: window === window.top && isActivityShell(window) };
  }
  if (mode === 'challenge-check') {
    if (location.href !== expectedUrl) return {};
    return checkChallenges();
  }
  const localOnly = mode === 'local-preview';
  const mediaOnly = mode === 'media-only';
  const verified = !localOnly && matchingContext(proof, expectedUrl);
  if (mode === 'check') return verified;
  if (localOnly) {
    // This fallback samples only the top requested document, never a child
    // frame or a document that replaced the observed URL mid-poll.
    if (window !== window.top || location.href !== expectedUrl) return {};
    if (roomIdentity(window).reason !== 'metadata_missing') return {};
  } else if (!verified) return { verified: false };
  const { verify, login } = checkChallenges();
  if (verify || login) return localOnly ? { verify, login, previewJpeg: '' } : { verified: true, verify, login, lines: [] };
  const video = [...document.querySelectorAll('video')].filter(onScreen).sort((a,b) => b.clientWidth*b.clientHeight - a.clientWidth*a.clientHeight)[0];
  const playing = !!video && !video.paused && !video.ended && video.readyState >= 2;
  function frameJpeg(maxWidth, maxHeight, maxLength) {
    // An isolated canvas copies only the player's video pixels, not overlays
    // or the browser page. A tainted canvas never falls back to screenshots.
    try {
      const width = video.videoWidth, height = video.videoHeight;
      if (width > 0 && height > 0) {
        const factor = Math.min(1, maxWidth / width, maxHeight / height);
        const shot = localOnly ? document.createElement('canvas')
          : (window.__liveAiFrameCanvas ||= document.createElement('canvas'));
        shot.width = Math.max(1, Math.floor(width * factor));
        shot.height = Math.max(1, Math.floor(height * factor));
        shot.getContext('2d').drawImage(video, 0, 0, shot.width, shot.height);
        for (const quality of [.75, .55, .35, .2]) {
          const encoded = shot.toDataURL('image/jpeg', quality);
          const bytes = encoded.startsWith('data:image/jpeg;base64,') ? encoded.slice(23) : '';
          if (bytes && bytes.length <= maxLength) return bytes;
        }
      }
    } catch { /* Keep the local picture unavailable if the player blocks capture. */ }
    return '';
  }
  if (localOnly) {
    // Do not create/use audio taps, inspect account metadata, or collect chat.
    return { previewJpeg: playing ? frameJpeg(640, 360, 160 * 1024) : '' };
  }
  const r = video ? video.getBoundingClientRect() : null;
  const hasVideo = Boolean(r && r.width > 10 && r.height > 10);
  if (mediaOnly && (!hasVideo || !playing)) return { verified: true, hasVideo, playing: false };

  let wav;
  let thumb;
  let jpeg;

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
          tap = { ctx, source, proc, gain, ring, writePos: 0, unread: 0, rate: RATE, cap: CAP,
                  enabled: true, epoch: audioEpoch, url: expectedUrl, proof };
          proc.onaudioprocess = (ev) => {
            if (!tap.enabled || !matchingContext(tap.proof, tap.url)) {
              tap.unread = 0;
              return;
            }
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
        if (tap.epoch !== audioEpoch || tap.url !== expectedUrl) {
          tap.unread = 0;
          tap.epoch = audioEpoch;
          tap.url = expectedUrl;
        }
        tap.proof = proof;
        tap.enabled = true;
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
      if (tap) { tap.unread = 0; tap.enabled = false; }
    }

    if (!writerMode && playing) {
      jpeg = frameJpeg(1280, 720, 300 * 1024);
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

  if (mediaOnly) return { verified: true, hasVideo, playing, currentTime: video.currentTime, jpeg, wav, thumb };
  const visitorHint = visible('.visitor-hint, .unlogin-popover');
  const liveStoreStatus = String(window.__STORE__?.baseInfoRoom?.liveStatus || '').toUpperCase();
  const neptuneState = window.__NEPTUNE_IS_MY_WAIFU__;
  const neptuneLiveStatuses = [
    neptuneState?.roomInitRes?.data?.live_status,
    neptuneState?.roomInfoRes?.data?.room_info?.live_status,
  ].filter(v => v === 0 || v === 1 || v === 2);
  const playerEndingVisible = visible(
    '.web-player-ending-panel, .live-room-offline, #head-info-vm .closedown-profile, .header-info-ctnr .closedown-profile'
  );
  const playerOfflineText = [...document.querySelectorAll('#live-player-ctnr, #live-player, .web-player-ending-panel, .live-room-offline')]
    .filter(onScreen)
    .some(el => /未开播|直播已结束|直播已关闭|休息中|主播已下播/.test(el.innerText || ''));
  const stateSaysOffline = liveStoreStatus === 'PREPARING' || liveStoreStatus === 'ROUND' ||
    (!liveStoreStatus && neptuneLiveStatuses.length > 0 && neptuneLiveStatuses.every(s => s === 0));
  const stateSaysLive = liveStoreStatus === 'LIVE';
  const offline = !playing && (
    playerEndingVisible ||
    (!stateSaysLive && (stateSaysOffline || playerOfflineText))
  );

  const chatTa = [...document.querySelectorAll('#chat-control-panel-vm textarea, .chat-control-panel textarea, .chat-input-ctnr textarea, .chat-input-container textarea, .chat-input-panel textarea')].find(onScreen);
  const chatMaxLength = chatTa && Number.isFinite(chatTa.maxLength) && chatTa.maxLength > 0 ? chatTa.maxLength : 0;
  const hasControls = writerMode
    ? visible('#chat-control-panel-vm textarea, .chat-control-panel textarea, .chat-input-ctnr textarea, .chat-input-container textarea, .chat-input-panel textarea, #gift-control-vm .gift-item, .gift-control-panel .gift-item, .gift-panel .gift-item, .gift-list .gift-item')
    : false;
  const loggedIn = !login && !visitorHint && !!chatTa;

  // Account-profile control only, never infer identity from a nickname or chat text.
  // Compare public DOM IDs in the page; no IDs or account URLs leave the frame.
  const profileIds = new Set();
  if (loggedIn) {
    const docs = [document];
    try {
      if (window !== window.top && window.top?.document) docs.push(window.top.document);
    } catch { /* cross-origin top */ }
    for (const doc of docs) {
      for (const a of doc.querySelectorAll('header a.header-entry-avatar[href], .bili-header a.header-entry-avatar[href], #bili-header-container a.header-entry-avatar[href]')) {
        if (doc === document && !onScreen(a)) continue;
        try {
          const u = new URL(a.href);
          const id = u.pathname.match(/^\/([1-9]\d*)\/?$/)?.[1];
          if (u.origin === 'https://space.bilibili.com' && id) profileIds.add(id);
        } catch { /* Unable to verify: preserve the chat line. */ }
      }
    }
  }
  const ownId = profileIds.size === 1 ? [...profileIds][0] : '';
  const lines = [];
  const seen = new Set();
  for (const el of document.querySelectorAll('#chat-items > *')) {
    const box = el.getBoundingClientRect();
    if (box.width <= 0 || box.height <= 0) continue;
    const cls = String(el.className || '');
    let line = '', ownText = '';
    if (cls.includes('danmaku-item') || el.dataset?.danmaku) {
      const msg = (el.dataset?.danmaku || el.querySelector('.danmaku-content,.danmaku-item-right')?.textContent || '').trim();
      if (!msg) continue;
      if (ownId && el.dataset?.uid === ownId && msg.length <= 160) ownText = msg;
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
    const key = (ownText ? 'own:' : 'line:') + bounded;
    if (bounded && !seen.has(key)) {
      seen.add(key);
      lines.push(ownText ? { line: bounded, ownText } : bounded);
    }
  }

  return {
    verified: true, verify, login, loggedIn, chatMaxLength,
    offline, hasControls, lines, wav, thumb, jpeg,
    hasVideo,
    playing: !!video && !video.paused && !video.ended && video.readyState >= 2,
    currentTime: video ? video.currentTime : 0,
  };
}, options);

const proveFrame = (frame, proof, expectedUrl) =>
  inspectFrame(frame, { mode: 'check', proof, expectedUrl }).catch(() => false);

const resolveLiveState = async (
  page, captureAudio, writerMode, allowedIds, audioEpoch, proof, frameGeneration, activityChild = null,
) => {
  const options = { mode: 'sample', captureAudio, writerMode, audioEpoch, proof };
  if (proof.activityShell && activityChild) {
    const childUrl = activityChild.url();
    const childGeneration = frameGeneration(activityChild);
    const state = await inspectFrame(activityChild, { ...options, expectedUrl: childUrl });
    return { frame: activityChild, sourceUrl: childUrl, frameGeneration: childGeneration, state };
  }
  const mainFrame = page.mainFrame();
  const mainGeneration = frameGeneration(mainFrame);
  const mainState = await inspectFrame(mainFrame, { ...options, expectedUrl: proof.topUrl });
  const primary = { frame: mainFrame, sourceUrl: proof.topUrl, frameGeneration: mainGeneration, state: mainState };
  if (!mainState.verified || mainState.verify || mainState.login) return primary;

  // The room shell can contain verified chat even when the player sits in
  // the room's existing verified iframe. Supplement pixels/audio only: the
  // main room remains the source of chat and the action target never moves.
  const mainPlaying = Boolean(mainState.hasVideo && mainState.playing);
  const supplement = !writerMode && mainState.lines.length > 0 && !mainPlaying;
  if (!supplement && (mainPlaying || (writerMode && mainState.hasControls))) return primary;

  const re = blancRe(allowedIds);
  const candidatePlayer = url => re.test(url) && (!supplement ||
    /^https:\/\/live\.bilibili\.com\/blanc\/[1-9]\d{0,18}\/?(?:[?#]|$)/.test(url));
  const child = page.frames().find((f) => f !== mainFrame && !f.isDetached() && candidatePlayer(f.url()));
  if (!child) return primary;
  const childUrl = child.url();
  const childGeneration = frameGeneration(child);
  if (page.url() !== proof.topUrl || !candidatePlayer(childUrl)) return { ...primary, state: { verified: false } };
  // The URL is merely an allowlist for inspection. The document and its
  // parent both prove the same canonical room inside the sampling call.
  const state = await inspectFrame(child, {
    ...options, mode: supplement ? 'media-only' : options.mode, expectedUrl: childUrl,
  });
  const childBinding = { frame: child, sourceUrl: childUrl, frameGeneration: childGeneration };
  if (!supplement) {
    if (!state.verified || child.isDetached() || child.url() !== childUrl || frameGeneration(child) !== childGeneration) {
      return primary;
    }
    if (mainState.offline && !(state.hasVideo && state.playing) && state.offline) return primary;
    return { ...childBinding, state };
  }
  if (!state.verified || !state.hasVideo || !state.playing || state.verify || state.login ||
      child.isDetached() || child.url() !== childUrl || frameGeneration(child) !== childGeneration) return primary;
  return { ...primary, supplementalVideo: childBinding, state: {
    ...mainState, offline: false, hasVideo: true, playing: true, currentTime: state.currentTime,
    jpeg: state.jpeg, wav: state.wav, thumb: state.thumb,
  } };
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
    let lastPlaybackFrame = null;
    let stallCount = 0;
    let lastReloadAt = 0;
    let resolvedRoomId = '';
    let resolvedShortId = '';
    let busy = false;
    let previous = new Set();
    let boundRoom = ''; // Numeric route identity; the full URL remains pinned to each individual sample.
    let canWrite = false;
    let revision = -1;
    let offers = [];
    let sending = false;
    let scanning = false;
    let scanRequested = false;
    let audioEnabled = false; // A media command must opt this reader into capturing.
    let audioEpoch = 0;
    let observationEpoch = 0;
    let activeFrame = page.mainFrame();
    let activeMediaFrame = null;
    let activeProof = null;
    let hasLocalPreview = false;
    let pageGeneration = 0;
    const frameGenerations = new WeakMap();
    const frameGeneration = frame => frameGenerations.get(frame) || 0;
    const frameCurrent = binding => !binding.frame.isDetached() &&
      binding.frame.url() === binding.sourceUrl && frameGeneration(binding.frame) === binding.frameGeneration;
    const matchesProvedRoom = (pid) => {
      if (!pid) return false;
      return pid === target ||
        (Boolean(resolvedRoomId) && pid === resolvedRoomId) ||
        (Boolean(resolvedShortId) && pid === resolvedShortId);
    };
    const sameRoom = () => matchesProvedRoom(roomPathId(page.url()));
    createInterface({input:process.stdin}).on('line', async raw => {
      let cmd;
      try { cmd = JSON.parse(raw); } catch { return; }
      if (cmd.kind === 'media') {
        if (!Number.isSafeInteger(cmd.audioEpoch) || cmd.audioEpoch < 0) return;
        audioEpoch = cmd.audioEpoch;
        if (Number.isSafeInteger(cmd.observationEpoch) && cmd.observationEpoch > observationEpoch) {
          observationEpoch = cmd.observationEpoch;
          canWrite = false;
        }
        audioEnabled = !isWriter && cmd.audio === true;
        return;
      }
      if (cmd.kind === 'permissions') {
        revision = cmd.revision;
        scanRequested = cmd.scan === true;
        if (scanRequested) {
          offers = [];
          if (!busy && !sending && canWrite && typeof tick === 'function') void tick();
        }
        return;
      }
      const binding = activeProof;
      const active = () => !isWriter && !closed && canWrite && binding && activeProof === binding &&
        cmd.revision === revision && sameRoom() && !binding.frame.isDetached();
      if (!active() || sending || scanning) {
        emit({receipt:cmd.id, outcome:'blocked'});
        return;
      }
      sending = true;
      try {
        const checkRoom = () => proveFrame(binding.frame, binding.proof, binding.sourceUrl);
        if (!await checkRoom()) {
          unverified();
          emit({receipt:cmd.id, outcome:'blocked'});
        } else {
          const outcome = await deliver(binding.frame, cmd, active, offers, page, binding.proof);
          if (active() && !await checkRoom()) unverified();
          emit({receipt:cmd.id, outcome});
        }
      } finally { sending=false; }
    });
    page.on('framenavigated', frame => {
      frameGenerations.set(frame, frameGeneration(frame) + 1);
      if (frame === page.mainFrame() || frame === activeFrame || frame === activeMediaFrame) {
        pageGeneration++;
        activeFrame = page.mainFrame();
        activeMediaFrame = null;
        if (activeProof || boundRoom || hasLocalPreview) unverified('navigation_changed');
      }
    });
    page.on('framedetached', frame => {
      frameGenerations.set(frame, frameGeneration(frame) + 1);
      if (frame === activeFrame || frame === activeMediaFrame) {
        pageGeneration++;
        activeMediaFrame = null;
        unverified('navigation_changed');
      }
    });

    const emitWriter = (writerStatus, extra = {}) => {
      emit({
        writer: true,
        targetRoom: target,
        writerReady: writerStatus === 'ready' && !!activeProof,
        exactRoom: !!activeProof && sameRoom(),
        writerStatus,
        ...extra,
      });
    };

    function revokeProof() {
      canWrite = false;
      activeProof = null;
      revision = -1;
      scanRequested = false;
      offers = [];
    }
    function unverified(reason = 'document_unverified', preview = '') {
      revokeProof();
      previous.clear();
      hasLocalPreview = Boolean(preview);
      if (isWriter) emitWriter('verify', { exactRoom: false });
      else if (preview) emit({ observationEpoch, localPreview: { room: target, jpeg: preview } });
      else emit({ status: 'room_unverified', exactRoom: false, roomRejection: reason });
    }
    const tick = async () => {
      if (closed || busy || sending) return;
      busy = true;
      try {
        const url = page.url();
        const navigation = pageGeneration;
        canWrite = false;
        if (url.startsWith('https://passport.bilibili.com/')) {
          revokeProof();
          if (isWriter) emitWriter('login');
          else emit({ status: 'login' });
          return;
        }
        const pathId = roomPathId(url);
        if (!pathId) {
          unverified('route_unrecognized');
          return;
        }
        if (boundRoom && pathId !== boundRoom && pathId !== resolvedRoomId && pathId !== resolvedShortId) {
          unverified('room_mismatch');
          return;
        }

        const meta = await inspectFrame(page.mainFrame(), { mode: 'identity', expectedUrl: url });
        if (page.url() !== url || navigation !== pageGeneration) {
          unverified('navigation_changed');
          return;
        }

        let effectiveMeta = meta;
        let activityChild = null;
        if ((meta?.reason === 'metadata_missing' || !isRoomId(meta?.roomId)) && meta?.activityShell) {
          const topChallenge = await inspectFrame(page.mainFrame(), { mode: 'challenge-check', expectedUrl: url }).catch(() => ({}));
          if (page.url() !== url || navigation !== pageGeneration) {
            unverified('navigation_changed');
            return;
          }
          if (topChallenge?.verify || topChallenge?.login) {
            revokeProof();
            const st = topChallenge.verify ? 'verify' : 'login';
            if (isWriter) emitWriter(st, { loggedIn: false });
            else emit({ status: st, loggedIn: false });
            return;
          }
          const blancChild = page.frames().find(
            (f) => f !== page.mainFrame() && !f.isDetached() && Boolean(blancPathId(f.url())),
          );
          if (blancChild) {
            // Ensure an off-screen embedded /blanc/ player iframe is scrolled into view in headless Edge.
            await blancChild.frameElement().then(el => el.scrollIntoViewIfNeeded().catch(() => {})).catch(() => {});
            const childUrl = blancChild.url();
            const childPath = blancPathId(childUrl);
            const childMeta = await inspectFrame(blancChild, { mode: 'identity', expectedUrl: childUrl }).catch(() => null);
            if (page.url() !== url || navigation !== pageGeneration || blancChild.isDetached() || blancChild.url() !== childUrl) {
              unverified('navigation_changed');
              return;
            }
            if (childMeta && !childMeta.reason && isRoomId(childMeta.roomId)) {
              const childMatches = childPath === childMeta.roomId || (Boolean(childMeta.shortId) && childPath === childMeta.shortId);
              if (!childMatches) {
                unverified('room_mismatch');
                return;
              }
              effectiveMeta = childMeta;
              activityChild = blancChild;
            } else if (childMeta?.reason === 'metadata_missing') {
              const childChallenge = await inspectFrame(blancChild, { mode: 'challenge-check', expectedUrl: childUrl }).catch(() => ({}));
              if (childChallenge?.verify || childChallenge?.login) {
                revokeProof();
                const st = childChallenge.verify ? 'verify' : 'login';
                if (isWriter) emitWriter(st, { loggedIn: false });
                else emit({ status: st, loggedIn: false });
                return;
              }
            } else if (childMeta?.reason) {
              unverified(childMeta.reason);
              return;
            }
          }
        }

        if (effectiveMeta?.reason || !isRoomId(effectiveMeta?.roomId)) {
          const reason = effectiveMeta?.reason || 'metadata_missing';
          // A URL is not identity proof. Use only the requested or previously
          // proved numeric route for a separate, owner-only picture when
          // metadata is absent, never when evidence disagrees with that room.
          if (!isWriter && reason === 'metadata_missing' && sameRoom()) {
            const frame = page.mainFrame();
            const epoch = observationEpoch;
            const local = await inspectFrame(frame, { mode: 'local-preview', expectedUrl: url });
            if (closed || page.url() !== url || navigation !== pageGeneration ||
                frame.isDetached() || epoch !== observationEpoch) return;
            if (local?.verify || local?.login) {
              revokeProof();
              emit({ status: local.verify ? 'verify' : 'login', loggedIn: false });
              return;
            }
            unverified(reason, local.previewJpeg);
          } else unverified(reason);
          return;
        }
        const matchesMeta = (id) => id === effectiveMeta.roomId || (Boolean(effectiveMeta.shortId) && id === effectiveMeta.shortId);
        if (!matchesMeta(pathId) || !matchesMeta(target) ||
            (resolvedRoomId && effectiveMeta.roomId !== resolvedRoomId)) {
          unverified('room_mismatch');
          return;
        }
        const proof = { topUrl: url, roomId: effectiveMeta.roomId, target, activityShell: Boolean(activityChild) };
        // Identity preflight reads no live content. Pin the generation just
        // before collecting video, audio or text, including the iframe path.
        const sampleObservation = observationEpoch;
        const sampleEpoch = audioEpoch;
        const resolved = await resolveLiveState(
          page, audioEnabled, isWriter, [target, effectiveMeta.roomId, effectiveMeta.shortId],
          sampleEpoch, proof, frameGeneration, activityChild,
        );
        const { frame, sourceUrl, state, supplementalVideo } = resolved;
        const stillCurrent = () => !closed && page.url() === url && navigation === pageGeneration &&
          sampleObservation === observationEpoch && frameCurrent(resolved) &&
          (!supplementalVideo || frameCurrent(supplementalVideo));
        if (!stillCurrent()) return;
        const verified = state.verified && await proveFrame(frame, proof, sourceUrl) &&
          (!supplementalVideo || await proveFrame(supplementalVideo.frame, proof, supplementalVideo.sourceUrl));
        if (!stillCurrent()) return;
        if (!verified) {
          unverified();
          return;
        }
        resolvedRoomId = effectiveMeta.roomId;
        if (effectiveMeta.shortId) resolvedShortId = effectiveMeta.shortId;
        hasLocalPreview = false;
        activeFrame = frame;
        activeMediaFrame = supplementalVideo?.frame ?? null;
        activeProof = { frame, proof, sourceUrl };

        if (state.verify || state.login) {
          revokeProof();
          const st = state.verify ? 'verify' : 'login';
          if (isWriter) emitWriter(st, { loggedIn: false });
          else emit({ status: st, loggedIn: false });
          return;
        }
        const lines = state.lines.slice(-20).filter(x => !previous.has(chatKey(x)));
        if (isWriter) {
          if (state.offline) {
            previous.clear();
            emitWriter('offline', { loggedIn: state.loggedIn });
            return;
          }
          const readyNow = sameRoom() && (state.hasVideo || state.hasControls || state.lines.length);
          if (readyNow) {
            boundRoom = pathId;
            previous = new Set(state.lines.map(chatKey));
            emitWriter('ready', { lines, loggedIn: state.loggedIn, chatMaxLength: state.chatMaxLength,
              observationEpoch: sampleObservation });
          } else {
            emitWriter('opening', { loggedIn: state.loggedIn });
          }
          return;
        }

        if (state.hasVideo && state.playing) {
          const playbackFrame = supplementalVideo?.frame ?? frame;
          stallCount = lastPlaybackFrame === playbackFrame && lastTime >= 0 &&
            Math.abs(state.currentTime - lastTime) < 0.05 ? stallCount + 1 : 0;
          lastPlaybackFrame = playbackFrame;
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
          const out = { status, lines, exactRoom: sameRoom(), loggedIn: state.loggedIn,
            chatMaxLength: state.chatMaxLength, observationEpoch: sampleObservation };
          boundRoom = pathId;
          if (status === 'playing') {
            if (state.jpeg) {
              out.jpeg = state.jpeg;
              if (state.thumb) out.thumb = state.thumb;
            } else out.videoFrameUnavailable = true;
            if (supplementalVideo) out.readOnlyVideo = true;
          }
          if (status === 'playing' && audioEnabled && sampleEpoch === audioEpoch && state.wav) {
            out.wav = state.wav;
            out.audioEpoch = sampleEpoch;
          }
          if (stillCurrent() && sameRoom()) {
            if (status === 'playing') previous = new Set(state.lines.map(chatKey));
            canWrite = status === 'playing' && !supplementalVideo && sameRoom() && state.loggedIn === true;
            emit(out);
            if (scanRequested && canWrite && !sending) {
              scanning = true;
              scanRequested = false;
              const before = revision;
              try {
                offers = await scan(frame, () => before === revision && sameRoom() && !closed && !frame.isDetached(), page, proof);
                if (!await proveFrame(frame, proof, sourceUrl)) unverified();
                if (before === revision && activeProof) {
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
          lastPlaybackFrame = null;
          stallCount = 0;
          if (url !== page.url()) return;
          if (!state.offline && state.lines.length && sameRoom()) {
            boundRoom = pathId;
            previous = new Set(state.lines.map(chatKey));
            emit({ status: 'chat_only', lines, exactRoom: true, loggedIn: state.loggedIn,
              chatMaxLength: state.chatMaxLength, observationEpoch: sampleObservation });
          } else {
            previous.clear();
            emit({ status: state.offline ? 'offline' : 'waiting', loggedIn: state.loggedIn });
          }
        }
      } catch {
        if (!closed) {
          revokeProof();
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
