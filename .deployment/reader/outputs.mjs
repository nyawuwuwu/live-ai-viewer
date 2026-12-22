// Only interact with visible controls in the same numeric live room. No payment flow.
const giftTiles = '#gift-control-vm .gift-item:visible, .gift-control-panel .gift-item:visible, .gift-panel .gift-item:visible, .gift-list .gift-item:visible'
const rawGiftTiles = '#gift-control-vm .gift-item, .gift-control-panel .gift-item, .gift-panel .gift-item, .gift-list .gift-item'
const cards = '.gift-card,.gift-detail,.gift-panel-popover,.gift-info-panel,.gift-hover-panel,.gift-popup,.gift-panel-card,.gift-detail-panel,.gift-select-panel,.gift-item-panel,.gift-info-container,.gift-tip,.gift-popover,.gift-tooltip,.gift-panel-detail,.gift-popover-panel,.gift-batch-panel,.gift-send-panel,.gift-hover-card'
const chatAreas = '#chat-control-panel-vm, .chat-control-panel, .chat-input-ctnr, .chat-input-container, .chat-input-panel'
const senderPanelSel = '#gift-control-vm .gift-sender-panel, .gift-sender-panel'
const toastErrors = '.link-toast.error:visible, .live-toast.error:visible, .bili-toast:visible, .link-toast:visible'
const toastErrorRe = /不足|充值|失败|登录|频繁|上限|禁言|敏感|屏蔽|验证|异常|限制|请先/
const wait = ms => new Promise(resolve => setTimeout(resolve, ms))
const ACCOUNT_CHANGED = 'account_changed'

async function hasErrorToast(target) {
  const texts = await target.locator(toastErrors).allInnerTexts()
  return texts.some(t => toastErrorRe.test(t || '')) ||
    (await target.locator('.link-toast.error:visible,.live-toast.error:visible').count()) > 0
}

const challenges = [
  '[role=dialog]', '.bl-dialog', '.pay-panel', '.recharge-panel', '.visitor-hint', '.unlogin-popover',
  '.geetest_panel', '.geetest_popup_box', '.geetest_captcha', '.geetest_boxShow', '.geetest_popup_ghost',
  '[class*="bili-verify"]', '.bili-captcha', 'iframe[src*="captcha"]', 'iframe[src*="geetest"]',
  '.login-panel-popover', '.passport-login-container', '.bili-mini-login-wrapper', '.bili-mini-content-wp',
  '[class*="login-modal"]', 'iframe[src*="passport.bilibili.com"]',
].join(',')
const profiles = 'header a.header-entry-avatar[href],.bili-header a.header-entry-avatar[href],#bili-header-container a.header-entry-avatar[href]'
const blockedControl = ':disabled,[disabled],[readonly],[inert],.disabled,[aria-disabled=true i],[aria-readonly=true i]'
const domOptions = { rawGiftTiles, cards, senderPanelSel, chatAreas, challenges, profiles, blockedControl }

