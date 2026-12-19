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
const inRoom = (url) => /^https:\/\/live\.bilibili\.com\/\d+\/?(?:[?#]|$)/.test(url);
const blancRe = (ids) => {
  const escaped = ids.filter(Boolean).join('|');
  return new RegExp(`^https:\\/\\/live\\.bilibili\\.com\\/blanc\\/(?:${escaped})(?:[/?#]|$)`);
};

const chatKey = row => typeof row === 'string' ? 'line:' + row : 'own:' + row.line;
const isRoomId = value => /^[1-9]\d{0,18}$/.test(value ?? '');
// Capture and authority are evaluated in the actual document, not inferred
// from a matching URL or an earlier asynchronous metadata lookup.
const inspectFrame = (frame, options) => frame.evaluate(({ mode, captureAudio, writerMode, audioEpoch, proof, expectedUrl }) => {
  const numericId = value => /^[1-9]\d{0,18}$/.test(value ?? '');
  const roomIdentity = context => {
    const state = context.__NEPTUNE_IS_MY_WAIFU__;
    const candidates = [state?.roomInitRes?.data, state?.roomInfoRes?.data?.room_info];
    const ids = [...new Set(candidates.map(row => String(row?.room_id || '')).filter(numericId))];
    const shorts = [...new Set(candidates.map(row => String(row?.short_id || '')).filter(numericId))];
    if (ids.length !== 1 || shorts.length > 1) return null;
    return { roomId: ids[0], shortId: shorts[0] || '' };
  };
  const matchingContext = (binding, href) => {
    try {
      if (!binding || location.href !== href || window.top.location.href !== binding.topUrl) return false;
      const host = roomIdentity(window.top);
      const source = roomIdentity(window);
      return !!host && !!source && host.roomId === binding.roomId && source.roomId === binding.roomId &&
        (binding.target === host.roomId || binding.target === host.shortId) &&
        (!host.shortId || !source.shortId || host.shortId === source.shortId);
    } catch {
      return false; // Cannot prove the actual document and its parent are the same room.
    }
  };
  if (mode === 'identity') return location.href === expectedUrl ? roomIdentity(window) : null;
  const verified = matchingContext(proof, expectedUrl);
  if (mode === 'check') return verified;
  if (!verified) return { verified: false };
  const onScreen = el => {
    const rect = el.getBoundingClientRect();
    return rect.width > 1 && rect.height > 1 && rect.right > 0 && rect.bottom > 0 &&
      rect.left < innerWidth && rect.top < innerHeight &&
      el.checkVisibility({ opacityProperty: true, visibilityProperty: true });
  };
  const visible = (selector) => [...document.querySelectorAll(selector)].some(onScreen);
  const verify = visible('.geetest_panel, .geetest_popup_box, .geetest_captcha, .geetest_boxShow, .geetest_popup_ghost, [class*="bili-verify"], iframe[src*="captcha"], iframe[src*="geetest"]');
  const login = visible('.login-panel-popover, .passport-login-container, [class*="login-modal"], iframe[src*="passport.bilibili.com"]');
  if (verify || login) return { verified: true, verify, login, lines: [] };
  const visitorHint = visible('.visitor-hint, .unlogin-popover');
  const video = [...document.querySelectorAll('video')].filter(onScreen).sort((a,b) => b.clientWidth*b.clientHeight - a.clientWidth*a.clientHeight)[0];

  let wav;
  let thumb;
  let jpeg;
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
      // Only pixels of the selected, proved video element belong to this
      // sample. Never fall back to a raster of the whole browser page.
      try {
        const width = video.videoWidth, height = video.videoHeight;
        if (width > 0 && height > 0) {
          const factor = Math.min(1, 1280 / width, 720 / height);
          const shot = (window.__liveAiFrameCanvas ||= document.createElement('canvas'));
          shot.width = Math.max(1, Math.floor(width * factor));
          shot.height = Math.max(1, Math.floor(height * factor));
          shot.getContext('2d').drawImage(video, 0, 0, shot.width, shot.height);
          for (const quality of [.75, .55, .35, .2]) {
            const encoded = shot.toDataURL('image/jpeg', quality);
            const bytes = encoded.startsWith('data:image/jpeg;base64,') ? encoded.slice(23) : '';
            if (bytes && bytes.length <= 300 * 1024) { jpeg = bytes; break; }
          }
        }
      } catch { /* Canvas blocked by the player: keep verified chat/audio only. */ }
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

  // Account-profile control only, never infer identity from a nickname or chat text.
  // Compare public DOM IDs in the page; no IDs or account URLs leave the frame.
  const profileIds = new Set();
  if (loggedIn) {
    for (const a of document.querySelectorAll('header a.header-entry-avatar[href], .bili-header a.header-entry-avatar[href], #bili-header-container a.header-entry-avatar[href]')) {
      if (!onScreen(a)) continue;
      try {
        const u = new URL(a.href);
        const id = u.pathname.match(/^\/([1-9]\d*)\/?$/)?.[1];
        if (u.origin === 'https://space.bilibili.com' && id) profileIds.add(id);
      } catch { /* Unable to verify: preserve the chat line. */ }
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
    hasVideo: !!video && !!r && r.width > 10 && r.height > 10,
    playing: !!video && !video.paused && !video.ended && video.readyState >= 2,
    currentTime: video ? video.currentTime : 0,
  };
}, options);

const proveFrame = (frame, proof, expectedUrl) =>
  inspectFrame(frame, { mode: 'check', proof, expectedUrl }).catch(() => false);

const resolveLiveState = async (page, captureAudio, writerMode, allowedIds, audioEpoch, proof) => {
  const mainFrame = page.mainFrame();
  const options = { mode: 'sample', captureAudio, writerMode, audioEpoch, proof };
  const mainState = await inspectFrame(mainFrame, { ...options, expectedUrl: proof.topUrl });
  const primary = { frame: mainFrame, sourceUrl: proof.topUrl, state: mainState };
  if (!mainState.verified || mainState.verify || mainState.login || mainState.hasVideo ||
      mainState.hasControls || mainState.lines.length || mainState.offline) return primary;

  const re = blancRe(allowedIds);
  const child = page.frames().find((f) => f !== mainFrame && !f.isDetached() && re.test(f.url()));
  if (!child) return primary;
  const childUrl = child.url();
  if (page.url() !== proof.topUrl || !re.test(childUrl)) return { ...primary, state: { verified: false } };
  // URL is only the allowlist to inspect metadata. The child must prove its
  // canonical room and parent again inside the same evaluation as its sample.
  const state = await inspectFrame(child, { ...options, expectedUrl: childUrl });
  return { frame: child, sourceUrl: childUrl, state };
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
    let audioEnabled = false; // A media command must opt this reader into capturing.
    let audioEpoch = 0;
    let observationEpoch = 0;
    let activeFrame = page.mainFrame();
    let activeProof = null;
    let pageGeneration = 0;
    const sameRoom = () => {
      if (!inRoom(page.url())) return false;
      const pid = new URL(page.url()).pathname.replaceAll('/', '');
      return pid === target || (Boolean(resolvedRoomId) && pid === resolvedRoomId);
    };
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
        if (scanRequested) offers = [];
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
      if (frame === page.mainFrame() || frame === activeFrame) {
        pageGeneration++;
        activeFrame = page.mainFrame();
        if (activeProof || boundRoom) unverified();
      }
    });
    page.on('framedetached', frame => {
      if (frame === activeFrame) {
        pageGeneration++;
        unverified();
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
    function unverified() {
      revokeProof();
      previous.clear();
      if (isWriter) emitWriter('verify', { exactRoom: false });
      else emit({ status: 'room_unverified', exactRoom: false });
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
        if (!inRoom(url) || (boundRoom && new URL(url).pathname !== boundRoom)) {
          unverified();
          return;
        }

        const pathId = new URL(url).pathname.replaceAll('/', '');
        const meta = await inspectFrame(page.mainFrame(), { mode: 'identity', expectedUrl: url });
        if (page.url() !== url || navigation !== pageGeneration) return;
        if (!meta || !isRoomId(meta.roomId) ||
            (pathId !== meta.roomId && pathId !== meta.shortId) ||
            (target !== meta.roomId && target !== meta.shortId) ||
            (resolvedRoomId && meta.roomId !== resolvedRoomId)) {
          unverified();
          return;
        }
        const proof = { topUrl: url, roomId: meta.roomId, target };
        // Identity preflight reads no live content. Pin the generation just
        // before collecting video, audio or text, including the iframe path.
        const sampleObservation = observationEpoch;
        const sampleEpoch = audioEpoch;
        const { frame, sourceUrl, state } = await resolveLiveState(
          page, audioEnabled, isWriter, [target, meta.roomId], sampleEpoch, proof,
        );
        const stillCurrent = () => !closed && page.url() === url && navigation === pageGeneration &&
          sampleObservation === observationEpoch && !frame.isDetached();
        if (!stillCurrent()) return;
        const verified = state.verified && await proveFrame(frame, proof, sourceUrl);
        if (!stillCurrent()) return;
        if (!verified) {
          unverified();
          return;
        }
        resolvedRoomId = meta.roomId;
        activeFrame = frame;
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
            boundRoom = new URL(url).pathname;
            previous = new Set(state.lines.map(chatKey));
            emitWriter('ready', { lines, loggedIn: state.loggedIn, chatMaxLength: state.chatMaxLength,
              observationEpoch: sampleObservation });
          } else {
            emitWriter('opening', { loggedIn: state.loggedIn });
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
          const out = { status, lines, exactRoom: sameRoom(), loggedIn: state.loggedIn,
            chatMaxLength: state.chatMaxLength, observationEpoch: sampleObservation };
          boundRoom = new URL(url).pathname;
          if (status === 'playing' && state.jpeg) {
            out.jpeg = state.jpeg;
            if (state.thumb) out.thumb = state.thumb;
          }
          if (status === 'playing' && audioEnabled && sampleEpoch === audioEpoch && state.wav) {
            out.wav = state.wav;
            out.audioEpoch = sampleEpoch;
          }
          if (stillCurrent() && sameRoom()) {
            if (status === 'playing') previous = new Set(state.lines.map(chatKey));
            canWrite = status === 'playing' && sameRoom() && state.loggedIn === true;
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
          stallCount = 0;
          if (url !== page.url()) return;
          if (!state.offline && state.lines.length && sameRoom()) {
            boundRoom = new URL(url).pathname;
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
