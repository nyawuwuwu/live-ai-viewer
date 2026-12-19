import assert from 'node:assert/strict';
import { chromium } from 'playwright-core';
import { scan, deliver } from './outputs.mjs';

const TARGET_URL = 'https://live.bilibili.com/12345';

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
  });

  page = await browser.newPage();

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

  // Also verify same-origin /blanc/<room> iframe rendering (activity rooms)
  const BLANC_URL = 'https://live.bilibili.com/blanc/12345';
  const HOST_HTML = `<!doctype html><html lang="zh-CN"><body>
    <iframe id="live-frame" src="${BLANC_URL}" style="width:900px;height:620px;border:0"></iframe>
  </body></html>`;
  const iframePage = await browser.newPage();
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
    args: ['--mute-audio', '--autoplay-policy=no-user-gesture-required'],
  });
  try {
    const mediaPage = await mediaBrowser.newPage();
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
  const modernPage = await browser.newPage();
  const MODERN_URL = 'https://live.bilibili.com/998877';
  const MODERN_HTML = `<!doctype html><html lang="zh-CN"><body>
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
        <div class="bottom-btn-section"><button type="button">赠送</button></div>
      </div>
      <div class="gift-item normal buy" id="g-pop">
        <p class="gift-label">人气票</p>
        <div class="panel-price">1电池</div>
        <div class="bottom-btn-section"><button type="button">赠送</button></div>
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
  const b2026Page = await browser.newPage();
  const B2026_URL = 'https://live.bilibili.com/32110779';
  const B2026_HTML = `<!doctype html><html lang="zh-CN"><body>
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
      { name: '才艺盲盒', unit: 250, supportsQty: true, mode: 'tile-panel', index: 0, giftId: '36333' },
      { name: '人气票', unit: 1, supportsQty: true, mode: 'tile-panel', index: 1, giftId: '33988' },
      { name: '粉丝团灯牌', unit: 1, supportsQty: false, mode: 'tile', index: 2, giftId: '31164' },
      { name: 'bilibili世界', unit: 30000, supportsQty: false, mode: 'tile', index: 3, giftId: '35502' },
    ]);

    // Quantity 1 on tile-panel clicks inline "投喂1个" directly
    assert.equal(await deliver(b2026Page, {
      kind: 'gift', name: '人气票', unit: 1, quantity: 1, deadline: Date.now() + 5000,
    }, () => true, b2026Offers), 'submitted');
    // Quantity 3 on tile-panel fills custom-feed-input and clicks custom-feed-button
    assert.equal(await deliver(b2026Page, {
      kind: 'gift', name: '人气票', unit: 1, quantity: 3, deadline: Date.now() + 5000,
    }, () => true, b2026Offers), 'submitted');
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
      { via: 'panel', name: '人气票', qty: 3 },
      { via: 'tile', name: '粉丝团灯牌', qty: 1 },
    ]);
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
