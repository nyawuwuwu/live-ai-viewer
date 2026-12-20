import assert from 'node:assert/strict';
import { chromium } from 'playwright-core';
import { scan, deliver as deliverFromReader } from './outputs.mjs';

const TARGET_URL = 'https://live.bilibili.com/12345';

// No live origin is permitted: intercepted fixture documents only; block
// service workers, browser background networking and external DNS resolution.
const offlineArgs = ['--disable-background-networking', '--host-resolver-rules=MAP * ~NOTFOUND'];
const profile = '<header><a class="header-entry-avatar" href="https://space.bilibili.com/700001">合成账号</a></header>';
const fixtureRooms = new Map([[TARGET_URL, '12345'], ['https://live.bilibili.com/998877', '998877'],
  ['https://live.bilibili.com/900000000000000123', '900000000000000123']]);
const roomEvidence = id => '<script>window.BilibiliLive={ROOMID:' + JSON.stringify(id) + '}</script>';
function deliver(target, action, current, offers, mousePage = target, proof = null) {
  // Synthetic producers supply the same positive canonical-room contract as Reader.
  const topUrl = mousePage.url(), roomId = fixtureRooms.get(topUrl);
  assert.ok(roomId, 'only intercepted fixture documents may be used');
  return deliverFromReader(target, action, current, offers, mousePage, proof || {topUrl, target: roomId, roomId});
}
const SYNTHETIC_HTML = `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>Synthetic Bilibili Live</title>
  <style>
    body {
      margin: 0;
      padding: 16px;
      font-family: sans-serif;
    }
    #gift-control-vm {
      position: relative;
      width: 520px;
      padding: 12px;
      border: 1px solid #ccc;
    }
    .gift-list {
      display: flex;
      gap: 12px;
      margin-bottom: 12px;
    }
    .gift-item {
      width: 96px;
      height: 64px;
      border: 1px solid #888;
      display: flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      user-select: none;
    }
    .gift-card {
      display: none;
      margin-top: 8px;
      padding: 12px;
      border: 1px solid #555;
      background: #fff;
    }
    .gift-wallet {
      margin-top: 12px;
    }
    .chat-input-ctnr {
      margin-top: 20px;
      width: 520px;
      display: flex;
      gap: 8px;
      align-items: flex-start;
    }
    .chat-input-ctnr textarea {
      width: 380px;
      height: 60px;
    }
  </style>
</head>
<body>
  ${profile}${roomEvidence('12345')}
  <div id="gift-control-vm">
    <div class="gift-list">
      <div class="gift-item" data-index="0">小花花</div>
      <div class="gift-item" data-index="1">辣条</div>
    </div>
    <div class="gift-card" aria-hidden="true">
      <div class="gift-name"></div>
      <div class="gift-price"></div>
      <input type="text" inputmode="numeric" class="gift-qty-input" value="1" />
      <button type="button" class="gift-send-btn">赠送</button>
    </div>
    <div class="gift-wallet">
      <button type="button" class="recharge-btn">充值</button>
    </div>
  </div>

  <div class="chat-input-ctnr">
    <textarea class="chat-input" placeholder="发个弹幕呗"></textarea>
    <button type="button" class="chat-send-btn">发送</button>
  </div>

  <script>
    (function () {
      const state = {
        chatMessages: [],
        giftSubmissions: [],
        chatClicks: 0,
        giftClicks: 0,
        rechargeClicks: 0,
      };
      window.__testState = state;

      const gifts = [
        { name: '小花花', unit: 1, requireRecharge: false },
        { name: '辣条', unit: 10, requireRecharge: false },
      ];

      let activeIndex = -1;

      const giftItems = document.querySelectorAll('#gift-control-vm .gift-item');
      const card = document.querySelector('#gift-control-vm .gift-card');
      const cardName = card.querySelector('.gift-name');
      const cardPrice = card.querySelector('.gift-price');
      const cardInput = card.querySelector('input');
      const cardBtn = card.querySelector('button');
      const walletRechargeBtn = document.querySelector('#gift-control-vm .recharge-btn');
      const chatInput = document.querySelector('.chat-input-ctnr textarea');
      const chatSendBtn = document.querySelector('.chat-input-ctnr .chat-send-btn');

      function renderCard(index) {
        const gift = gifts[index];
        if (!gift) return;
        activeIndex = index;
        cardName.textContent = gift.name;
        cardPrice.textContent = String(gift.unit) + '电池';
        cardInput.value = '1';
        cardBtn.textContent = gift.requireRecharge ? '充值' : '赠送';
        card.style.display = 'block';
        card.setAttribute('aria-hidden', 'false');
      }

      giftItems.forEach(function (item, index) {
        item.addEventListener('mouseenter', function () {
          renderCard(index);
        });
      });

      cardBtn.onclick = function () {
        const gift = activeIndex >= 0 ? gifts[activeIndex] : null;
        if (!gift) return;
        if (gift.requireRecharge || cardBtn.textContent.includes('充值')) {
          state.rechargeClicks += 1;
          return;
        }
        const quantity = Number(cardInput.value);
        state.giftClicks += 1;
        state.giftSubmissions.push({
          name: gift.name,
          unit: gift.unit,
          quantity: quantity,
          total: gift.unit * quantity,
          index: activeIndex,
        });
      };

      walletRechargeBtn.onclick = function () {
        state.rechargeClicks += 1;
      };

      chatSendBtn.onclick = function () {
        state.chatClicks += 1;
        state.chatMessages.push(chatInput.value);
        chatInput.value = '';
      };

      window.__updateGift = function (index, patch) {
        Object.assign(gifts[index], patch);
        activeIndex = -1;
        card.style.display = 'none';
        card.setAttribute('aria-hidden', 'true');
      };
    })();
  </script>
</body>
</html>`;

let browser;
let page;