// One serializable browser function: pre-hover read, quote and commit use the very
// same DOM evidence and price parser. Nothing is injected into a page global.
function inspectOutput({ op, rawGiftTiles, cards, senderPanelSel, chatAreas, challenges, profiles, blockedControl,
  targetUrl, proof, binding, tileIndex = -1, preTile, expected, button: chatButton, previousQuote,
  qtyBinding, bindQty = false, commit = false }) {
  // The same renderer-only account proof is used for polling and for the last
  // click guard. In particular, no UID or comparable fingerprint is serialized.
  if (op === 'account') return binding?.matches() === true
  if (binding && !binding.matches()) return 'account_changed'
  if (location.href !== targetUrl || !/^https:\/\/live\.bilibili\.com\/(?:blanc\/)?[1-9]\d{0,18}\/?(?:[?#]|$)/.test(targetUrl)) return null
  if (proof) {
    try {
      const numericId = x => /^[1-9]\d{0,18}$/.test(x ?? '')
      const claim = (w) => {
        const ids = new Set(), shorts = new Set()
        const addRoom = v => { const s = String(v ?? ''); if (numericId(s)) ids.add(s) }
        const addShort = (v, ref) => { const s = String(v ?? ''); if (numericId(s) && s !== String(ref ?? '')) shorts.add(s) }
        const m = w.__NEPTUNE_IS_MY_WAIFU__
        for (const row of [m?.roomInitRes?.data, m?.roomInfoRes?.data?.room_info]) {
          addRoom(row?.room_id); addShort(row?.short_id, row?.room_id)
        }
        if (w.BilibiliLive && typeof w.BilibiliLive === 'object') {
          addRoom(w.BilibiliLive.ROOMID); addShort(w.BilibiliLive.SHORT_ROOMID, w.BilibiliLive.ROOMID)
        }
        if (w.__STORE__?.baseInfoRoom && typeof w.__STORE__.baseInfoRoom === 'object') {
          addRoom(w.__STORE__.baseInfoRoom.roomID)
        }
        if (ids.size > 1 || shorts.size > 1) return { conflict: true }
        if (!ids.size) return { missing: true }
        return { room: [...ids][0], short: [...shorts][0] || '' }
      }
      const topPath = /^https:\/\/live\.bilibili\.com\/([1-9]\d{0,18})\/?(?:[?#]|$)/.exec(proof.topUrl || '')?.[1] || ''
      if (!topPath || window.top.location.href !== proof.topUrl) return null
      const host = claim(window.top), source = claim(window)
      if (!source.room || source.room !== proof.roomId) return null
      const matchesSource = id => Boolean(id) && (id === source.room || (Boolean(source.short) && id === source.short))
      if (!matchesSource(proof.target) || !matchesSource(topPath)) return null
      if (proof.activityShell) {
        const isAct = Boolean(window.top.__BILIACT_ENV__ || window.top.__BILIACT_PAGEINFO__ || window.top.__initialState)
        const childPath = /^https:\/\/live\.bilibili\.com\/blanc\/([1-9]\d{0,18})\/?(?:[?#]|$)/.exec(location.href)?.[1] || ''
        if (window === window.top || !host.missing || !isAct || !matchesSource(childPath) ||
            !window.frameElement || window.frameElement.tagName !== 'IFRAME') return null
      } else if (!host.room || host.room !== proof.roomId ||
          (proof.target !== host.room && proof.target !== host.short) ||
          (host.short && source.short && host.short !== source.short)) return null
    } catch { return null }
  }

  const visible = el => !!el && !!el.getClientRects().length &&
    el.ownerDocument.defaultView.getComputedStyle(el).visibility === 'visible'
  const onScreen = el => {
    const r = el.getBoundingClientRect(), view = el.ownerDocument.defaultView
    return r.width > 1 && r.height > 1 && r.right > 0 && r.bottom > 0 &&
      r.left < view.innerWidth && r.top < view.innerHeight &&
      el.checkVisibility({ opacityProperty: true, visibilityProperty: true })
  }
  const docs = window === window.top ? [document] : [document, window.top.document]
  const enabled = el => visible(el) && el.checkVisibility({ opacityProperty: true, visibilityProperty: true }) &&
    !el.disabled && !el.readOnly && !el.closest(blockedControl)
  const onTop = el => {
    const r = el.getBoundingClientRect()
    const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)
    return hit && el.contains(hit)
  }
  if (op === 'proof') return true
  if (op === 'bind' || op === 'ready' || op === 'chat' || binding || expected) {
    if (docs.some(doc => [...doc.querySelectorAll(challenges)].some(visible))) return null
    const editorSel = chatAreas.split(', ').map(area => area + ' textarea').join(', ')
    const editors = [...document.querySelectorAll(editorSel)].filter(onScreen)
    if (editors.length !== 1 || !enabled(editors[0])) return null
    if (op === 'bind') {
      // Only this closure retains an account identifier. The object sent as
      // an opaque handle cannot serialize either the identity or the documents.
      const source = document, host = docs.at(-1), account = uniqueAccount(docs)
      if (!account) return null
      return { matches(observed = account) {
        try {
          if (observed !== account || source !== document || host !== window.top.document) return false
          return uniqueAccount(docs) === account
        } catch { return false }
      } }
    }
    if (!binding) return null
    if (op === 'ready') return true
    if (op === 'chat') {
      const editor = editors[0]
      if (!chatButton?.isConnected || chatButton.ownerDocument !== document ||
          ![...document.querySelectorAll(chatAreas)].some(area => area.contains(editor) && area.contains(chatButton)) ||
          !enabled(chatButton) || !onTop(chatButton) || editor.value !== expected.text ||
          Date.now() >= expected.deadline) return null
      const text = chatButton.innerText.trim()
      const aria = chatButton.getAttribute('aria-label')?.trim()
      if ((text !== '发送' && !(chatButton.classList.contains('send-btn-wrapper') && text === '')) ||
          (aria && aria !== '发送')) return null
      if (!binding.matches()) return 'account_changed'
      if (Date.now() >= expected.deadline) return null
      chatButton.click()
      return true
    }
  }
  function uniqueAccount(documents) {
    const accounts = new Set()
    for (const doc of documents) {
      for (const link of [...doc.querySelectorAll(profiles)].filter(onScreen)) {
        try {
          const u = new URL(link.href)
          const id = u.pathname.match(/^\/([1-9]\d*)\/?$/)?.[1]
          if (u.origin === 'https://space.bilibili.com' && id && !u.username && !u.password) accounts.add(id)
        } catch { /* A malformed profile link isn't account evidence. */ }
      }
    }
    return accounts.size === 1 ? [...accounts][0] : ''
  }
  const giftOwner = cards + ',.gift-item,.gift-sender-panel'
  const owned = (root, sel) => [...root.querySelectorAll(sel)].filter(el => visible(el) && el.closest(giftOwner) === root)
  const nameSel = '.gift-label,.gift-name,.gift-title,[data-gift-name],.gift-info .name,.gift-info-name,.gift-detail-name'
  const totalSel = '.gift-total,.panel-total,.total-price,.gift-total-price,.gift-total-batteries,[data-gift-total]'
  const unitSel = '.panel-price,.gift-price,.unit-price,.gift-unit-price'
  const unique = xs => xs.length && xs[0] && xs.every(x => x === xs[0]) ? xs[0] : null
  function identity(root, panel = false) {
    const names = owned(root, nameSel + (panel ? ',.panel-title' : '')).flatMap(el =>
      [typeof el.innerText === 'string' ? el.innerText.trim() : '', el.getAttribute('data-gift-name')?.trim()].filter(Boolean))
    if (root.hasAttribute('data-gift-name')) names.push(root.getAttribute('data-gift-name').trim())
    const ids = [...root.classList].filter(c => c.startsWith('gift-id-')).map(c => c.slice(8))
    if (root.hasAttribute('data-gift-id')) ids.push(root.getAttribute('data-gift-id'))
    const name = unique(names) || '', giftId = unique(ids) || ''
    return { name, giftId, invalid: Boolean((names.length && !name) ||
      (ids.length && (!giftId || !/^[1-9]\d{0,18}$/.test(giftId)))) }
  }
  function parseBattery(raw) {
    const text = String(raw ?? '').trim()
    if (text.length > 48) return null
    const m = /^(0|[1-9]\d{0,7})(?:\.(\d+))?\s*(万)?\s*电池$/.exec(text)
    if (!m) return null
    const places = m[3] ? 4 : 0
    const fraction = (m[2] || '').replace(/0+$/, '')
    if (fraction.length > places) return null
    const value = Number(m[1] + fraction.padEnd(places, '0'))
    return Number.isSafeInteger(value) && value > 0 && value < 100000000 ? value : null
  }
  // Every declared total and every displayed total line must agree. A malformed
  // field is contradictory evidence, not a missing field. Keep count and cost
  // bounded just as for the original detached-panel check.
  function checkTotalPriceConsistency(root, unit, quantity) {
    const strip = s => s.trim().replace(/^(?:合计|总价|总计|总额)\s*[:：]?\s*/, '')
    const totals = []
    const addAttribute = el => {
      if (!el.hasAttribute('data-gift-total')) return
      const raw = el.getAttribute('data-gift-total').trim()
      totals.push(/^\d+$/.test(raw) ? raw + '电池' : strip(raw))
    }
    addAttribute(root)
    if (root.hasAttribute('data-gift-total')) {
      // At the owner, names, unit prices and buttons live in their own nodes.
      // Do not discard additional direct text on the total-bearing element.
      for (const node of root.childNodes) if (node.nodeType === Node.TEXT_NODE && node.textContent.trim()) {
        const raw = node.textContent.trim()
        if (/^单价\s*[:：]?\s*/.test(raw)) {
          if (parseBattery(raw.replace(/^单价\s*[:：]?\s*/, '')) !== unit) return false
        } else totals.push(strip(raw))
      }
    }
    // Some presentation-only wrappers match a legacy card selector. No total
    // anywhere inside the quoted root may disappear behind such a wrapper.
    const fields = root.querySelectorAll(totalSel)
    if (fields.length > 32) return false
    for (const el of fields) {
      const raw = el.textContent, rendered = el.innerText
      // A selector can also identify SVG, which has textContent but no innerText.
      if (typeof raw !== 'string' || (rendered != null && typeof rendered !== 'string')) return false
      const texts = new Set([raw.trim(), rendered?.trim()].filter(Boolean))
      if (!texts.size && !el.hasAttribute('data-gift-total')) return false
      for (const text of texts) totals.push(strip(text))
      addAttribute(el)
    }
    const text = root.innerText || ''
    if (text.length > 2048) return false
    for (const line of text.split(/\r?\n/)) {
      const pos = line.search(/合计|总价|总计|总额/)
      if (pos !== -1) totals.push(strip(line.slice(pos)))
    }
    if (!totals.length) return true
    if (!/^[1-9]\d{0,8}$/.test(String(quantity))) return false
    const total = unit * Number(quantity)
    return Number.isSafeInteger(total) && totals.every(t => parseBattery(t) === total)
  }
  function extractUnit(root) {
    // Only declared prices, direct price-bearing text/leaf lines and leaf lines
    // in the nearest info section qualify. Never parse an entire card, wallet,
    // preset, description or sibling panel as a number.
    const values = owned(root, unitSel).filter(el => {
      const total = el.closest(totalSel)
      // An owner's explicit total attribute is independent of its own marked
      // unit-price child; a unit field inside a different total is not.
      return !total || (total === root && root.hasAttribute('data-gift-total'))
    }).map(el => el.innerText)
    const parents = [root, ...owned(root, ':scope > .info,:scope > .gift-info,:scope > .price-info')]
    const skip = [unitSel, totalSel, nameSel, 'button,[role=button],a,input,.gift-description,.gift-desc,.gift-wallet,.recharge-btn'].join(',')
    for (const parent of parents) for (const node of parent.childNodes) {
      let raw
      if (node.nodeType === Node.TEXT_NODE) raw = node.textContent
      else if (node.nodeType === Node.ELEMENT_NODE && !node.childElementCount &&
          node.matches('span,p,div') && visible(node) && !node.matches(skip)) raw = node.innerText
      if (raw && raw.includes('电池') && !/^(?:总价|合计|总计|总额)/.test(raw.trim())) values.push(raw.trim().replace(/^单价\s*[:：]?\s*/, ''))
    }
    const unit = values.length <= 32 ? unique(values.map(parseBattery)) : null
    return { unit, invalid: values.length > 0 && unit === null }
  }
  const visibleTiles = [...document.querySelectorAll(rawGiftTiles)].filter(visible)
  if (op === 'tiles') return visibleTiles.slice(0, 24).map(tile => {
    const {giftId, name, invalid} = identity(tile)
    const price = extractUnit(tile)
    return { giftId, name, unit: price.unit, invalid: invalid || price.invalid }
  })
  if (op !== 'gift' || preTile?.invalid) return null

  const sendControls = 'button,[role=button],.send-btn,.gift-send-btn,.send-gift-btn,.bl-button,.gift-send,.send-button,.user-click-send-area,.custom-feed-button'
  const interactive = sendControls + ',a[href],[onclick],[tabindex],[data-quantity],[data-count],.preset-btn,.preset-button'
  const qtyAllowedTypes = new Set(['', 'text', 'number'])
  const qtyClassRe = /^(?:gift-qty-input|custom-feed-input|gift-num-input|gift-count-input|send-num-input|count-input|num-input|qty-input)$/i
  const qtyTokenRe = /(?:^|[_-])(?:qty|quantity|count|num|gift[_-]?(?:qty|quantity|count|num))(?:$|[_-])/i
  const qtyLabelRe = /数量|个数|礼物数|投喂数|赠送数/
  const qtyRejectRe = /search|filter|keyword|memo|note|comment|message|chat|danmaku|blessing|wish|email|phone|mobile|tel|code|captcha|verify|password|pwd|account|user|coupon|promo|price|money|amount|yuan|battery|recharge|pay|搜索|筛选|备注|留言|祝福|弹幕|邮箱|手机|电话|验证|密码|账号|优惠|价格|金额|电池|充值|支付/i
  function isQuantityInput(el) {
    if (!el || el.tagName !== 'INPUT') return false
    const type = (el.getAttribute('type') || '').trim().toLowerCase()
    if (!qtyAllowedTypes.has(type)) return false
    const attrs = ['class', 'id', 'name', 'aria-label', 'placeholder', 'title']
      .map(k => el.getAttribute(k) || '')
      .join(' ')
    if (qtyRejectRe.test(attrs)) return false
    if ([...el.classList].some(cls => qtyClassRe.test(cls))) return true
    if (el.hasAttribute('data-quantity') || el.hasAttribute('data-count') ||
        el.hasAttribute('data-gift-qty') || el.hasAttribute('data-gift-num') ||
        el.getAttribute('data-role') === 'gift-quantity') return true
    if ([el.getAttribute('id') || '', el.getAttribute('name') || ''].some(v => qtyTokenRe.test(v))) return true
    return [el.getAttribute('aria-label') || '', el.getAttribute('placeholder') || ''].some(v => qtyLabelRe.test(v))
  }
  const qtyInputs = root => owned(root, 'input').filter(isQuantityInput)
  function validButton(button, root, label) {
    if (!enabled(button)) return false
    const exact = (el, requireText) => {
      const text = (el.innerText || '').trim()
      if (requireText && !label.test(text)) return false
      const labels = ['aria-label', 'title'].filter(attr => el.hasAttribute(attr)).map(attr => el.getAttribute(attr).trim())
      if (el.hasAttribute('aria-labelledby')) {
        const ids = el.getAttribute('aria-labelledby').trim().split(/\s+/)
        const parts = ids.map(id => el.ownerDocument.getElementById(id)?.textContent.trim())
        if (!parts.length || parts.some(p => !p)) return false
        labels.push(parts.join(' '))
      }
      return labels.every(s => label.test(s))
    }
    if (!exact(button, true)) return false
    const outerControl = root.closest(interactive)
    if (outerControl && !exact(outerControl, true)) return false
    for (let node = button.parentElement; node && node !== root; node = node.parentElement) {
      if (node.matches(interactive) && !exact(node, true)) return false
      // Unmarked wrappers inside the tile footer are not controls, but an
      // enclosing preset/payment label still contradicts the selected child.
      if (!node.matches('.bottom-btn-section') && node.closest('.bottom-btn-section') &&
          /(充值|支付|购买|\d+\s*个)/.test((node.innerText || '').replace(/(?:投喂|赠送|送出)1个/g, ''))) return false
    }
    return [...button.querySelectorAll(interactive + ',[aria-label],[aria-labelledby],[title]')]
      .filter(visible).every(el => exact(el, el.matches(interactive)))
  }
  function controlCountMatches(button, requested) {
    const owner = button.closest(giftOwner)
    if (!owner) return false
    // Check the selected control, any embedded quantity metadata, and its
    // interaction ancestors. Do not discard candidates based on count: that
    // could turn an ambiguous pair of send controls into an apparent single.
    const evidence = [...button.querySelectorAll('[data-quantity],[data-count]')]
    for (let el = button; el; el = el.parentElement) {
      evidence.push(el)
      if (el === owner) break
    }
    const outerControl = owner.parentElement?.closest(interactive)
    if (outerControl) evidence.push(outerControl)
    let count = requested
    for (const el of evidence) for (const attr of ['data-quantity', 'data-count']) {
      if (!el.hasAttribute(attr)) continue
      const raw = el.getAttribute(attr).trim()
      const value = Number(raw)
      if (!/^[1-9]\d{0,15}$/.test(raw) || !Number.isSafeInteger(value) ||
          (count !== undefined && count !== value)) return false
      count = value
    }
    return true
  }
  const tile = visibleTiles[tileIndex]
  if (!preTile || !tile) return null
  const live = identity(tile), tilePrice = extractUnit(tile)
  if (live.invalid || tilePrice.invalid || (preTile.giftId && live.giftId !== preTile.giftId) ||
      (preTile.name && live.name && preTile.name !== live.name) ||
      (preTile.unit && tilePrice.unit && preTile.unit !== tilePrice.unit)) return null
  const fixedOneLabel = /^(?:赠送|投喂|送出)1个$/
  const genericLabel = /^(?:赠送|投喂|送出)$/
  const sendButtons = (root, selector) => owned(root, selector).filter(b =>
    validButton(b, root, fixedOneLabel.test(b.innerText.trim()) ? fixedOneLabel : genericLabel))
  const fixedOnly = buttons => buttons.length === 1 && fixedOneLabel.test(buttons[0].innerText.trim())
  function verifyAndClick(route, name, unit, qty, buttons, roots, detailId = '', supportsQty = qty.length === 1) {
    const giftId = detailId || live.giftId
    const quantity = expected?.quantity ?? (qty.length ? qty[0].value : 1)
    const qtyOwner = route === 'tile-panel' ? roots[1] : roots[0]
    if ((detailId && live.giftId && detailId !== live.giftId) ||
        (previousQuote && (route !== previousQuote.mode || supportsQty !== previousQuote.supportsQty ||
          (previousQuote.giftId && previousQuote.giftId !== giftId) ||
          (previousQuote.detailHasId && !detailId) || (previousQuote.tileHasId && !live.giftId))) ||
        (qtyBinding && (qty.length !== 1 || !qtyOwner?.isConnected || !qty[0]?.isConnected ||
          qtyBinding.owner !== qtyOwner || qtyBinding.qty !== qty[0] ||
          qty[0].closest(giftOwner) !== qtyOwner)) ||
        !name || name.length > 32 || /[\r\n]/.test(name) || !Number.isSafeInteger(unit) || unit <= 0 ||
        qty.length > 1 || buttons.length !== 1 || qty.some(el => !enabled(el) || !isQuantityInput(el) || el.closest(giftOwner) !== qtyOwner) ||
        !controlCountMatches(buttons[0], qty.length ? expected?.quantity : 1) ||
        !roots.every(root => checkTotalPriceConsistency(root, unit, quantity))) return null
    if (bindQty) {
      if (qty.length !== 1 || !qtyOwner?.isConnected || !qty[0]?.isConnected) return null
      return { qty: qty[0], owner: qtyOwner }
    }
    if (expected) {
      if (name !== expected.name || unit !== expected.unit ||
          (qty.length ? qty[0].value !== String(expected.quantity) : expected.quantity !== 1)) return null
      const button = buttons[0]
      if (!enabled(button) || !onTop(button)) return null
      if (commit) {
        if (Date.now() >= expected.deadline || docs.some(doc => [...doc.querySelectorAll(challenges)].some(visible))) return null
        if (!binding.matches()) return 'account_changed'
        if (Date.now() >= expected.deadline) return null
        button.click()
      }
    }
    // Keep proof local to the Reader. An ID on one node must not mask a lost
    // ID on the other node after scan or while the quantity is being filled.
    return { name, unit, supportsQty, mode: route, ...(giftId ? {giftId} : {}),
      ...(route !== 'tile' && giftId ? {detailHasId: !!detailId, tileHasId: !!live.giftId} : {}) }
  }
  // The global sender (or a wrapper/descendant of it) cannot opt into the
  // weaker legacy-card route merely by also matching a card CSS class.
  const cardCandidates = [...document.querySelectorAll(cards)].filter(visible).filter(el =>
    !el.closest('.gift-sender-panel') && !el.querySelector('.gift-sender-panel') &&
    /电池/.test(el.innerText || '') && /赠送|投喂|送出/.test(el.innerText || ''))
  const innerCards = cardCandidates.filter(el => !cardCandidates.some(other => other !== el && el.contains(other)))
  if (innerCards.length > 1) return null
  if (innerCards.length) {
    const card = innerCards[0]
    const { name, giftId, invalid } = identity(card)
    const price = extractUnit(card)
    if (invalid || price.invalid || (preTile.name && preTile.name !== name) ||
        (live.name && live.name !== name) || (preTile.unit && preTile.unit !== price.unit) ||
        (tilePrice.unit && tilePrice.unit !== price.unit)) return null
    const qty = qtyInputs(card)
    const buttons = sendButtons(card, 'button,.send-btn,.gift-send-btn,.send-gift-btn,.bl-button,[role=button],.gift-send,.send-button')
    if (qty.length ? buttons.some(b => fixedOneLabel.test(b.innerText.trim())) : !fixedOnly(buttons)) return null
    return verifyAndClick('card', name, price.unit, qty, buttons, [card, tile], giftId)
  }
  const unit = tilePrice.unit
  if (!unit) return null
  const activeTiles = visibleTiles.filter(t => t.classList.contains('mouse-in'))
  const selected = activeTiles.length === 1 && activeTiles[0] === tile
  const stableTileId = Boolean(preTile.giftId) && live.giftId === preTile.giftId
  // An attribute or transparent text is not a painted live name. Check the
  // actual text-bearing nodes, not just a label wrapper, before considering
  // the tightly bound fallback for the unique selected tile.
  function paintedName(root) {
    const names = [], view = root.ownerDocument.defaultView
    const transparent = css => css === 'transparent' || (/^rgba\(/i.test(css) && /,\s*0(?:\.0+)?%?\s*\)$/.test(css)) ||
      /\/\s*0(?:\.0+)?%?\s*\)$/.test(css)
    let budget = 64
    for (const el of owned(root, nameSel)) {
      let text = ''
      const nodes = root.ownerDocument.createTreeWalker(el, NodeFilter.SHOW_TEXT)
      for (let node = nodes.nextNode(); node; node = nodes.nextNode()) {
        if (--budget < 0) return null
        const host = node.parentElement
        if (!host || host.closest(giftOwner) !== root || !onScreen(host)) continue
        const style = view.getComputedStyle(host)
        if (transparent(style.color) || transparent(style.webkitTextFillColor)) continue
        const r = root.ownerDocument.createRange()
        r.selectNodeContents(node)
        if ([...r.getClientRects()].some(b => b.width > 0 && b.height > 0 && b.right > 0 && b.bottom > 0 &&
            b.left < view.innerWidth && b.top < view.innerHeight)) text += node.data
      }
      if (text.trim()) names.push(text.trim())
    }
    return names.length ? unique(names) : ''
  }
  const painted = paintedName(tile)
  if (painted === null || (painted && painted !== live.name)) return null
  const name = painted || (selected && stableTileId && (!live.name || live.name === preTile.name) ? preTile.name : '')
  if (!name) return null
  const tileButtons = sendButtons(tile, '.bottom-btn-section .user-click-send-area,button,.send-btn,.gift-send-btn,.send-gift-btn,.bl-button,[role=button]')
  const fixedTileButtons = fixedOnly(tileButtons) ? tileButtons : []
  const tileQty = qtyInputs(tile)

  const panels = [...document.querySelectorAll(senderPanelSel)].filter(visible)
  if (selected && panels.length === 1 && tileQty.length === 0) {
    const panel = panels[0]
    const inputs = owned(panel, 'input.custom-feed-input')
    const buttons = owned(panel, '.custom-feed-button').filter(b => validButton(b, panel, genericLabel))
    const p = identity(panel, true)
    if (!p.invalid && p.name && p.name === name && extractUnit(panel).unit === unit &&
        (!live.giftId || p.giftId === live.giftId) && inputs.length === 1 && enabled(inputs[0]) && buttons.length === 1) {
      // An independent fixed-one shortcut still cannot contradict a displayed
      // total, or turn an invalid panel count/total into valid evidence.
      if (!checkTotalPriceConsistency(panel, unit, inputs[0].value)) return null
      if (expected?.quantity === 1 && fixedTileButtons.length === 1) {
        return verifyAndClick('tile-panel', name, unit, [], fixedTileButtons, [tile, panel], p.giftId, true)
      }
      // A generic button never proves a fixed one. The verified panel input
      // must already equal the requested count, including for a quantity of 1.
      return verifyAndClick('tile-panel', name, unit, inputs, buttons, [tile, panel], p.giftId)
    }
  }
  // No independent panel binding (including after focus/hover changes).
  // The tile can offer only what its own explicit controls actually prove.
  if (tileQty.length && tileButtons.some(b => fixedOneLabel.test(b.innerText.trim()))) return null
  return verifyAndClick('tile', name, unit, tileQty, tileQty.length ? tileButtons : fixedTileButtons, [tile])
}

const inspect = (target, op, targetUrl, proof, args = {}) =>
  target.evaluate(inspectOutput, { ...domOptions, op, targetUrl, proof, ...args })

export async function samePageAccount(target, binding) {
  try { return !!binding && (await inspect(target, 'account', '', null, {binding})) === true }
  catch { return false }
}

export async function lockPageAccount(target, proof, targetUrl = target.url()) {
  if (!proof) return null
  const binding = await target.evaluateHandle(inspectOutput, { ...domOptions, op: 'bind', targetUrl, proof })
  if (await samePageAccount(target, binding)) return binding
  await binding.dispose().catch(() => {})
  return null
}

async function inspectBound(target, op, targetUrl, proof, binding, onAccountChanged, args = {}) {
  const value = await inspect(target, op, targetUrl, proof, { ...args, binding })
  if (value !== ACCOUNT_CHANGED) return value
  onAccountChanged()
  return null
}

export async function scan(target, active, mousePage, proof, binding, onAccountChanged) {
  const result = []
  const url = target.url()
  if (!proof || !binding || !active() ||
      !await inspectBound(target, 'ready', url, proof, binding, onAccountChanged) || !active()) return result
  try {
    await mousePage.mouse.move(2, 2)
    await wait(120)
    if (!active()) return []
    await target.locator('#gift-control-vm').first().scrollIntoViewIfNeeded({timeout: 800}).catch(() => {})
    const preTiles = await inspectBound(target, 'tiles', url, proof, binding, onAccountChanged) || []
    const items = target.locator(giftTiles)
    const count = Math.min(await items.count(), preTiles.length, 24)
    for (let index = 0; index < count && active(); index++) {
      const pre = preTiles[index]
      if (!pre || pre.invalid) continue
      try {
        await items.nth(index).hover({timeout:1500})
        await wait(380)
        if (!active()) return []
        const detail = await inspectBound(target, 'gift', url, proof, binding, onAccountChanged,
          {tileIndex: index, preTile: pre})
        if (detail && !result.some(r => r.name === detail.name)) {
          result.push({...detail, index})
        }
      } catch { /* transient or unsupported tiles cannot be offered */ }
    }
    if (!active() || !await inspectBound(target, 'ready', url, proof, binding, onAccountChanged)) return []
    return active() ? result : []
  } finally {
    await mousePage.mouse.move(2, 2).catch(() => {})
  }
}

export async function deliver(target, action, current, offers, mousePage, proof, binding, onAccountChanged) {
  let attempted = false, accountLost = false
  const loseAccount = () => {
    accountLost = true
    onAccountChanged()
  }
  try {
    const url = target.url()
    const stillCurrent = () => !accountLost && current() && url === target.url()
    const allowed = () => stillCurrent() && Number.isSafeInteger(action.deadline) && Date.now() < action.deadline
    // The Reader owns the binding across actions. No operation may rebind it.
    if (!proof || !binding || !allowed()) return 'blocked'
    const read = (op, args) => inspectBound(target, op, url, proof, binding, loseAccount, args)
    const ready = async () => stillCurrent() && !!await read('ready') && stillCurrent()
    const postflight = async () => {
      if (!await ready()) return false
      if (await hasErrorToast(target) || (mousePage !== target && await hasErrorToast(mousePage))) return false
      return ready()
    }
    if (!await ready() || !allowed()) return 'blocked'
    if (action.kind === 'chat') {
      const editor = target.locator(chatAreas).locator('textarea:visible')
      if (await editor.count() !== 1 || await editor.inputValue() !== '') return 'blocked'
      const limit = await editor.evaluate(el => el.maxLength)
      if ((limit > 0 && action.text.length > limit) || !await ready() || !allowed()) return 'blocked'
      await editor.fill(action.text, {timeout:1200})
      try {
        await wait(120)
        if (await editor.inputValue() !== action.text || !await ready() || !allowed()) return 'blocked'
        const textBtns = target.locator(chatAreas)
          .locator('button:visible, .send-btn:visible, .bl-button:visible, [role=button]:visible')
          .filter({hasText:/^\s*发送\s*$/})
        const count = await textBtns.count()
        if (count > 1) return 'blocked'
        const send = count === 1
          ? textBtns
          : target.locator(chatAreas).locator('.send-btn-wrapper:visible')
        if (await send.count() !== 1) return 'blocked'
        await send.click({trial:true,timeout:900})
        const button = await send.elementHandle({timeout:800})
        try {
          if (!button || !allowed()) return 'blocked'
          attempted = true // An exception during the commit RPC cannot prove no click.
          if (!await read('chat', { expected: action, button })) {
            attempted = false // A completed guard explicitly refused before clicking.
            return 'blocked'
          }
        } finally { await button?.dispose().catch(() => {}) }
        await wait(450)
        const cleared = await editor.inputValue({timeout:500}) === ''
        return cleared && await postflight() ? 'submitted' : 'unknown'
      } finally {
        if (await ready() && await editor.inputValue({timeout:500}) === action.text) {
          await editor.fill('', {timeout:500})
        }
      }
    }
    if (action.kind !== 'gift' || !Number.isSafeInteger(action.quantity) || action.quantity < 1 ||
        !Number.isSafeInteger(action.unit * action.quantity)) return 'blocked'
    const item = offers.find(r => r.name === action.name && r.unit === action.unit)
    if (!item || (!item.supportsQty && action.quantity !== 1)) return 'blocked'
    await mousePage.mouse.move(2, 2)
    await wait(120)
    const pre = (await read('tiles') || [])[item.index]
    if (!pre || pre.invalid || (pre.name && pre.name !== action.name) ||
        (pre.unit && pre.unit !== action.unit) ||
        (item.giftId && (pre.giftId || item.mode === 'tile' || item.tileHasId) && pre.giftId !== item.giftId)) return 'blocked'
    await target.locator(giftTiles).nth(item.index).hover({timeout:1500})
    await wait(380)
    const getQuote = (expected, commit, previousQuote, qtyBinding) =>
      read('gift', {expected, commit, tileIndex: item.index, preTile: pre, previousQuote, qtyBinding})
    const price = await getQuote(null, false, item)
    if (price?.name !== action.name || price.unit !== action.unit || !allowed()) return 'blocked'
    // Never reset a global panel's existing count to manufacture proof for
    // a single. The browser callback chooses a fixed one or reads the bound 1.
    let qtyBinding
    let qtyElement
    try {
      if (price.supportsQty && !(price.mode === 'tile-panel' && action.quantity === 1)) {
        qtyBinding = await target.evaluateHandle(inspectOutput, {
          ...domOptions, op: 'gift', targetUrl: url, proof, binding,
          tileIndex: item.index, preTile: pre, previousQuote: price, bindQty: true,
        })
        const boundState = await qtyBinding.evaluate(h =>
          h === 'account_changed' ? 'account_changed' : (h && h.qty && h.owner ? 'ok' : 'none'))
        if (boundState !== 'ok') {
          if (boundState === 'account_changed') loseAccount()
          return 'blocked'
        }
        const qtyHandle = await qtyBinding.getProperty('qty')
        qtyElement = qtyHandle.asElement()
        if (!qtyElement) {
          await qtyHandle.dispose().catch(() => {})
          return 'blocked'
        }
        if (!await ready() || !allowed()) return 'blocked'
        await qtyElement.fill(String(action.quantity), {timeout:900})
        await wait(320)
      }
      // A new ID or a second confirming source can first appear after a fill.
      // This quote has already checked the earlier evidence; do not discard it.
      const confirmed = await getQuote(action, false, price, qtyBinding)
      if (!confirmed || !allowed()) return 'blocked'
      attempted = true
      if (!await getQuote(action, true, confirmed, qtyBinding)) { attempted = false; return 'blocked' }
      await wait(700)
      return await postflight() ? 'submitted' : 'unknown'
    } finally {
      await qtyElement?.dispose().catch(() => {})
      await qtyBinding?.dispose().catch(() => {})
    }
  } catch {
    return attempted ? 'unknown' : 'blocked'
  } finally {
    if (action.kind === 'gift') await mousePage?.mouse.move(2, 2).catch(() => {})
  }
}
