import { chromium } from 'playwright-core';
import { createInterface } from 'node:readline';
import { randomUUID } from 'node:crypto';
import { scan, deliver, lockPageAccount, samePageAccount } from './outputs.mjs';
import { walletValue } from './battery-balance.mjs';

const TICK_MS = 3000;
const CLOSE_TIMEOUT_MS = 3000;
const profileDir = process.argv[2];
const target = process.argv[3];
const isWriter = process.argv[4] === 'writer';

let launch = null;
let timer = null;
let closed = false;

const emit = (payload) => {
  process.stdout.write(`${JSON.stringify(payload)}\n`);
};

// A persistent context owns its browser. Neither a shutdown request nor an
// empty list of pages proves it exited; require the close operation and both
// Playwright notices before sending a clean-stop receipt to the parent.
async function closeBrowser() {
  if (!launch) return true;
  let timeout;
  const deadline = new Promise(resolve => {
    timeout = setTimeout(() => resolve(false), CLOSE_TIMEOUT_MS);
  });
  const close = launch.then(async ({ context, contextClosed }) => {
    const browser = context.browser();
    const disconnected = browser?.isConnected()
      ? new Promise(resolve => browser.once('disconnected', resolve))
      : Promise.resolve();
    await Promise.all([context.close(), contextClosed, disconnected]);
    return Boolean(browser);
  }).catch(() => false);
  try { return await Promise.race([close, deadline]); }
  finally { clearTimeout(timeout); }
}

const cleanup = async (code = 0) => {
  if (closed) return;
  closed = true;
  if (timer) clearInterval(timer);

  const confirmed = await closeBrowser();
  const status = confirmed ? 'closed' : 'cleanup_unknown';
  const message = isWriter
    ? { writer: true, writerReady: false, exactRoom: false, writerStatus: status }
    : { status };
  // Let the terminal JSON frame reach the pipe before ending the process.
  const flushDeadline = setTimeout(() => process.exit(1), 500);
  try {
    process.stdout.write(`${JSON.stringify(message)}\n`, error => {
      clearTimeout(flushDeadline);
      process.exit(error || !confirmed ? 1 : code);
    });
  } catch {
    clearTimeout(flushDeadline);
    process.exit(1);
  }
};

process.stdin.resume();
process.stdin.on('end', () => cleanup(0));
process.stdin.on('close', () => cleanup(0));
process.on('SIGINT', () => cleanup(0));
process.on('SIGTERM', () => cleanup(0));
const failReader = () => {
  if (closed) return;
  if (isWriter) emit({ writer: true, writerReady: false, exactRoom: false, writerStatus: 'error' });
  else emit({ status: 'error' });
  return cleanup(1);
};
process.on('uncaughtException', failReader);
process.on('unhandledRejection', failReader);

if (!profileDir || !target || (target !== 'login' && !/^\d+$/.test(target))) {
  emit({ status: 'error' });
  process.exit(1);
}