try {
  browser = await chromium.launch({
    channel: 'msedge',
    headless: true,
    chromiumSandbox: true,
    args: offlineArgs,
  });

  page = await browser.newPage({serviceWorkers: 'block'});

  let fulfilledDocuments = 0;
  await page.route('**/*', async (route) => {
    const req = route.request();
    if (req.url() === TARGET_URL && req.resourceType() === 'document') {
      fulfilledDocuments += 1;
      await route.fulfill({
        status: 200,
        contentType: 'text/html; charset=utf-8',
        body: SYNTHETIC_HTML,
      });
      return;
    }
    await route.abort();
  });

  await page.goto(TARGET_URL, { waitUntil: 'domcontentloaded' });
  assert.equal(fulfilledDocuments, 1);

  const getState = () => page.evaluate(() => window.__testState);

  const offers = await scan(page, () => true);
  assert.deepEqual(offers, [
    { name: '小花花', unit: 1, supportsQty: true, mode: 'card', index: 0 },
    { name: '辣条', unit: 10, supportsQty: true, mode: 'card', index: 1 },
  ]);

  let state = await getState();
  assert.equal(state.chatClicks, 0);
  assert.equal(state.giftClicks, 0);
  assert.equal(state.rechargeClicks, 0);

  await page.mouse.move(0, 0);

  const blockedChat = await deliver(
    page,
    { kind: 'chat', text: '开关失效不应发送', deadline: Date.now() + 5000 },
    () => false,
    offers,
  );
  assert.equal(blockedChat, 'blocked');

  const blockedGift = await deliver(
    page,
    { kind: 'gift', name: '小花花', unit: 1, quantity: 2, deadline: Date.now() + 5000 },
    () => false,
    offers,
  );
  assert.equal(blockedGift, 'blocked');

  state = await getState();
  assert.equal(state.chatClicks, 0);
  assert.equal(state.giftClicks, 0);
  assert.equal(state.rechargeClicks, 0);
  assert.equal(state.chatMessages.length, 0);
  assert.equal(state.giftSubmissions.length, 0);

  assert.equal(await deliverFromReader(page, {
    kind: 'chat', text: '缺房间绑定', deadline: Date.now() + 5000,
  }, () => true, offers), 'blocked', 'a numeric URL alone is not room authority');
  assert.equal(await deliverFromReader(page, {
    kind: 'gift', name: '辣条', unit: 10, quantity: 1, deadline: Date.now() + 5000,
  }, () => true, offers), 'blocked');

  // A page update during the readiness check must not send or erase other text.
  await page.locator('.chat-input-ctnr textarea').evaluate(el => {
    el.addEventListener('input', () => setTimeout(() => { el.value = '已被替换'; }, 30), {once: true});
  });
  assert.equal(await deliver(page, {
    kind: 'chat', text: '原始弹幕', deadline: Date.now() + 5000,
  }, () => true, offers), 'blocked');
  assert.equal((await getState()).chatClicks, 0);
  assert.equal(await page.locator('.chat-input-ctnr textarea').inputValue(), '已被替换');
  await page.locator('.chat-input-ctnr textarea').fill('');

  const chatResult = await deliver(
    page,
    { kind: 'chat', text: '合成弹幕测试', deadline: Date.now() + 5000 },
    () => true,
    offers,
  );
  assert.equal(chatResult, 'submitted');

  state = await getState();
  assert.equal(state.chatClicks, 1);
  assert.deepEqual(state.chatMessages, ['合成弹幕测试']);
  assert.equal(await page.locator('.chat-input-ctnr textarea').inputValue(), '');

  await page.mouse.move(0, 0);

  const giftResult = await deliver(
    page,
    { kind: 'gift', name: '辣条', unit: 10, quantity: 3, deadline: Date.now() + 5000 },
    () => true,
    offers,
  );
  assert.equal(giftResult, 'submitted');

  state = await getState();
  assert.equal(state.giftClicks, 1);
  assert.equal(state.rechargeClicks, 0);
  assert.deepEqual(state.giftSubmissions, [
    { name: '辣条', unit: 10, quantity: 3, total: 30, index: 1 },
  ]);

  await page.locator('.gift-card').evaluate(card => {
    const price = document.createElement('div');
    price.className = 'panel-price';
    price.textContent = '25 电池';
    card.appendChild(price);
  });
  assert.equal(await deliver(page, {
    kind: 'gift', name: '辣条', unit: 10, quantity: 1, deadline: Date.now() + 5000,
  }, () => true, offers), 'blocked');
  assert.equal((await getState()).giftClicks, 1);
  await page.locator('.gift-card .panel-price').evaluate(el => el.remove());
  await page.evaluate(() => window.__updateGift(1, { unit: 25 }));
  await page.mouse.move(0, 0);

  const priceChangedResult = await deliver(
    page,
    { kind: 'gift', name: '辣条', unit: 10, quantity: 2, deadline: Date.now() + 5000 },
    () => true,
    offers,
  );
  assert.equal(priceChangedResult, 'blocked');

  state = await getState();
  assert.equal(state.giftClicks, 1);
  assert.equal(state.giftSubmissions.length, 1);
  assert.equal(state.rechargeClicks, 0);

  await page.evaluate(() => window.__updateGift(1, { unit: 10, requireRecharge: true }));
  await page.mouse.move(0, 0);

  const rechargeResult = await deliver(
    page,
    { kind: 'gift', name: '辣条', unit: 10, quantity: 1, deadline: Date.now() + 5000 },
    () => true,
    offers,
  );
  assert.notEqual(rechargeResult, 'submitted');
  assert.ok(rechargeResult === 'blocked' || rechargeResult === 'unknown');

  const finalState = await getState();
  assert.equal(finalState.chatClicks, 1);
  assert.equal(finalState.giftClicks, 1);
  assert.equal(finalState.rechargeClicks, 0);
  assert.equal(finalState.chatClicks + finalState.giftClicks + finalState.rechargeClicks, 2);

  // Simulate a DOM change on the last IPC hop, after all Node-side checks.
  // Only the fixture changes: scan/deliver themselves run unmodified.
  const mutateBeforeCommit = (page, mutate) => new Proxy(page, {
    get(target, key) {
      if (key === 'evaluate') return async (fn, arg) => {
        if (arg?.commit || arg?.op === 'chat') await target.evaluate(mutate);
        return target.evaluate(fn, arg);
      };
      const v = target[key];
      return typeof v === 'function' ? v.bind(target) : v;
    },
  });
  const unreadableToast = (page) => new Proxy(page, {
    get(target, key) {
      if (key === 'locator') return (selector, options) => selector.includes('.link-toast.error')
        ? { allInnerTexts: async () => { throw new Error('synthetic unreadable toast'); } }
        : target.locator(selector, options);
      const v = target[key];
      return typeof v === 'function' ? v.bind(target) : v;
    },
  });
  const guardChat = (target = page, proof = null) => deliver(target, {
    kind: 'chat', text: '合成守卫', deadline: Date.now() + 5000,
  }, () => true, offers, page, proof);
  const guardGift = (target = page, proof = null) => deliver(target, {
    kind: 'gift', name: '辣条', unit: 10, quantity: 1, deadline: Date.now() + 5000,
  }, () => true, offers, page, proof);
  await page.evaluate(() => window.__updateGift(1, { unit: 10, requireRecharge: false }));
  assert.equal(await guardChat(mutateBeforeCommit(page, () => {
    document.body.insertAdjacentHTML('afterbegin', '<div class="pay-panel">测试支付遮罩</div>');
  })), 'blocked');
  await page.locator('.pay-panel').evaluate(el => el.remove());
  await page.locator('textarea').fill('');
  assert.equal(await guardGift(mutateBeforeCommit(page, () => {
    document.body.insertAdjacentHTML('afterbegin', '<div class="recharge-panel">测试充值遮罩</div>');
  })), 'blocked');
  await page.locator('.recharge-panel').evaluate(el => el.remove());
  assert.equal(await guardGift(mutateBeforeCommit(page, () => {
    document.querySelector('header').style.opacity = '0';
  })), 'blocked', 'a transparent account avatar is not positive login proof');
  await page.locator('header').evaluate(el => { el.style.opacity = ''; });
  assert.equal(await guardGift(mutateBeforeCommit(page, () => {
    document.querySelector('textarea').readOnly = true;
  })), 'blocked');
  await page.locator('textarea').evaluate(el => { el.readOnly = false; });
  assert.equal(await guardChat(mutateBeforeCommit(page, () => {
    document.querySelector('header a').hidden = true;
  })), 'blocked');
  await page.locator('header a').evaluate(el => { el.hidden = false; });
  await page.locator('textarea').fill('');
  assert.equal(await guardChat(mutateBeforeCommit(page, () => {
    document.body.insertAdjacentHTML('afterbegin', '<div class="visitor-hint">游客</div>');
  })), 'blocked');
  await page.locator('.visitor-hint').evaluate(el => el.remove());
  await page.locator('textarea').fill('');
  assert.equal(await guardGift(mutateBeforeCommit(page, () => {
    document.body.insertAdjacentHTML('afterbegin', '<div class="geetest_captcha">合成验证</div>');
  })), 'blocked');
  await page.locator('.geetest_captcha').evaluate(el => el.remove());
  assert.deepEqual(await getState(), finalState, 'all pre-click refusals must leave click counters unchanged');

  assert.equal(await guardChat(unreadableToast(page)), 'unknown');
  assert.equal(await guardGift(unreadableToast(page)), 'unknown');
  const proof = { topUrl: TARGET_URL, roomId: '12345', target: '12345' };
  await page.evaluate(() => {
    window.BilibiliLive = {ROOMID: '12345'};
    document.querySelector('.gift-card button').addEventListener('click', () => {
      window.BilibiliLive.ROOMID = '98765';
    }, {once: true});
  });
  assert.equal(await guardGift(page, proof), 'unknown', 'room proof lost after click');
  await page.evaluate(() => {
    window.BilibiliLive.ROOMID = '12345';
    document.querySelector('.chat-send-btn').addEventListener('click', () => {
      history.replaceState(null, '', '#different-page');
    }, {once: true});
  });
  assert.equal(await guardChat(), 'unknown', 'navigation after click');
  const uncertain = await getState();
  assert.equal(uncertain.chatClicks, finalState.chatClicks + 2);
  assert.equal(uncertain.giftClicks, finalState.giftClicks + 2);
  assert.equal(uncertain.rechargeClicks, 0);

  // Also verify same-origin /blanc/<room> iframe rendering (activity rooms)
  const BLANC_URL = 'https://live.bilibili.com/blanc/12345';
  const HOST_HTML = `<!doctype html><html lang="zh-CN"><body>${roomEvidence('12345')}
    <iframe id="live-frame" src="${BLANC_URL}" style="width:900px;height:620px;border:0"></iframe>
  </body></html>`;
  const iframePage = await browser.newPage({serviceWorkers: 'block'});
  try {
    await iframePage.route('**/*', async (route) => {
      const req = route.request();
      if (req.resourceType() === 'document' && req.url() === TARGET_URL) {
        await route.fulfill({ status: 200, contentType: 'text/html; charset=utf-8', body: HOST_HTML });
        return;
      }
      if (req.resourceType() === 'document' && req.url() === BLANC_URL) {
        await route.fulfill({ status: 200, contentType: 'text/html; charset=utf-8', body: SYNTHETIC_HTML });
        return;
      }
      await route.abort();
    });
    await iframePage.goto(TARGET_URL, { waitUntil: 'load' });
    const child = iframePage.frames().find((f) => f.url() === BLANC_URL);
    assert.ok(child, 'blanc child frame should exist');
    await child.waitForSelector('#gift-control-vm .gift-item');

    const childOffers = await scan(child, () => true, iframePage);
    assert.deepEqual(childOffers, [
      { name: '小花花', unit: 1, supportsQty: true, mode: 'card', index: 0 },
      { name: '辣条', unit: 10, supportsQty: true, mode: 'card', index: 1 },
    ]);
    const childChat = await deliver(
      child,
      { kind: 'chat', text: '活动房弹幕', deadline: Date.now() + 5000 },
      () => true,
      childOffers,
      iframePage,
    );
    assert.equal(childChat, 'submitted');
    const childGift = await deliver(
      child,
      { kind: 'gift', name: '小花花', unit: 1, quantity: 2, deadline: Date.now() + 5000 },
      () => true,
      childOffers,
      iframePage,
    );
    assert.equal(childGift, 'submitted');
    await child.evaluate(() => window.__updateGift(0, { requireRecharge: true }));
    await iframePage.mouse.move(0, 0);
    const childBlocked = await deliver(
      child,
      { kind: 'gift', name: '小花花', unit: 1, quantity: 1, deadline: Date.now() + 5000 },
      () => true,
      childOffers,
      iframePage,
    );
    assert.notEqual(childBlocked, 'submitted');
    const childState = await child.evaluate(() => window.__testState);
    assert.deepEqual(childState.chatMessages, ['活动房弹幕']);
    assert.equal(childState.giftClicks, 1);
    assert.equal(childState.rechargeClicks, 0);
  } finally {
    await iframePage.close().catch(() => {});
  }

  // Verify headless Edge --mute-audio silent WebAudio capture + 16x16 RGB thumb extraction
  const mediaBrowser = await chromium.launch({
    channel: 'msedge',
    headless: true,
    chromiumSandbox: true,
    args: [...offlineArgs, '--mute-audio', '--autoplay-policy=no-user-gesture-required'],
  });
  try {
    const mediaPage = await mediaBrowser.newPage({serviceWorkers: 'block'});
    await mediaPage.setContent('<video id="v" style="width:160px;height:90px;"></video>');
    const captured = await mediaPage.evaluate(async () => {
      const rate = 16000;
      const n = rate * 2;
      const buf = new ArrayBuffer(44 + n * 2);
      const dv = new DataView(buf);
      const w = (o, s) => { for (let i = 0; i < s.length; i++) dv.setUint8(o + i, s.charCodeAt(i)); };
      w(0, 'RIFF'); dv.setUint32(4, 36 + n * 2, true); w(8, 'WAVEfmt ');
      dv.setUint32(16, 16, true); dv.setUint16(20, 1, true); dv.setUint16(22, 1, true);
      dv.setUint32(24, rate, true); dv.setUint32(28, rate * 2, true);
      dv.setUint16(32, 2, true); dv.setUint16(34, 16, true);
      w(36, 'data'); dv.setUint32(40, n * 2, true);
      for (let i = 0; i < n; i++) dv.setInt16(44 + i * 2, Math.sin((2 * Math.PI * 440 * i) / rate) * 16000, true);
      const url = URL.createObjectURL(new Blob([buf], { type: 'audio/wav' }));
      const video = document.getElementById('v');
      video.src = url;
      video.muted = false;
      video.volume = 1;
      video.loop = true;
      const ctx = new AudioContext({ sampleRate: 16000 });
      const src = ctx.createMediaElementSource(video);
      const proc = ctx.createScriptProcessor(4096, 1, 1);
      const gain = ctx.createGain();
      gain.gain.value = 0;
      let peak = 0;
      proc.onaudioprocess = (ev) => {
        const d = ev.inputBuffer.getChannelData(0);
        for (let i = 0; i < d.length; i++) if (Math.abs(d[i]) > peak) peak = Math.abs(d[i]);
      };
      src.connect(proc);
      proc.connect(gain);
      gain.connect(ctx.destination);
      await ctx.resume();
      await video.play();
      const deadline = performance.now() + 5000;
      while (peak <= 0.1 && performance.now() < deadline) {
        await new Promise(resolve => setTimeout(resolve, 50));
      }
      const state = ctx.state;
      video.pause();
      await ctx.close();
      URL.revokeObjectURL(url);
      return { peak, state };
    });
    assert.equal(captured.state, 'running');
    assert.ok(captured.peak > 0.1, `expected non-zero silent PCM peak, got ${captured.peak}`);
    await mediaPage.close();
  } finally {
    await mediaBrowser.close();
  }

  // Also verify modern 2026 Bilibili DOM: icon-only .send-btn-wrapper, inline .gift-item.normal.buy tiles, blind-box filtering, and error toast detection
  const modernPage = await browser.newPage({serviceWorkers: 'block'});
  const MODERN_URL = 'https://live.bilibili.com/998877';
  const MODERN_HTML = `<!doctype html><html lang="zh-CN"><body>${profile}${roomEvidence('998877')}
    <style>
      .gift-item { width: 88px; height: 84px; display: inline-block; position: relative; border: 1px solid #999; margin: 4px; vertical-align: top; }
      .gift-item .bottom-btn-section { display: none; }
      .gift-item.hovered .bottom-btn-section { display: block; }
      .send-btn-wrapper { width: 32px; height: 24px; background: #fb7299; cursor: pointer; display: none; }
      .link-toast.error { display: none; position: fixed; top: 10px; left: 10px; background: #f44; color: #fff; padding: 6px; }
    </style>
    <div id="gift-control-vm">
      <div class="gift-item normal buy" id="g-blind">
        <p class="gift-label">才艺盲盒</p>
        <div class="panel-price">250电池</div>
        <div class="bottom-btn-section"><button type="button">赠送1个</button></div>
      </div>
      <div class="gift-item normal buy" id="g-pop">
        <p class="gift-label">人气票</p>
        <div class="panel-price">1电池</div>
        <div class="bottom-btn-section"><button type="button">赠送1个</button></div>
      </div>
    </div>
    <div id="chat-control-panel-vm">
      <div class="chat-input-ctnr">
        <textarea maxlength="20"></textarea>
        <div class="send-btn-wrapper live-skin-highlight-button-bg"><span class="send-btn-icon"></span></div>
      </div>
    </div>
    <div class="link-toast error" id="toast"></div>
    <script>
      window.__modernState = { chats: [], gifts: [], failGiftToast: false };
      const ta = document.querySelector('#chat-control-panel-vm textarea');
      const sendBtn = document.querySelector('.send-btn-wrapper');
      ta.addEventListener('input', () => {
        sendBtn.style.display = ta.value.trim() ? 'block' : 'none';
      });
      sendBtn.addEventListener('click', () => {
        window.__modernState.chats.push(ta.value);
        ta.value = '';
        sendBtn.style.display = 'none';
      });
      document.querySelectorAll('.gift-item').forEach(el => {
        el.addEventListener('mouseenter', () => {
          document.querySelectorAll('.gift-item').forEach(x => x.classList.remove('hovered'));
          el.classList.add('hovered');
        });
        el.querySelector('button').addEventListener('click', () => {
          if (window.__modernState.failGiftToast) {
            const t = document.getElementById('toast');
            t.textContent = '余额不足，请充值';
            t.style.display = 'block';
            return;
          }
          window.__modernState.gifts.push(el.querySelector('.gift-label').textContent.trim());
        });
      });
    </script>
  </body></html>`;
  try {
    await modernPage.route('**/*', async (route) => {
      const req = route.request();
      if (req.url() === MODERN_URL && req.resourceType() === 'document') {
        await route.fulfill({ status: 200, contentType: 'text/html; charset=utf-8', body: MODERN_HTML });
        return;
      }
      await route.abort();
    });
    await modernPage.goto(MODERN_URL, { waitUntil: 'load' });
    const modernOffers = await scan(modernPage, () => true);
    assert.deepEqual(modernOffers, [
      { name: '才艺盲盒', unit: 250, supportsQty: false, mode: 'tile', index: 0 },
      { name: '人气票', unit: 1, supportsQty: false, mode: 'tile', index: 1 },
    ]);

    // >20 char chat blocked by textarea maxLength; <=20 char succeeds via icon-only .send-btn-wrapper
    const tooLong = await deliver(modernPage, { kind: 'chat', text: '一二三四五六七八九十一二三四五六七八九十一', deadline: Date.now() + 5000 }, () => true, modernOffers);
    assert.equal(tooLong, 'blocked');
    const modernChat = await deliver(modernPage, { kind: 'chat', text: '这波好帅', deadline: Date.now() + 5000 }, () => true, modernOffers);
    assert.equal(modernChat, 'submitted');

    // singleOnly gift allows qty=1, blocks qty=2, and detects error toast as 'unknown'
    const qty2Blocked = await deliver(modernPage, { kind: 'gift', name: '人气票', unit: 1, quantity: 2, deadline: Date.now() + 5000 }, () => true, modernOffers);
    assert.equal(qty2Blocked, 'blocked');
    await modernPage.locator('#g-pop button').evaluate(el => { el.textContent = '赠送'; });
    assert.equal(await deliver(modernPage, { kind: 'gift', name: '人气票', unit: 1, quantity: 1,
      deadline: Date.now() + 5000 }, () => true, modernOffers), 'blocked', 'no independently fixed count');
    await modernPage.locator('#g-pop button').evaluate(el => { el.textContent = '赠送1个'; });
    const qty1Ok = await deliver(modernPage, { kind: 'gift', name: '人气票', unit: 1, quantity: 1, deadline: Date.now() + 5000 }, () => true, modernOffers);
    assert.equal(qty1Ok, 'submitted');
    await modernPage.evaluate(() => { window.__modernState.failGiftToast = true; });
    const toastUnknown = await deliver(modernPage, { kind: 'gift', name: '人气票', unit: 1, quantity: 1, deadline: Date.now() + 5000 }, () => true, modernOffers);
    assert.equal(toastUnknown, 'unknown');
    const mState = await modernPage.evaluate(() => window.__modernState);
    assert.deepEqual(mState.chats, ['这波好帅']);
    assert.deepEqual(mState.gifts, ['人气票']);
  } finally {
    await modernPage.close().catch(() => {});
  }

  // Verify real 2026 Bilibili Live mouse-in DOM: .gift-label hides on hover, inline button says "投喂1个"
  // inside .user-click-send-area, and .gift-sender-panel provides custom-feed-input + custom-feed-button.
  const b2026Page = await browser.newPage({serviceWorkers: 'block'});
  const B2026_URL = 'https://live.bilibili.com/900000000000000123';
  const B2026_HTML = `<!doctype html><html lang="zh-CN"><body>${profile}${roomEvidence('900000000000000123')}<div class="chat-input-ctnr"><textarea></textarea></div>
    <style>
      #gift-control-vm { position: relative; padding-top: 100px; }
      .gift-item { width: 78px; height: 84px; display: inline-block; position: relative; border: 1px solid #ccc; margin: 4px; vertical-align: top; }
      .gift-item .bottom-btn-section { display: none; }
      .gift-item.mouse-in .info { display: none; }
      .gift-item.mouse-in .hover-price { display: block; }
      .gift-item .hover-price { display: none; }
      .gift-item.mouse-in .bottom-btn-section { display: block; }
      .gift-sender-panel { display: none; position: absolute; top: 8px; left: 10px; width: 240px; padding: 8px; border: 1px solid #999; background: #fff; }
      .gift-sender-panel.open { display: block; }
      .user-click-send-area, .custom-feed-button { cursor: pointer; display: inline-block; padding: 2px 6px; background: #fb7299; color: #fff; }
    </style>
    <div id="gift-control-vm">
      <div class="gift-sender-panel" id="sender-panel">
        <form name="gift-sender-form">
          <div class="feed-items-container">
            <span>10个</span><span>100个</span>
            <input class="custom-feed-input" placeholder="自定义" />
            <div class="custom-feed-button">投喂</div>
          </div>
        </form>
      </div>
      <div class="gift-list">
        <div class="gift-item gift-id-36333 normal buy" data-name="才艺盲盒" data-unit="250" data-panel="1">
          <div class="info"><p class="gift-label">才艺盲盒</p><div class="panel-price">250电池</div></div>
          <div class="hover-price panel-price">250电池</div>
          <div class="bottom-btn-section"><div class="user-click-send-area"><div class="user-click-send-text">投喂1个</div></div></div>
        </div>
        <div class="gift-item gift-id-33988 normal buy" data-name="人气票" data-unit="1" data-panel="1">
          <div class="info"><p class="gift-label">人气票</p><div class="panel-price">1电池</div></div>
          <div class="hover-price panel-price">1电池</div>
          <div class="bottom-btn-section"><div class="user-click-send-area"><div class="user-click-send-text">投喂1个</div></div></div>
        </div>
        <div class="gift-item gift-id-31164 normal buy" data-name="粉丝团灯牌" data-unit="1" data-panel="0">
          <div class="info"><p class="gift-label">粉丝团灯牌</p><div class="panel-price">1电池</div></div>
          <div class="hover-price panel-price">1电池</div>
          <div class="bottom-btn-section"><div class="user-click-send-area"><div class="user-click-send-text">投喂1个</div></div></div>
        </div>
        <div class="gift-item gift-id-35502 normal buy" data-name="bilibili世界" data-unit="30000" data-panel="0">
          <div class="info"><p class="gift-label">bilibili世界</p><div class="panel-price">3万电池</div></div>
          <div class="hover-price panel-price">3万电池</div>
          <div class="bottom-btn-section"><div class="user-click-send-area"><div class="user-click-send-text">投喂1个</div></div></div>
        </div>
      </div>
    </div>
    <script>
      window.__b2026 = { sent: [] };
      const panel = document.getElementById('sender-panel');
      const customInput = panel.querySelector('.custom-feed-input');
      const customBtn = panel.querySelector('.custom-feed-button');
      let activeGift = null;
      document.querySelectorAll('.gift-item').forEach(el => {
        el.addEventListener('mouseenter', () => {
          document.querySelectorAll('.gift-item').forEach(x => x.classList.remove('mouse-in'));
          el.classList.add('mouse-in');
          activeGift = el;
          customInput.value = '';
          panel.classList.toggle('open', el.dataset.panel === '1');
        });
        el.addEventListener('mouseleave', () => {
          el.classList.remove('mouse-in');
        });
        el.querySelector('.user-click-send-area').addEventListener('click', () => {
          window.__b2026.sent.push({ via: 'tile', name: el.dataset.name, qty: 1 });
        });
      });
      // Focusing custom-feed-input removes mouse-in from the tile (restoring .gift-label) while keeping panel open.
      customInput.addEventListener('focus', () => {
        document.querySelectorAll('.gift-item').forEach(x => x.classList.remove('mouse-in'));
      });
      customBtn.addEventListener('click', () => {
        if (!activeGift) return;
        window.__b2026.sent.push({ via: 'panel', name: activeGift.dataset.name, qty: Number(customInput.value) });
      });
      window.__swapTileUnit = (cls, unitText) => {
        const el = document.querySelector('.' + cls);
        el.querySelectorAll('.panel-price').forEach(p => { p.textContent = unitText; });
      };
    </script>
  </body></html>`;
  try {
    await b2026Page.route('**/*', async (route) => {
      const req = route.request();
      if (req.url() === B2026_URL && req.resourceType() === 'document') {
        await route.fulfill({ status: 200, contentType: 'text/html; charset=utf-8', body: B2026_HTML });
        return;
      }
      await route.abort();
    });
    await b2026Page.goto(B2026_URL, { waitUntil: 'load' });
    const b2026Offers = await scan(b2026Page, () => true);
    assert.deepEqual(b2026Offers, [
      { name: '才艺盲盒', unit: 250, supportsQty: false, mode: 'tile', index: 0, giftId: '36333' },
      { name: '人气票', unit: 1, supportsQty: false, mode: 'tile', index: 1, giftId: '33988' },
      { name: '粉丝团灯牌', unit: 1, supportsQty: false, mode: 'tile', index: 2, giftId: '31164' },
      { name: 'bilibili世界', unit: 30000, supportsQty: false, mode: 'tile', index: 3, giftId: '35502' },
    ]);

    // Quantity 1 on tile-panel clicks inline "投喂1个" directly
    assert.equal(await deliver(b2026Page, {
      kind: 'gift', name: '人气票', unit: 1, quantity: 1, deadline: Date.now() + 5000,
    }, () => true, b2026Offers), 'submitted');
    // This global panel has no independent gift identity. It must never offer or execute a batch.
    assert.equal(await deliver(b2026Page, {
      kind: 'gift', name: '人气票', unit: 1, quantity: 3, deadline: Date.now() + 5000,
    }, () => true, b2026Offers), 'blocked');
    // Single-only tile allows 1 and blocks 2
    assert.equal(await deliver(b2026Page, {
      kind: 'gift', name: '粉丝团灯牌', unit: 1, quantity: 2, deadline: Date.now() + 5000,
    }, () => true, b2026Offers), 'blocked');
    assert.equal(await deliver(b2026Page, {
      kind: 'gift', name: '粉丝团灯牌', unit: 1, quantity: 1, deadline: Date.now() + 5000,
    }, () => true, b2026Offers), 'submitted');
    // Price drift blocks delivery
    await b2026Page.evaluate(() => window.__swapTileUnit('gift-id-33988', '10电池'));
    assert.equal(await deliver(b2026Page, {
      kind: 'gift', name: '人气票', unit: 1, quantity: 1, deadline: Date.now() + 5000,
    }, () => true, b2026Offers), 'blocked');
    const bState = await b2026Page.evaluate(() => window.__b2026);
    assert.deepEqual(bState.sent, [
      { via: 'tile', name: '人气票', qty: 1 },
      { via: 'tile', name: '粉丝团灯牌', qty: 1 },
    ]);
    // Overlapping legacy card classes cannot grant the detached sender panel a
    // different route that omits its independent ID check.
    await b2026Page.evaluate(() => {
      window.__swapTileUnit('gift-id-33988', '1电池');
      const panel = document.querySelector('.gift-sender-panel');
      panel.classList.add('gift-send-panel');
      panel.querySelector('.custom-feed-button').setAttribute('role', 'button');
      panel.insertAdjacentHTML('afterbegin', '<p class="gift-name overlap">人气票</p><p class="gift-price overlap">1电池</p>');
    });
    const overlapping = await scan(b2026Page, () => true);
    assert.equal(overlapping.find(x => x.name === '人气票')?.supportsQty, false);
    await b2026Page.evaluate(() => {
      const panel = document.querySelector('.gift-sender-panel');
      panel.classList.remove('gift-send-panel');
      panel.querySelector('.custom-feed-button').removeAttribute('role');
      panel.querySelectorAll('.overlap').forEach(n => n.remove());
    });

    // Synthetic extension of the fixture: unlike the unbound panel above,
    // this panel states its own gift ID, name, price, quantity and total.
    await b2026Page.evaluate(() => {
      window.__swapTileUnit('gift-id-33988', '1电池');
      const panel = document.querySelector('.gift-sender-panel');
      const input = panel.querySelector('input');
      panel.insertAdjacentHTML('afterbegin', '<span class="gift-name"></span> <span class="gift-price"></span> <span class="gift-total"></span>');
      const tiles = [...document.querySelectorAll('.gift-item')];
      let active = null;
      const paint = tile => {
        panel.dataset.giftId = [...tile.classList].find(c => c.startsWith('gift-id-')).slice(8);
        panel.querySelector('.gift-name').textContent = tile.dataset.name;
        panel.querySelector('.gift-price').textContent = tile.dataset.unit + '电池';
        panel.querySelector('.gift-total').textContent = '合计：' + Number(input.value) * Number(tile.dataset.unit) + '电池';
      };
      for (const tile of tiles) tile.addEventListener('mouseenter', () => {
        active = tile;
        input.value = window.__panelStartValue || '1';
        paint(tile);
      });
      input.addEventListener('input', () => {
        active.classList.add('mouse-in'); // stable, explicitly bound fixture variant
        paint(active);
        switch (window.__panelCase) {
          case 'stale-after-blur':
            active.classList.remove('mouse-in');
            paint(tiles[0]); break;
          case 'wrong-id': panel.dataset.giftId = '36333'; break;
          case 'wrong-name': panel.querySelector('.gift-name').textContent = '另一件礼物'; break;
          case 'wrong-price': panel.querySelector('.gift-price').textContent = '2电池'; break;
          case 'wrong-total': panel.querySelector('.gift-total').textContent = '合计：4电池'; break;
          case 'wrong-quantity': input.value = '2'; paint(active); break;
          case 'readonly-input': input.readOnly = true; break;
        }
      });
    });
    const boundOffers = await scan(b2026Page, () => true);
    assert.equal(boundOffers[1].mode, 'tile-panel');
    assert.equal(boundOffers[1].supportsQty, true);
    const sendPanel = (target = b2026Page, quantity = 3) => deliver(target, {
      kind: 'gift', name: '人气票', unit: 1, quantity, deadline: Date.now() + 5000,
    }, () => true, boundOffers, b2026Page);
    assert.equal(await sendPanel(), 'submitted');
    for (const scenario of ['stale-after-blur', 'wrong-id', 'wrong-name', 'wrong-price', 'wrong-total', 'wrong-quantity', 'readonly-input']) {
      await b2026Page.evaluate(s => { window.__panelCase = s; }, scenario);
      assert.equal(await sendPanel(), 'blocked', scenario);
    }
    await b2026Page.evaluate(() => {
      window.__panelCase = '';
      document.querySelector('.custom-feed-input').readOnly = false;
    });
    assert.equal(await sendPanel(mutateBeforeCommit(b2026Page, () => {
      const panel = document.querySelector('.gift-sender-panel');
      panel.dataset.giftId = '36333';
      panel.querySelector('.gift-name').textContent = '才艺盲盒';
      panel.querySelector('.gift-price').textContent = '250电池';
    })), 'blocked', 'panel switched on last commit hop');
    assert.deepEqual((await b2026Page.evaluate(() => window.__b2026.sent)).slice(bState.sent.length),
      [{ via: 'panel', name: '人气票', qty: 3 }], 'only the fully bound batch was clicked once');

    // A generic tile control beside editable panel quantity is not an
    // independently fixed single. It must not be clicked with a stale count.
    const oneTile = b2026Page.locator('.gift-id-33988 .user-click-send-area');
    const panelInput = b2026Page.locator('.custom-feed-input');
    const oneClicks = () => b2026Page.evaluate(() => window.__b2026.sent.length);
    let clicksBefore = await oneClicks();
    await oneTile.evaluate(el => { el.querySelector('div').textContent = '投喂'; });
    await b2026Page.evaluate(() => { window.__panelStartValue = '7'; });
    assert.equal(await sendPanel(b2026Page, 1), 'blocked', 'generic one-item action with stale panel count');
    assert.equal(await oneClicks(), clicksBefore, 'neither generic tile nor custom panel clicked');
    assert.equal(await panelInput.inputValue(), '7', 'one item must be proven, not by resetting the stale count');

    await b2026Page.evaluate(() => { window.__panelStartValue = '1'; });
    assert.equal(await sendPanel(b2026Page, 1), 'submitted', 'already bound panel quantity equals one');
    assert.deepEqual(await b2026Page.evaluate(() => window.__b2026.sent.at(-1)),
      { via: 'panel', name: '人气票', qty: 1 });

    clicksBefore = await oneClicks();
    assert.equal(await sendPanel(mutateBeforeCommit(b2026Page, () => {
      document.querySelector('.custom-feed-input').value = '7';
      document.querySelector('.gift-sender-panel .gift-total').textContent = '合计：7电池';
    }), 1), 'blocked', 'generic control must recheck bound count at last hop');
    assert.equal(await oneClicks(), clicksBefore);

    // The action control and its containing control may explicitly carry a
    // conflicting quantity even while the bound input and total look right.
    const panelButton = b2026Page.locator('.custom-feed-button');
    await panelButton.evaluate(el => { el.dataset.quantity = '2'; });
    assert.equal(await sendPanel(b2026Page, 1), 'blocked', 'generic button metadata conflicts with requested one');
    assert.equal(await oneClicks(), clicksBefore);
    await panelButton.evaluate(el => { el.dataset.quantity = '1.0'; });
    assert.equal(await sendPanel(b2026Page, 1), 'blocked', 'non-integer-format metadata cannot authorize one');
    assert.equal(await oneClicks(), clicksBefore);
    await panelButton.evaluate(el => { el.dataset.quantity = '1'; });
    assert.equal(await sendPanel(b2026Page, 1), 'submitted', 'matching one-item metadata');
    assert.deepEqual(await b2026Page.evaluate(() => window.__b2026.sent.at(-1)),
      { via: 'panel', name: '人气票', qty: 1 });

    await panelButton.evaluate(el => {
      el.dataset.quantity = '3';
      const wrapper = document.createElement('div');
      wrapper.setAttribute('role', 'button');
      wrapper.dataset.count = '3';
      el.before(wrapper);
      wrapper.append(el);
    });
    clicksBefore = await oneClicks();
    for (const count of ['4', 'unknown']) {
      await b2026Page.evaluate(value => { window.__commitPanelCount = value; }, count);
      assert.equal(await sendPanel(mutateBeforeCommit(b2026Page, () => {
        document.querySelector('.custom-feed-button').parentElement.dataset.count = window.__commitPanelCount;
      })), 'blocked', 'final-hop ancestor metadata: ' + count);
      assert.equal(await oneClicks(), clicksBefore);
      await panelButton.evaluate(el => { el.parentElement.dataset.count = '3'; });
    }
    assert.equal(await sendPanel(), 'submitted', 'matching button and ancestor metadata for a batch');
    assert.deepEqual(await b2026Page.evaluate(() => window.__b2026.sent.at(-1)),
      { via: 'panel', name: '人气票', qty: 3 });
    await panelButton.evaluate(el => {
      delete el.dataset.quantity;
      el.parentElement.replaceWith(el);
    });

    await b2026Page.evaluate(() => { window.__panelStartValue = '7'; });
    await oneTile.evaluate(el => { el.querySelector('div').textContent = '投喂1个'; });
    assert.equal(await sendPanel(b2026Page, 1), 'submitted', 'independently fixed one-item button');
    assert.deepEqual(await b2026Page.evaluate(() => window.__b2026.sent.at(-1)),
      { via: 'tile', name: '人气票', qty: 1 });

    clicksBefore = await oneClicks();
    await oneTile.evaluate(el => { el.dataset.quantity = '7'; });
    assert.equal(await sendPanel(b2026Page, 1), 'blocked', 'visible fixed label contradicts button quantity');
    assert.equal(await oneClicks(), clicksBefore);
    await oneTile.evaluate(el => { delete el.dataset.quantity; });
    await b2026Page.evaluate(() => { delete window.__panelStartValue; });

    // Nested preset/control names must be checked, not just the word on a child.
    const giftOne = (list = b2026Offers, cost = 1) => deliver(b2026Page, {
      kind: 'gift', name: '粉丝团灯牌', unit: cost, quantity: 1, deadline: Date.now() + 5000,
    }, () => true, list);
    const footer = b2026Page.locator('.gift-id-31164 .bottom-btn-section');
    const savedFooter = await footer.innerHTML();
    for (const parentLabel of ['10个', '100个', '520个', '充值', '支付']) {
      await footer.evaluate((el, label) => {
        el.innerHTML = '<button><span class="user-click-send-area">投喂1个</span></button>';
        const b = el.querySelector('button');
        b.setAttribute('aria-label', label);
        b.onclick = () => { window.__presetClicked = true; };
      }, parentLabel);
      assert.equal(await giftOne(), 'blocked', 'ancestor: ' + parentLabel);
    }
    await footer.evaluate(el => {
      el.innerHTML = '<button aria-label="赠送">10个 <span class="user-click-send-area">投喂1个</span></button>';
      el.querySelector('button').onclick = () => { window.__presetClicked = true; };
    });
    assert.equal(await giftOne(), 'blocked', 'complete ancestor text contradicts clean aria name');
    await footer.evaluate(el => { el.innerHTML = '<div><span>赠送</span></div>'; });
    assert.equal(await giftOne(), 'blocked', 'unmarked span is not a send control');
    assert.notEqual(await b2026Page.evaluate(() => window.__presetClicked), true);
    await footer.evaluate((el, html) => { el.innerHTML = html; }, savedFooter);

    // The scanner and the final commit both use the same decimal parser.
    await b2026Page.evaluate(() => window.__swapTileUnit('gift-id-31164', '0.5万电池'));
    const decimalOffers = await scan(b2026Page, () => true);
    assert.equal(decimalOffers.find(x => x.name === '粉丝团灯牌')?.unit, 5000);
    await footer.evaluate(el => {
      el.querySelector('.user-click-send-area').onclick = () => { window.__decimalClicks = (window.__decimalClicks || 0) + 1; };
    });
    assert.equal(await giftOne(decimalOffers, 5000), 'submitted');
    const tile = b2026Page.locator('.gift-id-31164');
    await tile.evaluate(el => {
      // An explicitly invalid candidate cannot be masked by a valid one.
      el.insertAdjacentHTML('beforeend', '<span class="gift-price dirty">0.00001万电池</span>');
    });
    assert.equal((await scan(b2026Page, () => true)).some(x => x.name === '粉丝团灯牌'), false);
    assert.equal(await giftOne(decimalOffers, 5000), 'blocked');
    await tile.evaluate(el => {
      el.querySelector('.dirty').remove();
      el.querySelectorAll('.panel-price').forEach(n => n.classList.remove('panel-price'));
      el.insertAdjacentHTML('beforeend', '<span class="dirty">0.5电池</span>');
    });
    assert.equal((await scan(b2026Page, () => true)).some(x => x.name === '粉丝团灯牌'), false, 'invalid bounded fallback candidate is not filtered away');
    assert.equal(await giftOne(decimalOffers, 5000), 'blocked');
    await tile.evaluate(el => {
      el.querySelector('.dirty').remove();
      el.insertAdjacentHTML('beforeend', '<aside class="wallet"><span>12345电池</span></aside>');
    });
    const scoped = (await scan(b2026Page, () => true)).find(x => x.name === '粉丝团灯牌');
    assert.equal(scoped?.unit, 5000, 'do not mix wallet/other descendant text into a unit price');
    for (const raw of ['1.2.3电池', '0电池', '100000000电池', '10000万电池']) {
      await tile.evaluate((el, raw) => {
        for (const n of el.querySelectorAll('.info > div,.hover-price')) n.textContent = raw;
      }, raw);
      assert.equal((await scan(b2026Page, () => true)).some(x => x.name === '粉丝团灯牌'), false, raw);
    }
    assert.equal(await b2026Page.evaluate(() => window.__decimalClicks), 1);
  } finally {
    await b2026Page.close().catch(() => {});
  }

  console.log('outputs.test.mjs 测试成功');
} finally {
  if (page) {
    await page.close().catch(() => {});
  }
  if (browser) {
    await browser.close();
  }
}
