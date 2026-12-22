import assert from 'node:assert/strict';
import { chromium } from 'playwright-core';
import { scan as scanInReader, deliver as deliverFromReader, lockPageAccount, samePageAccount } from './outputs.mjs';

const TARGET_URL = 'https://live.bilibili.com/12345';

// No live origin is permitted: intercepted fixture documents only; block
// service workers, browser background networking and external DNS resolution.
const offlineArgs = ['--disable-background-networking', '--proxy-server=http://127.0.0.1:9', '--host-resolver-rules=MAP * ~NOTFOUND'];
const profile = '<header><a class="header-entry-avatar" href="https://space.bilibili.com/700001">合成账号</a></header>';
const fixtureRooms = new Map([[TARGET_URL, '12345'], ['https://live.bilibili.com/998877', '998877'],
  ['https://live.bilibili.com/900000000000000123', '900000000000000123']]);
const roomEvidence = id => '<script>window.BilibiliLive={ROOMID:' + JSON.stringify(id) + '}</script>';
function fixtureProof(mousePage) {
  // Synthetic producers supply the same positive canonical-room contract as Reader.
  const topUrl = mousePage.url(), roomId = fixtureRooms.get(topUrl);
  assert.ok(roomId, 'only intercepted fixture documents may be used');
  return {topUrl, target: roomId, roomId};
}
async function withFixtureAccount(target, proof, run) {
  const account = await lockPageAccount(target, proof);
  assert.ok(account, 'fixture has a positive account binding');
  try { return await run(account); } finally { await account.dispose(); }
}
function scan(target, active, mousePage = target) {
  const proof = fixtureProof(mousePage);
  return withFixtureAccount(target, proof, account => scanInReader(target, active, mousePage, proof, account, () => {}));
}
function deliver(target, action, current, offers, mousePage = target, proof = fixtureProof(mousePage)) {
  proof ||= fixtureProof(mousePage);
  return withFixtureAccount(target, proof,
    account => deliverFromReader(target, action, current, offers, mousePage, proof, account, () => {}));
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
  const mutateBeforeCommit = (page, mutate, argument, observed) => new Proxy(page, {
    get(target, key) {
      if (key === 'evaluate') return async (fn, arg) => {
        if (arg?.commit || arg?.op === 'chat') {
          await target.evaluate(mutate, argument);
          observed?.();
        }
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

  // Count actual click events in the fixture, not only submissions accepted by
  // its mock handler (a wrong target could have no handler at all).
  let p0Blocked = 0, p0Positive = 0;
  async function clickCounter(p) {
    await p.evaluate(() => {
      window.__p0Clicks = 0;
      document.addEventListener('click', () => ++window.__p0Clicks, true);
    });
    return () => p.evaluate(() => window.__p0Clicks);
  }
  async function blockedWithoutClick(label, send, clicks) {
    const before = await clicks();
    assert.equal(await send(), 'blocked', label);
    assert.equal(await clicks(), before, label + ': zero clicks');
    ++p0Blocked;
  }
  async function blockedAtCommit(label, p, send, clicks, mutate, arg) {
    let ran = 0;
    await blockedWithoutClick(label, () => send(mutateBeforeCommit(p, mutate, arg, () => ++ran)), clicks);
    assert.equal(ran, 1, label + ': reached final guard');
  }
  async function acceptedOnce(label, send, clicks) {
    const before = await clicks();
    assert.equal(await send(), 'submitted', label);
    assert.equal(await clicks(), before + 1, label + ': exactly one fixture click');
    ++p0Positive;
  }

  // Reuse the intercepted legacy document, but start with fresh mock state.
  await page.goto(TARGET_URL);
  const legacyClicks = await clickCounter(page);
  await page.evaluate(() => {
    window.__p0Card = 'editable';
    const card = document.querySelector('.gift-card');
    card.querySelector('input').addEventListener('input', () => {
      if (window.__p0Card === 'id-after-fill') card.dataset.giftId = '511';
    });
    for (const [i, tile] of [...document.querySelectorAll('.gift-item')].entries()) {
      tile.addEventListener('mouseenter', () => {
        const mode = window.__p0Card;
        card.querySelector('input').hidden = mode === 'fixed' || mode === 'no-input' || mode === 'hide-qty';
        if (mode === 'fixed') card.querySelector('button').textContent = '赠送1个';
        if (mode === 'with-id') card.dataset.giftId = String(510 + i);
        else delete card.dataset.giftId;
      });
    }
  });
  const cardCase = val => page.evaluate(v => { window.__p0Card = v; }, val);
  const legacy = await scan(page, () => true);
  const legacyOne = (target = page, list = legacy, quantity = 1) => deliver(target, {
    kind: 'gift', name: '辣条', unit: 10, quantity, deadline: Date.now() + 5000,
  }, () => true, list, page);
  const cardInput = page.locator('.gift-card input');
  for (const fixed of [false, true]) {
    await blockedAtCommit('legacy input disappears; button fixed=' + fixed, page, legacyOne, legacyClicks, fixed => {
      const card = document.querySelector('.gift-card');
      card.querySelector('input').hidden = true;
      if (fixed) card.querySelector('button').textContent = '赠送1个';
    }, fixed);
    assert.equal(await cardInput.inputValue(), '1', 'the hidden DOM value was retained');
    await cardInput.evaluate(el => { el.hidden = false; });
  }
  await blockedAtCommit('visible legacy input plus fixed-one button', page, legacyOne, legacyClicks, () => {
    document.querySelector('.gift-card button').textContent = '赠送1个';
  });
  const appendCardTotal = html => document.querySelector('.gift-card').insertAdjacentHTML('beforeend', html);
  for (const html of [
    '<div class="p0 gift-total">总价：20电池</div>',
    '<div class="p0">总额：暂不可用</div>',
    '<div class="p0" data-gift-total="">10电池</div>',
    '<div class="p0" data-gift-total="20">10电池</div>',
    '<div class="p0 gift-total"></div>',
    '<svg class="p0 gift-total"><text>总额：暂不可用</text></svg>',
    '<div class="p0" data-gift-total="10">未知</div>',
    '<div class="p0 gift-info-panel"><span data-gift-total="20"></span></div>',
    '<div class="p0 gift-info-panel"><span class="gift-total">11电池</span></div>',
  ]) {
    await blockedAtCommit('legacy total ' + html, page, legacyOne, legacyClicks, appendCardTotal, html);
    await page.locator('.gift-card .p0').evaluate(e => e.remove());
  }
  await acceptedOnce('valid attribute-only total on a child', () => legacyOne(mutateBeforeCommit(page,
    appendCardTotal, '<div class="p0" data-gift-total="10"></div>')), legacyClicks);
  await page.locator('.gift-card .p0').evaluate(e => e.remove());
  await acceptedOnce('matching total inside presentation-only legacy wrapper', () => legacyOne(mutateBeforeCommit(
    page, appendCardTotal, '<div class="p0 gift-info-panel"><span data-gift-total="10"></span></div>')), legacyClicks);
  await page.locator('.gift-card .p0').evaluate(e => e.remove());
  await acceptedOnce('valid attribute-only total on owner', () => legacyOne(mutateBeforeCommit(page, () => {
    document.querySelector('.gift-card').dataset.giftTotal = '10';
  })), legacyClicks);
  await page.locator('.gift-card').evaluate(e => { delete e.dataset.giftTotal; });
  const ownerUnit = n => {
    const card = document.querySelector('.gift-card');
    card.dataset.giftTotal = '20';
    window.__p0Unit = document.createTextNode('单价：' + n + '电池'); card.append(window.__p0Unit);
  };
  const resetUnit = () => page.evaluate(() => {
    delete document.querySelector('.gift-card').dataset.giftTotal;
    window.__p0Unit.remove(); delete window.__p0Unit;
  });
  await acceptedOnce('owner total and separately labeled direct unit both agree',
    () => legacyOne(mutateBeforeCommit(page, ownerUnit, 10), legacy, 2), legacyClicks);
  await resetUnit();
  await blockedAtCommit('conflicting direct unit next to owner total', page, t => legacyOne(t, legacy, 2),
    legacyClicks, ownerUnit, 11);
  await resetUnit();
  await blockedAtCommit('owner attribute and second total conflict', page, legacyOne, legacyClicks, () => {
    const card = document.querySelector('.gift-card');
    card.dataset.giftTotal = '10';
    card.insertAdjacentHTML('beforeend', '<div class="p0 gift-total">11电池</div>');
  });
  await page.locator('.gift-card').evaluate(e => { delete e.dataset.giftTotal; e.querySelector('.p0').remove(); });
  await acceptedOnce('legacy quantity and total both equal two at commit', () => legacyOne(
    mutateBeforeCommit(page, appendCardTotal, '<div class="p0 gift-total">总价：20电池</div>'), legacy, 2), legacyClicks);
  await page.locator('.gift-card .p0').evaluate(e => e.remove());

  await cardCase('fixed');
  const fixedCard = await scan(page, () => true);
  assert.equal(fixedCard.find(x => x.name === '辣条')?.supportsQty, false);
  await acceptedOnce('unique explicitly fixed-one legacy button', () => legacyOne(page, fixedCard), legacyClicks);
  await cardCase('no-input');
  await blockedWithoutClick('generic legacy button without count', () => legacyOne(page, fixedCard), legacyClicks);
  assert.deepEqual(await scan(page, () => true), []);
  await cardCase('fixed');
  await blockedWithoutClick('scan had a count; pre-fill quote is now fixed-one', () => legacyOne(page, legacy), legacyClicks);

  // P0-1: Hidden/replaced legacy qty input with an unrelated editable input must never match.
  await cardCase('hide-qty');
  for (const extraHtml of [
    '<input class="p0-other" type="text" value="1" />',
    '<input class="p0-other" type="number" value="1" />',
    '<input class="p0-other gift-note-input" type="text" placeholder="留言" value="1" />',
    '<input class="p0-other" type="text" name="account" value="1" />',
    '<input class="p0-other gift-qty-input" type="search" value="1" />',
    '<input class="p0-other gift-qty-input" type="text" placeholder="备注" value="1" />',
  ]) {
    await page.evaluate(html => {
      const card = document.querySelector('.gift-card');
      card.querySelector('.gift-qty-input').hidden = true;
      card.insertAdjacentHTML('beforeend', html);
    }, extraHtml);
    assert.deepEqual(await scan(page, () => true), [], 'unrelated input must not pass scan: ' + extraHtml);
    await blockedWithoutClick('unrelated input replaces hidden qty: ' + extraHtml,
      () => legacyOne(page, legacy, 2), legacyClicks);
    await page.evaluate(() => {
      const card = document.querySelector('.gift-card');
      card.querySelector('.p0-other')?.remove();
    });
  }
  await cardCase('editable');
  await page.evaluate(() => {
    const card = document.querySelector('.gift-card');
    card.querySelector('.gift-qty-input').hidden = false;
    card.querySelector('button').textContent = '赠送';
  });
  await acceptedOnce('verified legacy qty input accepts quantity 2', () => legacyOne(page, legacy, 2), legacyClicks);
  await blockedAtCommit('swapped qty DOM element between fill and commit', page, t => legacyOne(t, legacy, 2),
    legacyClicks, () => {
      const card = document.querySelector('.gift-card');
      const oldInput = card.querySelector('.gift-qty-input');
      const replacement = oldInput.cloneNode(true);
      replacement.value = oldInput.value;
      window.__savedQtyInput = oldInput;
      oldInput.replaceWith(replacement);
    });
  await page.evaluate(() => {
    const card = document.querySelector('.gift-card');
    if (window.__savedQtyInput) {
      card.querySelector('.gift-qty-input').replaceWith(window.__savedQtyInput);
      delete window.__savedQtyInput;
    }
  });

  await cardCase('with-id');
  const cardIdOnly = await scan(page, () => true);
  assert.equal(cardIdOnly.find(x => x.name === '辣条')?.giftId, '511', 'retain the ID from the card itself');
  const onlyId = target => legacyOne(target, cardIdOnly);
  await acceptedOnce('card-only ID remains verified', () => onlyId(page), legacyClicks);
  const changeCardId = value => {
    const card = document.querySelector('.gift-card');
    if (card.dataset.giftId !== '511') throw new Error('fixture did not acquire the expected ID');
    if (value) card.dataset.giftId = value;
    else delete card.dataset.giftId;
  };
  await blockedAtCommit('ID first seen at pre-fill disappears at commit', page, legacyOne, legacyClicks, changeCardId, '');
  for (const newId of ['', '512']) {
    await blockedAtCommit('card-only ID lost/changed: ' + newId, page, onlyId, legacyClicks, changeCardId, newId);
  }
  await cardCase('id-after-fill');
  const afterFillOnly = target => legacyOne(target, legacy, 2);
  for (const newId of ['', '512']) {
    await blockedAtCommit('ID first seen after filling count is lost/changed: ' + newId,
      page, afterFillOnly, legacyClicks, changeCardId, newId);
  }
  await acceptedOnce('ID first seen after filling count remains stable', () => afterFillOnly(page), legacyClicks);
  await cardCase('editable');
  await blockedWithoutClick('scanned card-only ID missing already at pre-fill', () => onlyId(page), legacyClicks);
  await cardCase('with-id');
  await page.locator('.gift-item').nth(1).evaluate(el => { el.dataset.giftId = '511'; });
  const bothIds = await scan(page, () => true);
  assert.equal(bothIds.find(x => x.name === '辣条')?.giftId, '511');
  await cardCase('id-after-fill');
  const tileIdOnly = await scan(page, () => true);
  await blockedAtCommit('ID on tile cannot mask the new card ID source lost after fill',
    page, t => legacyOne(t, tileIdOnly, 2), legacyClicks, changeCardId, '');
  await cardCase('with-id');
  for (const selector of ['.gift-card', '.gift-item[data-index="1"]']) {
    await blockedAtCommit('one ID source may not mask another: ' + selector,
      page, t => legacyOne(t, bothIds), legacyClicks, sel => { delete document.querySelector(sel).dataset.giftId; }, selector);
  }

  // Reuse exactly one opaque account binding across several real output
  // calls. Change only the synthetic DOM; intercepted documents have no I/O.
  for (const scenario of ['replaces-at-commit', 'vanishes-at-commit', 'changes-after-click']) {
    await page.goto(TARGET_URL);
    const accountClicks = await clickCounter(page);
    const proof = fixtureProof(page);
    const offers = await scan(page, () => true);
    await withFixtureAccount(page, proof, async account => {
      assert.doesNotMatch(JSON.stringify(await account.jsonValue()), /700001|700002|account|doc/i);
      const outcomes = [];
      let revoked = false, changes = 0;
      const lost = () => { revoked = true; ++changes; };
      const active = () => !revoked;
      const runGift = target => deliverFromReader(target, {
        kind: 'gift', name: '辣条', unit: 10, quantity: 1, deadline: Date.now() + 5000,
      }, active, offers, page, proof, account, lost);
      assert.equal(await samePageAccount(page, account), true);
      assert.deepEqual(await scanInReader(page, active, page, proof, account, lost), offers);
      outcomes.push(await runGift(page));
      assert.equal(outcomes[0], 'submitted', scenario);
      assert.equal(await accountClicks(), 1);
      if (scenario === 'changes-after-click') {
        await page.evaluate(() => {
          document.querySelector('.gift-card button').addEventListener('click', () => {
            document.querySelector('header a').href = 'https://space.bilibili.com/700002';
          }, {once: true});
        });
        outcomes.push(await runGift(page));
        assert.equal(outcomes.at(-1), 'unknown', scenario);
        assert.equal(await accountClicks(), 2, 'do not retry after the fixture click');
      } else {
        let commits = 0;
        const transient = new Proxy(page, {
          get(target, key) {
            if (key === 'evaluate') return async (fn, args) => {
              if (!args?.commit) return target.evaluate(fn, args);
              ++commits;
              await target.evaluate(v => {
                const link = document.querySelector('header a');
                if (v === 'replaces-at-commit') link.href = 'https://space.bilibili.com/700002';
                else link.hidden = true;
              }, scenario);
              // Restore before the outer caller sees the refused result.
              try { return await target.evaluate(fn, args); }
              finally { await target.evaluate(() => {
                const link = document.querySelector('header a');
                link.hidden = false; link.href = 'https://space.bilibili.com/700001';
              }); }
            };
            const v = target[key];
            return typeof v === 'function' ? v.bind(target) : v;
          },
        });
        outcomes.push(await runGift(transient));
        assert.equal(commits, 1, 'the same-call account guard was reached');
        assert.equal(outcomes.at(-1), 'blocked', scenario);
        assert.equal(await accountClicks(), 1, 'zero extra clicks after the refusal');
        assert.equal(await samePageAccount(page, account), true, 'old ID returned before a subsequent poll');
      }
      assert.equal(changes, 1, 'the account-loss event is not swallowed by the output guard');
      assert.equal(await runGift(page), 'blocked');
      assert.deepEqual(await scanInReader(page, active, page, proof, account, lost), []);
      assert.equal(await accountClicks(), scenario === 'changes-after-click' ? 2 : 1);
    });
  }
  await page.goto(TARGET_URL);
  const deadlineClicks = await clickCounter(page);
  const deadlineProof = fixtureProof(page);
  const deadlineOffers = await scan(page, () => true);
  await withFixtureAccount(page, deadlineProof, async account => {
    for (const kind of ['chat', 'gift']) {
      let reached = 0;
      const late = new Proxy(page, {
        get(target, key) {
          if (key === 'evaluate') return async (fn, args) => {
            if (!args?.commit && args?.op !== 'chat') return target.evaluate(fn, args);
            await target.evaluate(deadline => {
              const avatar = document.querySelector('header a');
              const measure = avatar.getBoundingClientRect, now = Date.now;
              let reads = 0;
              avatar.getBoundingClientRect = function () { ++reads; return measure.call(this); };
              Date.now = () => reads >= 2 ? deadline : deadline - 1;
              window.__restoreDeadlineClock = () => {
                Date.now = now;
                delete avatar.getBoundingClientRect;
                delete window.__restoreDeadlineClock;
                return reads;
              };
            }, args.expected.deadline);
            try { return await target.evaluate(fn, args); }
            finally { reached = await target.evaluate(() => window.__restoreDeadlineClock()); }
          };
          const v = target[key];
          return typeof v === 'function' ? v.bind(target) : v;
        },
      });
      const payload = kind === 'chat' ? {text:'合成截止时间'} : {name:'辣条',unit:10,quantity:1};
      let lost = 0;
      assert.equal(await deliverFromReader(late, {kind, ...payload, deadline:Date.now() + 5000},
        () => true, deadlineOffers, page, deadlineProof, account, () => ++lost), 'blocked', kind);
      assert.equal(reached, 2, 'time expired during the last account check in the renderer');
      assert.equal(lost, 0, 'an expired command is not an account change');
      assert.equal(await deadlineClicks(), 0, 'the final deadline does not authorize a click');
    }
  });
  console.log('P1 output fixtures: two final account refusals and two expired actions made zero clicks; one synthetic click retained as unknown.');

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

    await modernPage.evaluate(() => {
      window.__modernState.failGiftToast = false;
      document.getElementById('toast').style.display = 'none';
      document.querySelector('#g-blind .panel-price').textContent = '1电池';
    });
    const tileClicks = await clickCounter(modernPage);
    const noIds = await scan(modernPage, () => true);
    assert.equal(noIds.length, 2);
    assert.ok(noIds.every(o => !o.giftId && o.unit === 1), 'same-priced tiles have no ID');
    const tileOne = target => deliver(target, {
      kind: 'gift', name: '人气票', unit: 1, quantity: 1, deadline: Date.now() + 5000,
    }, () => true, noIds, modernPage);
    const appendTileTotal = html => document.querySelector('#g-pop').insertAdjacentHTML('beforeend', html);
    for (const html of ['<div class="p0 total-price">2电池</div>', '<div class="p0">总计：未知</div>']) {
      await blockedAtCommit('tile total ' + html, modernPage, tileOne, tileClicks, appendTileTotal, html);
      await modernPage.locator('#g-pop .p0').evaluate(el => el.remove());
    }
    await acceptedOnce('visible tile name and matching total', () => tileOne(mutateBeforeCommit(modernPage,
      appendTileTotal, '<div class="p0 total-price">合计：1电池</div>')), tileClicks);
    await modernPage.locator('#g-pop .p0').evaluate(el => el.remove());
    for (const kind of ['attribute-only', 'label-opacity', 'ancestor-opacity', 'child-opacity', 'transparent-ink']) {
      await blockedAtCommit('no ID: unpainted live name (' + kind + ')', modernPage, tileOne, tileClicks, kind => {
        const tile = document.getElementById('g-pop'), label = tile.querySelector('.gift-label');
        if (kind === 'attribute-only') { tile.dataset.giftName = '人气票'; label.hidden = true; }
        if (kind === 'label-opacity') label.style.opacity = '0';
        if (kind === 'ancestor-opacity') {
          const wrap = document.createElement('div');
          wrap.className = 'p0-noink'; wrap.style.opacity = '0'; label.before(wrap); wrap.append(label);
        }
        if (kind === 'child-opacity') label.innerHTML = '<span style="opacity:0">人气票</span>';
        if (kind === 'transparent-ink') label.style.color = 'transparent';
      }, kind);
      await modernPage.locator('#g-pop').evaluate(tile => {
        const label = tile.querySelector('.gift-label'), wrap = tile.querySelector('.p0-noink');
        if (wrap) wrap.replaceWith(label);
        delete tile.dataset.giftName; label.hidden = false;
        label.style.opacity = ''; label.style.color = ''; label.textContent = '人气票';
      });
    }
    await acceptedOnce('no ID: visible name split between two painted spans', () => tileOne(mutateBeforeCommit(
      modernPage, () => { document.querySelector('#g-pop .gift-label').innerHTML = '<span>人气</span><span>票</span>'; })), tileClicks);
    await blockedAtCommit('reordered equal-price tile with hidden name and no stable ID', modernPage,
      tileOne, tileClicks, () => {
        const old = document.getElementById('g-pop'), replacement = document.getElementById('g-blind');
        replacement.before(old);
        old.classList.remove('hovered', 'mouse-in');
        replacement.classList.add('hovered', 'mouse-in');
        replacement.querySelector('.gift-label').hidden = true;
      });
    assert.deepEqual(await modernPage.evaluate(() => {
      const atIndex = document.querySelectorAll('#gift-control-vm .gift-item')[1];
      return [atIndex.id, atIndex.querySelector('.gift-label').hidden, atIndex.querySelector('.panel-price').innerText];
    }), ['g-blind', true, '1电池']);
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

    const panelClicks = await clickCounter(b2026Page);
    const stableOne = target => deliver(target, {
      kind: 'gift', name: '粉丝团灯牌', unit: 1, quantity: 1, deadline: Date.now() + 5000,
    }, () => true, b2026Offers, b2026Page);
    const markUnpainted = mode => {
      const tile = document.querySelector('.gift-id-31164');
      tile.dataset.giftName = mode === 'conflict' ? '另一件' : '粉丝团灯牌';
      tile.querySelector('.gift-label').style.opacity = '0';
      if (mode === 'none') {
        tile.classList.remove('mouse-in');
        tile.querySelector('.bottom-btn-section').style.display = 'block';
      }
      if (mode === 'two') document.querySelector('.gift-id-33988').classList.add('mouse-in');
      const selected = document.querySelectorAll('.gift-item.mouse-in').length;
      if (selected !== ({none: 0, two: 2, conflict: 1, unique: 1})[mode]) throw new Error('bad selection fixture');
    };
    const resetMark = () => b2026Page.evaluate(() => {
      for (const el of document.querySelectorAll('.gift-item.mouse-in')) el.classList.remove('mouse-in');
      const tile = document.querySelector('.gift-id-31164');
      delete tile.dataset.giftName; tile.querySelector('.gift-label').style.opacity = '';
      tile.querySelector('.bottom-btn-section').style.display = '';
    });
    for (const mode of ['none', 'two', 'conflict']) {
      await blockedAtCommit('stable ID + unpainted name: ' + mode, b2026Page, stableOne, panelClicks, markUnpainted, mode);
      await resetMark();
    }
    await acceptedOnce('stable ID + unique hovering tile can use the matching pre-hover name', () => stableOne(
      mutateBeforeCommit(b2026Page, markUnpainted, 'unique')), panelClicks);
    await resetMark();
    for (const selector of ['.gift-id-33988', '.gift-sender-panel']) {
      await blockedAtCommit('bound panel rejects malformed total on ' + selector, b2026Page, sendPanel, panelClicks,
        sel => document.querySelector(sel).insertAdjacentHTML('beforeend', '<div class="p0">合计：未知</div>'), selector);
      await b2026Page.locator(selector + ' .p0').evaluate(el => el.remove());
    }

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
    await blockedWithoutClick('fixed-one panel shortcut cannot overrule visible total of seven',
      () => sendPanel(b2026Page, 1), panelClicks);
    await b2026Page.evaluate(() => { window.__panelStartValue = '1'; });
    await acceptedOnce('fixed-one shortcut with matching bound panel total',
      () => sendPanel(b2026Page, 1), panelClicks);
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

  console.log('P0 synthetic matrix: ' + p0Blocked + ' blocked with zero clicks; ' + p0Positive + ' valid with exactly one fixture click.');
  console.log('outputs.test.mjs 测试成功');
} finally {
  if (page) {
    await page.close().catch(() => {});
  }
  if (browser) {
    await browser.close();
  }
}