const isLogin = target === 'login';
const roomPathId = (url) => /^https:\/\/live\.bilibili\.com\/([1-9]\d{0,18})\/?(?:[?#]|$)/.exec(url)?.[1] || '';
const blancPathId = (url) => /^https:\/\/live\.bilibili\.com\/blanc\/([1-9]\d{0,18})\/?(?:[?#]|$)/.exec(url)?.[1] || '';
const chatKey = row => typeof row === 'string' ? 'line:' + row : 'own:' + row.line;
const isRoomId = value => /^[1-9]\d{0,18}$/.test(value ?? '');
// Capture and authority are evaluated in the actual document, not inferred
// from a matching URL or an earlier asynchronous metadata lookup.
const inspectFrame = (frame, options) => frame.evaluate(async ({ mode, captureAudio, writerMode, audioEpoch, proof, expectedUrl, walletDeadline, accountBinding }) => {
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
    const view = el.ownerDocument?.defaultView;
    return rect.width > 1 && rect.height > 1 && rect.right > 0 && rect.bottom > 0 &&
      rect.left < (view?.innerWidth ?? innerWidth) && rect.top < (view?.innerHeight ?? innerHeight) &&
      el.checkVisibility({ opacityProperty: true, visibilityProperty: true });
  };
  const visible = (selector, doc = document) => [...doc.querySelectorAll(selector)].some(onScreen);
  const checkChallenges = () => {
    const docs = window === window.top ? [document] : [document, window.top.document];
    return {
      verify: docs.some(d => visible('.geetest_panel, .geetest_popup_box, .geetest_captcha, .geetest_boxShow, .geetest_popup_ghost, [class*="bili-verify"], .bili-captcha, iframe[src*="captcha"], iframe[src*="geetest"]', d)),
      login: docs.some(d => visible('.login-panel-popover, .passport-login-container, .bili-mini-login-wrapper, .bili-mini-content-wp, [class*="login-modal"], iframe[src*="passport.bilibili.com"]', d)),
    };
  };
  // Only a visible, canonical account-profile control counts as positive proof.
  // Account identifiers are compared inside the page; no identifier leaves it.
  function accountProof() {
    const docs = [document];
    if (window !== window.top) {
      try { docs.push(window.top.document); } catch { return {}; }
    }
    const blocked = '.visitor-hint, .unlogin-popover, [role="dialog"], .bl-dialog, .pay-panel, .recharge-panel';
    if (docs.some(doc => visible(blocked, doc))) return {};
    const areas = '#chat-control-panel-vm textarea, .chat-control-panel textarea, .chat-input-ctnr textarea, .chat-input-container textarea, .chat-input-panel textarea';
    const edits = [...document.querySelectorAll(areas)].filter(onScreen);
    if (edits.length !== 1) return {};
    const editor = edits[0];
    if (editor.disabled || editor.readOnly || editor.matches(':disabled,[disabled],[readonly]') ||
        editor.closest('[inert],[aria-disabled="true"],[aria-readonly="true"]')) return {};
    const ids = new Set();
    for (const doc of docs) {
      for (const a of doc.querySelectorAll('header a.header-entry-avatar[href], .bili-header a.header-entry-avatar[href], #bili-header-container a.header-entry-avatar[href]')) {
        if (!onScreen(a)) continue;
        try {
          const u = new URL(a.href);
          const id = /^\/([1-9]\d*)\/?$/.exec(u.pathname)?.[1];
          if (u.origin === 'https://space.bilibili.com' && id && !u.username && !u.password) ids.add(id);
        } catch { /* Not an account proof. */ }
      }
    }
    return { editor, ownId: ids.size === 1 ? [...ids][0] : '' };
  }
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
  if (accountBinding && !accountBinding.matches()) {
    return mode === 'wallet' ? undefined : { verified: true, accountChanged: true };
  }
  const { verify, login } = checkChallenges();
  if (verify || login) return localOnly ? { verify, login, previewJpeg: '' } : { verified: true, verify, login, lines: [] };
  if (mode === 'wallet') {
    if (writerMode || !Number.isSafeInteger(walletDeadline) || Date.now() >= walletDeadline) return undefined;
    const {editor, ownId: account = ''} = accountProof();
    return editor && account && (!accountBinding || accountBinding.matches(account))
      ? await readWalletTexts(account) : undefined;
  }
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
  let audioOverflowSamples = 0;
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
          tap = { ctx, source, proc, gain, ring, writePos: 0, unread: 0, overflow: 0, rate: RATE, cap: CAP,
                  enabled: true, epoch: audioEpoch, url: expectedUrl, proof };
          proc.onaudioprocess = (ev) => {
            if (!tap.enabled || !matchingContext(tap.proof, tap.url)) {
              tap.unread = tap.overflow = 0;
              return;
            }
            const input = ev.inputBuffer.getChannelData(0);
            const sr = ctx.sampleRate;
            const len = sr === RATE ? input.length : Math.floor((input.length * RATE) / sr);
            tap.overflow += Math.max(0, tap.unread + len - CAP);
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
          tap.unread = tap.overflow = 0;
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
          audioOverflowSamples = tap.overflow; // Delta for this drain, not a cumulative total.
          tap.unread = tap.overflow = 0;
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
      if (tap) { tap.unread = tap.overflow = 0; tap.enabled = false; }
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

  if (mediaOnly) return { verified: true, hasVideo, playing, currentTime: video.currentTime, jpeg, wav, audioOverflowSamples, thumb };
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

  const { editor: chatTa, ownId = '' } = accountProof();
  if (accountBinding && !accountBinding.matches(ownId || undefined)) {
    return { verified: true, accountChanged: true };
  }
  const chatMaxLength = chatTa && Number.isFinite(chatTa.maxLength) && chatTa.maxLength > 0 ? chatTa.maxLength : 0;
  const hasControls = writerMode
    ? visible('#chat-control-panel-vm textarea, .chat-control-panel textarea, .chat-input-ctnr textarea, .chat-input-container textarea, .chat-input-panel textarea, #gift-control-vm .gift-item, .gift-control-panel .gift-item, .gift-panel .gift-item, .gift-list .gift-item')
    : false;
  const loggedIn = Boolean(!login && !verify && chatTa && ownId);
  // Require both an explicit wallet row and a battery balance role or label.
  // Generic .battery/.gold-seed badges also denote gift prices, even in a footer.
  async function readWalletTexts(ownId) {
    const paintDeadline = performance.now() + Math.min(220, walletDeadline - Date.now());
    const blocked = '.gift-item, .gift-list, .gift-card, .gift-detail, .gift-popover, .gift-price, [data-role="gift-price"], .gift-count, .gift-num, .gift-quantity, .gift-amount, .quantity-selector, .num-selector, .preset, .gift-preset, .recharge, .recharge-btn, .charge-btn, .pay-panel, .recharge-panel, .bl-dialog, [role="dialog"], [role="button"], [aria-modal="true"], dialog[open], button, a, input, select, [hidden], [aria-hidden="true"], [inert]';
    const wallet = '.gift-wallet, .gift-panel-wallet, .wallet-bar, .wallet-info, .wallet-balance, .battery-balance-row, [data-role="wallet-balance"], [data-role="gift-wallet"]';
    const role = '.battery-balance, .wallet-battery, [data-role="battery-balance"]';
    const values = role + ', .gold-seed, .battery, .balance, .balance-value, span, strong, b, output';
    const labelText = /^(?:电池余额|可用电池|我的电池|电池)\s*[:：]?$/u;
    const inlineLabel = /^(?:电池余额|可用电池|我的电池)(?=\s|[:：]|\d|[-—–]|$)/u;

    // For each rendered text fragment, points must hit its own DOM layer
    // (not an overlay) and map through visible, unscaled ancestor frames.
    // Insufficient geometry, clipping or iframe access means "unknown".
    function ownedAt(el, x, y) {
      for (let depth = 0; depth < 5; depth++) {
        const doc = el.ownerDocument, view = doc?.defaultView;
        if (!view || !onScreen(el) || el.closest(blocked) ||
            x < 0 || y < 0 || x >= view.innerWidth || y >= view.innerHeight) return false;
        const hit = doc.elementFromPoint(x, y);
        if (!hit || (hit !== el && !el.contains(hit)) || hit.closest(blocked)) return false;
        if (view === view.top) return true;
        const frame = view.frameElement;
        if (!frame || frame.tagName !== 'IFRAME' ||
            frame.clientWidth !== view.innerWidth || frame.clientHeight !== view.innerHeight) return false;
        const bounds = frame.getBoundingClientRect();
        if (Math.abs(bounds.width - frame.offsetWidth) > 1 ||
            Math.abs(bounds.height - frame.offsetHeight) > 1) return false;
        x += bounds.left + frame.clientLeft;
        y += bounds.top + frame.clientTop;
        el = frame;
      }
      return false;
    }

    function rectVisible(el, rect) {
      if (rect.width <= 0 || rect.height <= 0) return false;
      return [[.5, .5], [.1, .1], [.9, .1], [.1, .9], [.9, .9]].every(([u, v]) =>
        ownedAt(el, rect.left + rect.width * u, rect.top + rect.height * v));
    }

    // Chromium tracks paint visibility, not just hit testing. A visual cover
    // with pointer-events:none is invisible to elementFromPoint(). No v1
    // fallback is allowed. Targets and their geometry are temporary; no text
    // is read before the observer returns, and it always disconnects.
    function verifyPaint(targets) {
      const remaining = paintDeadline - performance.now();
      if (typeof window.IntersectionObserver !== 'function' || !targets.size ||
          targets.size > 64 || remaining <= 0) return null;
      return new Promise(resolve => {
        const proofs = new Map();
        let observer, deadline, done = false;
        const finish = value => {
          if (done) return;
          done = true;
          clearTimeout(deadline);
          observer?.disconnect();
          resolve(value);
        };
        try {
          observer = new window.IntersectionObserver(entries => {
            if (performance.now() > paintDeadline) { finish(null); return; }
            for (const e of entries) if (targets.has(e.target)) {
              proofs.set(e.target, e.isVisible === true && e.isIntersecting && e.intersectionRatio === 1
                ? e.boundingClientRect : null);
            }
            if (proofs.size === targets.size) finish(proofs);
          }, { trackVisibility: true, delay: 100, threshold: 1 });
          deadline = setTimeout(() => finish(null), remaining);
          for (const el of targets) observer.observe(el);
        } catch { finish(null); }
      });
    }

    function textElements(el) {
      const family = [el];
      let inspected = 0;
      for (let i = 0; i < family.length; i++) {
        for (const node of family[i].childNodes) {
          if (++inspected > 24) return null;
          if (node.nodeType === 1 && !node.matches('svg, img')) family.push(node);
        }
      }
      return family;
    }

    function visibleText(el, proofs) {
      if (!el || !onScreen(el) || el.closest(blocked) || el.querySelector(blocked)) return null;
      const family = textElements(el);
      if (!family) return null;
      const range = el.ownerDocument.createRange();
      // Conservative: only an ordinary opaque text/fill colour can qualify.
      // CSS may leave the box visible (including with opaque text colour and
      // a transparent -webkit-text-fill-color) while painting no glyphs.
      const opaqueColor = value => /^rgb\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*\)$/u.test(value);
      for (const parent of family) {
        const was = proofs.get(parent), rect = parent.getBoundingClientRect();
        if (!was || parent.closest(blocked) ||
            ['left', 'top', 'width', 'height'].some(k => rect[k] !== was[k]) ||
            !rectVisible(parent, rect)) return null;
        for (const node of parent.childNodes) {
          if (node.nodeType !== 3) continue;
          range.selectNodeContents(node);
          // A nonblank zero-size text node (e.g. font-size:0 inside a
          // visible balance box) can survive innerText. Treat it as unknown.
          const rects = [...range.getClientRects()];
          if (!rects.length || rects.some(r => r.width <= 0 || r.height <= 0)) {
            if (/\S/u.test(node.nodeValue || '')) return null;
            continue;
          }
          const style = parent.ownerDocument.defaultView.getComputedStyle(parent);
          const fill = style.getPropertyValue('-webkit-text-fill-color');
          if (!opaqueColor(style.color) || !opaqueColor(fill) ||
              rects.length > 4 || rects.some(r => !rectVisible(parent, r))) return null;
        }
      }
      const rendered = el.innerText;
      return typeof rendered !== 'string' ? null
        : rendered.length > 80 ? rendered.slice(0, 81) : rendered.trim();
    }

    try {
      const panelSelector = '#gift-control-vm, .gift-control-panel';
      const panels = document.querySelectorAll(panelSelector);
      if (panels.length > 4) return undefined;
      const targets = new Set();
      const candidates = new Map();
      const inspectLater = el => {
        if (!el || !onScreen(el) || el.closest(blocked) || el.querySelector(blocked)) return false;
        const family = textElements(el);
        if (!family) return false;
        for (const node of family) targets.add(node);
        return true;
      };
      for (const panel of panels) {
        if (!onScreen(panel) || panel.closest(blocked)) continue;
        const rows = panel.querySelectorAll(wallet);
        if (rows.length > 12) return undefined;
        for (const row of rows) {
          if (!onScreen(row) || row.closest(blocked)) continue;
          const nodes = row.querySelectorAll(values);
          if (nodes.length > 32) return undefined;
          for (const el of [row, ...nodes]) {
            if (candidates.has(el) || el.closest(wallet) !== row || !inspectLater(el)) continue;
            const sibling = el !== row ? el.previousElementSibling : null;
            candidates.set(el, { panel, row,
              label: sibling?.closest(wallet) === row && inspectLater(sibling) ? sibling : null });
            if (targets.size > 64) return undefined;
          }
        }
      }
      const proofs = await verifyPaint(targets);
      if (!proofs || Date.now() >= walletDeadline || performance.now() > paintDeadline ||
          !matchingContext(proof, expectedUrl) ||
          Object.values(checkChallenges()).some(Boolean) || accountProof().ownId !== ownId) return undefined;
      const texts = [];
      for (const [el, { panel, row, label }] of candidates) {
        if (!panel.matches(panelSelector) || !panel.contains(row) || el.closest(wallet) !== row) continue;
        const text = visibleText(el, proofs);
        if (text === null || labelText.test(text)) continue;
        const labelled = label && label === el.previousElementSibling && label.closest(wallet) === row &&
          labelText.test(visibleText(label, proofs) ?? '');
        if (!el.matches(role) && !inlineLabel.test(text) && !labelled) continue;
        // A loading placeholder in a proved value is ambiguity, not license
        // to publish another number from a different wallet display.
        if (texts.length >= 12) return undefined;
        texts.push(text);
      }
      return texts;
    } catch { return undefined; }
  }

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
    offline, hasControls, lines, wav, audioOverflowSamples, thumb, jpeg,
    hasVideo,
    playing: !!video && !video.paused && !video.ended && video.readyState >= 2,
    currentTime: video ? video.currentTime : 0,
  };
}, options);

const proveFrame = (frame, proof, expectedUrl) =>
  inspectFrame(frame, { mode: 'check', proof, expectedUrl }).catch(() => false);

// A stuck or heavily throttled renderer must not block verified chat/media
// waiting for a balance. Allow only one outstanding read; its own elapsed
// time guard prevents stale text reads if the browser eventually resumes.
let walletInFlight = false;
async function pageBatteryBalance(frame, proof, expectedUrl, accountBinding) {
  if (isWriter || walletInFlight) return null;
  walletInFlight = true;
  const walletDeadline = Date.now() + 300;
  const observation = Promise.resolve().then(() =>
    inspectFrame(frame, { mode: 'wallet', proof, expectedUrl, walletDeadline, accountBinding }),
  ).catch(() => undefined).finally(() => { walletInFlight = false; });
  let deadline;
  try {
    const result = await Promise.race([observation, new Promise(resolve => {
      deadline = setTimeout(() => resolve(undefined), 300);
    })]);
    return walletValue(result);
  } finally { clearTimeout(deadline); }
}

const MAX_BLANC_FRAMES = 8;

// A frame URL only qualifies it for metadata inspection. Do not collect or
// scroll any candidate until exactly one document proves all three route IDs.
async function selectBlancFrame(page, proof, frameGeneration, activity = false) {
  const main = page.mainFrame(), topPath = roomPathId(proof.topUrl);
  const candidates = () => {
    const result = [];
    for (const frame of page.frames()) {
      if (frame !== main && !frame.isDetached() && blancPathId(frame.url())) {
        result.push(frame);
        if (result.length > MAX_BLANC_FRAMES) break; // One sentinel detects an unexamined candidate.
      }
    }
    return result;
  };
  const list = candidates();
  // An unexamined ninth candidate could also match: do not guess.
  if (list.length > MAX_BLANC_FRAMES) return { reason: 'document_unverified' };
  const snapshots = list.map(frame => ({ frame, url: frame.url(), gen: frameGeneration(frame) }));
  const current = () => {
    if (page.url() !== proof.topUrl) return false;
    const live = candidates();
    return live.length === snapshots.length && snapshots.every(({frame, url, gen}) =>
      live.includes(frame) && frame.url() === url && frameGeneration(frame) === gen);
  };
  const found = [];
  let reason = 'metadata_missing', challenge = '';
  for (const { frame, url } of snapshots) {
    if (!current()) return { reason: 'navigation_changed' };
    const childPath = blancPathId(url);
    const meta = await inspectFrame(frame, { mode: 'identity', expectedUrl: url }).catch(() => null);
    if (!current() || meta?.reason === 'navigation_changed') return { reason: 'navigation_changed' };
    if (!meta) return { reason: 'document_unverified' };
    if (meta.reason || !isRoomId(meta.roomId)) {
      if (meta.reason === 'metadata_conflict') reason = 'metadata_conflict';
      if (activity && meta.reason === 'metadata_missing' &&
          (childPath === topPath || childPath === proof.target || childPath === proof.roomId)) {
        const gates = await inspectFrame(frame, { mode: 'challenge-check', expectedUrl: url }).catch(() => null);
        if (!gates) return { reason: 'document_unverified' };
        if (gates.verify) challenge = 'verify';
        else if (gates.login && !challenge) challenge = 'login';
      }
      continue;
    }
    const matches = id => Boolean(id) && (id === meta.roomId || id === meta.shortId);
    if (matches(topPath) && matches(proof.target) && matches(childPath) &&
        (!proof.roomId || meta.roomId === proof.roomId)) found.push({frame, url, meta, current});
    else if (reason !== 'metadata_conflict') reason = 'room_mismatch';
  }
  if (!current()) return { reason: 'navigation_changed' };
  if (challenge) return { challenge };
  if (found.length !== 1) return { reason: found.length ? 'metadata_conflict' : reason };
  return found[0];
}

async function revealActivityFrame(frame) {
  let handle;
  try {
    handle = await frame.frameElement();
    await handle.scrollIntoViewIfNeeded({ timeout: 650 });
  } catch { /* Scrolling is optional; room proof is not. */ }
  finally { if (handle) await handle.dispose().catch(() => {}); }
}

const resolveLiveState = async (
  page, captureAudio, writerMode, audioEpoch, proof, frameGeneration, activityChild, account,
) => {
  const options = { mode: 'sample', captureAudio, writerMode, audioEpoch, proof };
  const bindingFor = frame => frame === account?.frame ? account.handle : null;
  if (proof.activityShell && activityChild) {
    const { frame, url: sourceUrl, current: candidateCurrent } = activityChild;
    const generation = frameGeneration(frame);
    const state = await inspectFrame(frame, { ...options, expectedUrl: sourceUrl, accountBinding: bindingFor(frame) });
    return { frame, sourceUrl, frameGeneration: generation, candidateCurrent, state };
  }
  const mainFrame = page.mainFrame();
  const mainGeneration = frameGeneration(mainFrame);
  const mainState = await inspectFrame(mainFrame, { ...options, expectedUrl: proof.topUrl, accountBinding: bindingFor(mainFrame) });
  const primary = { frame: mainFrame, sourceUrl: proof.topUrl, frameGeneration: mainGeneration, state: mainState };
  if (!mainState.verified || mainState.verify || mainState.login || mainState.accountChanged) return primary;

  // The room shell can contain verified chat even when the player sits in
  // the room's existing verified iframe. Supplement pixels/audio only: the
  // main room remains the source of chat and the action target never moves.
  const mainPlaying = Boolean(mainState.hasVideo && mainState.playing);
  const supplement = !writerMode && mainState.lines.length > 0 && !mainPlaying;
  if (!supplement && (mainPlaying || (writerMode && mainState.hasControls))) return primary;

  const picked = await selectBlancFrame(page, proof, frameGeneration);
  if (!picked.frame) return primary;
  const { frame: child, url: childUrl, current: candidateCurrent } = picked;
  const childGeneration = frameGeneration(child);
  // The URL is merely an allowlist for inspection. The document and its
  // parent both prove the same canonical room inside the sampling call.
  const state = await inspectFrame(child, {
    ...options, mode: supplement ? 'media-only' : options.mode, expectedUrl: childUrl, accountBinding: bindingFor(child),
  });
  const childBinding = { frame: child, sourceUrl: childUrl, frameGeneration: childGeneration };
  if (!supplement) {
    if (!state.verified || !candidateCurrent()) {
      return primary;
    }
    if (mainState.offline && !(state.hasVideo && state.playing) && state.offline) return primary;
    return { ...childBinding, candidateCurrent, state };
  }
  if (!state.verified || !state.hasVideo || !state.playing || state.verify || state.login ||
      !candidateCurrent()) return primary;
  return { ...primary, supplementalVideo: childBinding, candidateCurrent, state: {
    ...mainState, offline: false, hasVideo: true, playing: true, currentTime: state.currentTime,
    jpeg: state.jpeg, wav: state.wav, audioOverflowSamples: state.audioOverflowSamples, thumb: state.thumb,
  } };
};

async function run() {
  launch = Promise.resolve().then(() => chromium.launchPersistentContext(profileDir, {
    channel: 'msedge',
    chromiumSandbox: true,
    headless: !isLogin,
    viewport: isLogin ? null : { width: 1280, height: 720 },
    args: isLogin
      ? ['--no-first-run', '--no-default-browser-check']
      : ['--mute-audio', '--autoplay-policy=no-user-gesture-required', '--no-first-run'],
  })).then(context => {
    const contextClosed = new Promise(resolve => {
      context.once('close', () => {
        resolve();
        void cleanup(0);
      });
    });
    return { context, contextClosed };
  });

  const { context } = await launch;
  if (closed) return; // EOF or stop during startup must not begin navigation.
  const page = context.pages()[0] ?? (await context.newPage());
  if (closed) return;
  page.setDefaultTimeout(15000);
  page.setDefaultNavigationTimeout(20000);
  page.on('close', () => {
    if (context.pages().length === 0) cleanup(0);
  });

  if (isWriter) emit({ writer: true, writerReady: false, exactRoom: false, writerStatus: 'opening' });
  else emit({ status: 'opening' });

  if (isLogin) {
    await page.goto('https://passport.bilibili.com/login', { waitUntil: 'domcontentloaded' });
    if (closed) return;
    emit({ status: 'login' });
    timer = setInterval(() => {
      if (!closed) emit({ status: 'login' });
    }, TICK_MS);
  } else {
    await page.goto(`https://live.bilibili.com/${target}`, { waitUntil: 'domcontentloaded' });
    if (closed) return;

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
    let scanGeneration = 0, completedScan = null;
    let audioEnabled = false; // A media command must opt this reader into capturing.
    let audioEpoch = 0;
    let observationEpoch = 0;
    let activeFrame = page.mainFrame();
    let activeMediaFrame = null;
    let activeProof = null;
    // Deliberately independent of per-tick proof and output permissions.
    // Once lost, no command or same-room tick may bind a different account.
    let account = null, accountRevoked = false;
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
          invalidateScan();
          offers = [];
        }
        audioEnabled = !isWriter && cmd.audio === true;
        return;
      }
      if (cmd.kind === 'permissions') {
        if (accountRevoked) return;
        invalidateScan();
        revision = cmd.revision;
        scanRequested = cmd.scan === true;
        if (scanRequested) {
          offers = [];
          if (!busy && !sending && canWrite && typeof tick === 'function') void tick();
        }
        return;
      }
      const binding = activeProof, locked = account;
      const active = () => !isWriter && !closed && canWrite && !accountRevoked && locked && account === locked &&
        binding && activeProof === binding && cmd.revision === revision && sameRoom() && !binding.frame.isDetached();
      if (!active() || sending || scanning) {
        emit({receipt:cmd.id, outcome:'blocked'});
        return;
      }
      sending = true;
      try {
        const checkRoom = async () => binding.current() &&
          await proveFrame(binding.frame, binding.proof, binding.sourceUrl) && binding.current();
        if (!await verifyAccount(binding.frame) || !active()) {
          emit({receipt:cmd.id, outcome:'blocked'});
          return;
        }
        if (!await checkRoom()) {
          if (!accountRevoked) unverified();
          emit({receipt:cmd.id, outcome:'blocked'});
          return;
        }
        let outcome = await deliver(binding.frame, cmd, active, offers, page, binding.proof, locked.handle, accountChanged);
        const sameAccount = await verifyAccount(binding.frame);
        const roomOk = sameAccount && await checkRoom();
        if (sameAccount && !roomOk && !accountRevoked) unverified();
        // A definite refusal before clicking stays blocked, even if a guard
        // revoked the room proof. A possible click is never made retryable.
        if (outcome !== 'blocked' && (!roomOk || !active())) outcome = 'unknown';
        emit({receipt:cmd.id, outcome});
      } finally { sending=false; }
    });
    page.on('framenavigated', frame => {
      if (closed) return;
      frameGenerations.set(frame, frameGeneration(frame) + 1);
      if (frame === page.mainFrame() || frame === activeFrame || frame === activeMediaFrame) {
        pageGeneration++;
        activeFrame = page.mainFrame();
        activeMediaFrame = null;
        if (activeProof || boundRoom || hasLocalPreview) unverified('navigation_changed');
      }
    });
    page.on('framedetached', frame => {
      if (closed) return;
      frameGenerations.set(frame, frameGeneration(frame) + 1);
      if (frame === account?.frame) accountChanged();
      if (frame === activeFrame || frame === activeMediaFrame) {
        pageGeneration++;
        activeMediaFrame = null;
        if (!accountRevoked) unverified('navigation_changed');
      }
    });

    const roomFields = () => ({ resolvedRoomId, ...(resolvedShortId ? {resolvedShortId} : {}) });

    // Media/chat remain prompt even if the independent wallet renderer freezes.
    // Its one-shot answer can fill only this exact already-published sighting,
    // never a newer poll or a different room/reader epoch.
    function emitPageObservation(out, frame, proof, sourceUrl, stillCurrent) {
      if (!stillCurrent() || !sameRoom()) return;
      const eligible = !isWriter && out.loggedIn === true && out.exactRoom === true &&
        (out.status === 'playing' || out.status === 'chat_only');
      if (!eligible) { emit(out); return; }
      out.batteryBalance = null;
      if (walletInFlight) { emit(out); return; }
      const boundProof = activeProof;
      const readId = randomUUID();
      const { observationEpoch, resolvedRoomId, resolvedShortId = '' } = out;
      emit({ ...out, walletReadId: readId });
      void pageBatteryBalance(frame, proof, sourceUrl, account?.handle).then(batteryBalance => {
        if (batteryBalance === null || accountRevoked || activeProof !== boundProof || !stillCurrent() || !sameRoom()) return;
        emit({ kind: 'wallet_sighting', readId, observationEpoch, resolvedRoomId, resolvedShortId, batteryBalance });
      });
    }
    const emitWriter = (writerStatus, extra = {}) => {
      emit({
        writer: true,
        targetRoom: target,
        writerReady: writerStatus === 'ready' && !!activeProof,
        exactRoom: !!activeProof && sameRoom(),
        writerStatus,
        ...(activeProof && sameRoom() ? roomFields() : {}),
        ...extra,
      });
    };

    function revokeProof() {
      invalidateScan();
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
    function accountChanged() {
      if (accountRevoked || closed) return;
      accountRevoked = true;
      unverified('account_changed');
    }
    async function verifyAccount(frame) {
      if (accountRevoked || closed || !account) return false;
      const ok = frame === account.frame && !frame.isDetached() && await samePageAccount(frame, account.handle);
      if (!ok) accountChanged();
      return ok && !accountRevoked && !closed;
    }
    // Scanning can hover 24 tiles for several seconds. It owns only the mouse,
    // never the sampling lock. Re-attest and publish on a fresh writable tick.
    function invalidateScan() {
      scanGeneration++;
      completedScan = null;
    }
    async function progressScan(frame, proof, sourceUrl, stillCurrent) {
      if (!canWrite || accountRevoked || !account || closed || sending) return;
      if (completedScan) {
        const ready = completedScan;
        completedScan = null;
        if (ready.current() && await verifyAccount(frame) && ready.current() && !sending) {
          offers = ready.items;
          emit({menu: offers.map(({ name, unit, supportsQty }) => ({name, unit, singleOnly: supportsQty === false})), revision});
        }
      }
      if (!canWrite || accountRevoked || !stillCurrent() || !scanRequested || scanning || sending) return;
      scanning = true;
      scanRequested = false;
      const token = scanGeneration, before = revision, locked = account;
      const current = () => !closed && !accountRevoked && account === locked && token === scanGeneration &&
        before === revision && activeProof?.frame === frame && activeProof.sourceUrl === sourceUrl && sameRoom() && stillCurrent();
      void (async () => {
        if (!await verifyAccount(frame) || !current()) return;
        const items = await scan(frame, current, page, proof, locked.handle, accountChanged).catch(() => []);
        if (!current()) return;
        const proved = await proveFrame(frame, proof, sourceUrl);
        if (!await verifyAccount(frame) || !current()) return;
        if (!proved) { unverified(); return; }
        completedScan = { items, current };
      })().catch(() => {
        if (current()) unverified();
      }).finally(() => {
        scanning = false;
        if (!closed && !busy && !sending && (scanRequested || completedScan)) void tick();
      });
    }
    const tick = async () => {
      if (closed || busy || sending) return;
      busy = true;
      try {
        const url = page.url();
        const navigation = pageGeneration;
        canWrite = false;
        if (account && !accountRevoked && !await verifyAccount(account.frame)) return;
        if (closed || url !== page.url() || navigation !== pageGeneration) return;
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
        if (meta?.reason === 'metadata_missing' && meta.activityShell) {
          const topChallenge = await inspectFrame(page.mainFrame(), { mode: 'challenge-check', expectedUrl: url });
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
          const picked = await selectBlancFrame(page, { topUrl: url, target, roomId: resolvedRoomId }, frameGeneration, true);
          if (page.url() !== url || navigation !== pageGeneration) {
            unverified('navigation_changed');
            return;
          }
          if (picked.challenge) {
            revokeProof();
            if (isWriter) emitWriter(picked.challenge, { loggedIn: false });
            else emit({ status: picked.challenge, loggedIn: false });
            return;
          }
          if (picked.frame) {
            await revealActivityFrame(picked.frame);
            if (!picked.current() || navigation !== pageGeneration) {
              unverified('navigation_changed');
              return;
            }
            effectiveMeta = picked.meta;
            activityChild = picked;
          } else if (picked.reason !== 'metadata_missing') {
            unverified(picked.reason);
            return;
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
          page, audioEnabled, isWriter, sampleEpoch, proof, frameGeneration, activityChild, accountRevoked ? null : account,
        );
        const { frame, sourceUrl, state, supplementalVideo } = resolved;
        const stillCurrent = () => !closed && page.url() === url && navigation === pageGeneration &&
          sampleObservation === observationEpoch && frameCurrent(resolved) &&
          (!resolved.candidateCurrent || resolved.candidateCurrent()) &&
          (!supplementalVideo || frameCurrent(supplementalVideo));
        if (!stillCurrent()) return;
        if (state.accountChanged) { accountChanged(); return; }
        const verified = state.verified && await proveFrame(frame, proof, sourceUrl) &&
          (!supplementalVideo || await proveFrame(supplementalVideo.frame, proof, supplementalVideo.sourceUrl));
        if (!stillCurrent()) return;
        if (!verified) {
          unverified();
          return;
        }
        if (account && !accountRevoked && !await verifyAccount(frame)) return;
        if (!stillCurrent()) return;
        resolvedRoomId = effectiveMeta.roomId;
        resolvedShortId = effectiveMeta.shortId || '';
        hasLocalPreview = false;
        activeFrame = frame;
        activeMediaFrame = supplementalVideo?.frame ?? null;
        activeProof = { frame, proof, sourceUrl, current: stillCurrent };

        if (state.verify || state.login) {
          revokeProof();
          const st = state.verify ? 'verify' : 'login';
          if (isWriter) emitWriter(st, { loggedIn: false });
          else emit({ status: st, loggedIn: false });
          return;
        }
        const sourceLines = accountRevoked ? state.lines.map(row => typeof row === 'string' ? row : row.line) : state.lines;
        const lines = sourceLines.slice(-20).filter(x => !previous.has(chatKey(x)));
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
            emit({ status: 'stalled', loggedIn: state.loggedIn && !accountRevoked });
            await page.reload({ waitUntil: 'domcontentloaded' }).catch(() => {});
            return;
          }
          const status = stallCount >= 2 ? 'stalled' : 'playing';
          const writable = status === 'playing' && !supplementalVideo && sameRoom() && state.loggedIn === true && !accountRevoked;
          if (writable && !account) {
            const handle = await lockPageAccount(frame, proof, sourceUrl).catch(() => null);
            if (!stillCurrent()) {
              if (handle) await handle.dispose().catch(() => {});
              return;
            }
            if (handle) account = { frame, handle };
          }
          const out = { status, lines, exactRoom: sameRoom(), ...roomFields(),
            loggedIn: !accountRevoked && state.loggedIn && (!writable || !!account),
            chatMaxLength: state.chatMaxLength, observationEpoch: sampleObservation };
          boundRoom = pathId;
          if (status === 'playing') {
            if (state.jpeg) {
              out.jpeg = state.jpeg;
              if (state.thumb) out.thumb = state.thumb;
            } else out.videoFrameUnavailable = true;
            if (supplementalVideo || accountRevoked) out.readOnlyVideo = true;
          }
          if (status === 'playing' && audioEnabled && sampleEpoch === audioEpoch && state.wav) {
            out.wav = state.wav;
            out.audioEpoch = sampleEpoch;
            if (state.audioOverflowSamples > 0) out.audioOverflowSamples = state.audioOverflowSamples;
          }
          if (stillCurrent() && sameRoom()) {
            if (status === 'playing') previous = new Set(sourceLines.map(chatKey));
            canWrite = writable && !!account && !accountRevoked;
            emitPageObservation(out, frame, proof, sourceUrl, stillCurrent);
            if (canWrite) await progressScan(frame, proof, sourceUrl, stillCurrent);
            else invalidateScan();
          }
        } else {
          invalidateScan();
          lastTime = -1;
          lastPlaybackFrame = null;
          stallCount = 0;
          if (url !== page.url()) return;
          if (!state.offline && state.lines.length && sameRoom() && stillCurrent()) {
            boundRoom = pathId;
            previous = new Set(sourceLines.map(chatKey));
            emitPageObservation({ status: 'chat_only', lines, exactRoom: true, ...roomFields(),
              loggedIn: state.loggedIn && !accountRevoked,
              chatMaxLength: state.chatMaxLength, observationEpoch: sampleObservation }, frame, proof, sourceUrl, stillCurrent);
          } else {
            previous.clear();
            emit({ status: state.offline ? 'offline' : 'waiting', loggedIn: state.loggedIn && !accountRevoked });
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
    if (!closed) timer = setInterval(tick, TICK_MS);
  }
}

try {
  await run();
} catch {
  await failReader();
}
