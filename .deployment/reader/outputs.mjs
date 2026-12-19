// Only interact with visible controls in the same numeric live room. No payment flow.
const giftTiles = '#gift-control-vm .gift-item:visible, .gift-control-panel .gift-item:visible, .gift-panel .gift-item:visible, .gift-list .gift-item:visible'
const rawGiftTiles = '#gift-control-vm .gift-item, .gift-control-panel .gift-item, .gift-panel .gift-item, .gift-list .gift-item'
const cards = '.gift-card,.gift-detail,.gift-panel-popover,.gift-info-panel,.gift-hover-panel,.gift-popup,.gift-panel-card,.gift-detail-panel,.gift-select-panel,.gift-item-panel,.gift-info-container,.gift-tip,.gift-popover,.gift-tooltip,.gift-panel-detail,.gift-popover-panel,.gift-batch-panel,.gift-send-panel,.gift-hover-card'
const chatAreas = '#chat-control-panel-vm, .chat-control-panel, .chat-input-ctnr, .chat-input-container, .chat-input-panel'
const senderPanelSel = '#gift-control-vm .gift-sender-panel, .gift-sender-panel'
const toastErrors = '.link-toast.error:visible, .live-toast.error:visible, .bili-toast:visible, .link-toast:visible'
const toastErrorRe = /不足|充值|失败|登录|频繁|上限|禁言|敏感|屏蔽|验证|异常|限制|请先/
const wait = ms => new Promise(resolve => setTimeout(resolve, ms))

async function hasErrorToast(target) {
  const texts = await target.locator(toastErrors).allInnerTexts().catch(() => [])
  return texts.some(t => toastErrorRe.test(t || ''))
}

async function readPreTiles(target, targetUrl, proof = null) {
  return target.evaluate(({rawGiftTiles, targetUrl, proof}) => {
    if (location.href !== targetUrl || !/^https:\/\/live\.bilibili\.com\/(?:blanc\/)?\d+\/?(?:[?#]|$)/.test(targetUrl)) return []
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
        if (!topPath || window.top.location.href !== proof.topUrl) return []
        const host = claim(window.top), source = claim(window)
        if (!source.room || source.room !== proof.roomId) return []
        const matchesSource = id => Boolean(id) && (id === source.room || (Boolean(source.short) && id === source.short))
        if (!matchesSource(proof.target) || !matchesSource(topPath)) return []
        if (proof.activityShell) {
          const isAct = Boolean(window.top.__BILIACT_ENV__ || window.top.__BILIACT_PAGEINFO__ || window.top.__initialState)
          const childPath = /^https:\/\/live\.bilibili\.com\/blanc\/([1-9]\d{0,18})\/?(?:[?#]|$)/.exec(location.href)?.[1] || ''
          if (window === window.top || !host.missing || !isAct || !matchesSource(childPath) ||
              !window.frameElement || window.frameElement.tagName !== 'IFRAME') return []
        } else if (!host.room || host.room !== proof.roomId ||
            (proof.target !== host.room && proof.target !== host.short) ||
            (host.short && source.short && host.short !== source.short)) return []
      } catch { return [] }
    }
    const visible = el => !!el && !!el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden'
    const parseBattery = (raw) => {
      const m = String(raw || '').trim().match(/^([1-9]\d{0,7}(?:\.\d{1,4})?)\s*(万)?\s*电池$/)
      if (!m) return null
      const scaled = Number(m[1]) * (m[2] ? 10000 : 1)
      const rounded = Math.round(scaled)
      if (!Number.isFinite(scaled) || Math.abs(scaled - rounded) > 1e-6 ||
          !Number.isSafeInteger(rounded) || rounded <= 0 || rounded >= 100000000) return null
      return rounded
    }
    const extractUnit = (root) => {
      const panelPrices = [...root.querySelectorAll('.panel-price,.gift-price')].filter(visible)
      if (panelPrices.length) {
        const prices = panelPrices.map(el => parseBattery(el.innerText))
        return prices[0] && prices.every(price => price === prices[0]) ? prices[0] : null
      }
      const matches = [...(root.innerText || '').matchAll(/(?:^|[^\d.,])([1-9]\d{0,7}(?:\.\d{1,4})?\s*万?\s*电池)/g)]
        .map(m => parseBattery(m[1]))
        .filter(n => n !== null)
      if (!matches.length) return null
      const uniqueUnits = [...new Set(matches)]
      return uniqueUnits.length === 1 ? uniqueUnits[0] : null
    }
    return [...document.querySelectorAll(rawGiftTiles)].filter(visible).slice(0, 24).map(tile => {
      const cls = String(tile.className || '')
      const giftId = cls.match(/\bgift-id-(\d+)\b/)?.[1] || ''
      const title = [...tile.querySelectorAll('.gift-label,.gift-name,.gift-title,[data-gift-name]')].filter(visible)[0]
      const name = (title?.innerText || title?.dataset?.giftName || '').trim()
      const unit = extractUnit(tile)
      return { giftId, name, unit }
    })
  }, {rawGiftTiles, targetUrl, proof})
}

async function quote(target, expected, commit, targetUrl, tileIndex = -1, proof = null, proofOnly = false, preTile = null) {
  return target.evaluate(({cards, rawGiftTiles, senderPanelSel, expected, commit, targetUrl, tileIndex, proof, proofOnly, preTile}) => {
    if (location.href !== targetUrl || !/^https:\/\/live\.bilibili\.com\/(?:blanc\/)?\d+\/?(?:[?#]|$)/.test(targetUrl)) return null
    // Count a click only after checking the actual control's document and
    // parent in the same browser callback as the price/commit operation.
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
    if (proofOnly) return true
    const visible = el => !!el && !!el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden'
    const parseBattery = (raw) => {
      const m = String(raw || '').trim().match(/^([1-9]\d{0,7}(?:\.\d{1,4})?)\s*(万)?\s*电池$/)
      if (!m) return null
      const scaled = Number(m[1]) * (m[2] ? 10000 : 1)
      const rounded = Math.round(scaled)
      if (!Number.isFinite(scaled) || Math.abs(scaled - rounded) > 1e-6 ||
          !Number.isSafeInteger(rounded) || rounded <= 0 || rounded >= 100000000) return null
      return rounded
    }
    const extractUnit = (root) => {
      const panelPrices = [...root.querySelectorAll('.panel-price,.gift-price')].filter(visible)
      if (panelPrices.length) {
        const prices = panelPrices.map(el => parseBattery(el.innerText))
        return prices[0] && prices.every(price => price === prices[0]) ? prices[0] : null
      }
      const matches = [...(root.innerText || '').matchAll(/(?:^|[^\d.,])([1-9]\d{0,7}(?:\.\d{1,4})?\s*万?\s*电池)/g)]
        .map(m => parseBattery(m[1]))
        .filter(n => n !== null)
      if (!matches.length) return null
      const uniqueUnits = [...new Set(matches)]
      return uniqueUnits.length === 1 ? uniqueUnits[0] : null
    }
    const verifyAndClick = (name, unit, qtyInputs, buttons) => {
      if (!name || name.length > 32 || /[\r\n]/.test(name)) return null
      if (!Number.isSafeInteger(unit) || unit <= 0) return null
      if (qtyInputs.length > 1 || buttons.length !== 1) return null
      const supportsQty = qtyInputs.length === 1
      if (!expected) return { name, unit, supportsQty }
      if (name !== expected.name || unit !== expected.unit) return null
      if (supportsQty) {
        if (qtyInputs[0].value !== String(expected.quantity)) return null
      } else if (expected.quantity !== 1) {
        return null
      }
      const button = buttons[0]
      if (button.matches(':disabled,[disabled],.disabled,[aria-disabled=true]')) return null
      const rect = button.getBoundingClientRect()
      const onTop = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2)
      if (!onTop || !button.contains(onTop)) return null
      if (commit) {
        if (Date.now() >= expected.deadline) return null
        button.click()
      }
      return { name, unit, supportsQty }
    }

    // Path A: floating gift card / popover
    const choices = [...document.querySelectorAll(cards)].filter(visible).filter(el => {
      const text = el.innerText || ''
      return /电池/.test(text) && /赠送|投喂|送出/.test(text)
    })
    const unique = choices.filter(el => !choices.some(other => other !== el && el.contains(other)))
    if (unique.length === 1) {
      const card = unique[0]
      const find = sel => [...card.querySelectorAll(sel)].filter(visible)
      const title = find('.gift-name,.gift-title,.gift-label,[data-gift-name],.gift-info .name,.gift-info-name,.gift-detail-name')[0]
      const name = (title?.innerText || title?.dataset.giftName || '').trim()
      const unit = extractUnit(card)
      const qty = find('input:not([type=hidden]):not([type=checkbox]):not([type=radio])')
      const buttons = find('button,.send-btn,.gift-send-btn,.send-gift-btn,.bl-button,[role=button],.gift-send,.send-button')
        .filter(b => /^(赠送|投喂|送出)$/.test((b.innerText || '').trim()))
      const res = verifyAndClick(name, unit, qty, buttons)
      if (res) return { ...res, mode: 'card' }
    }

    // Path B: modern Bilibili inline .gift-item tile hover panel (+ optional .gift-sender-panel)
    if (tileIndex >= 0) {
      const visibleTiles = [...document.querySelectorAll(rawGiftTiles)].filter(visible)
      const tile = visibleTiles[tileIndex]
      if (tile) {
        const cls = String(tile.className || '')
        const liveGiftId = cls.match(/\bgift-id-(\d+)\b/)?.[1] || ''
        const idMatches = !preTile?.giftId || liveGiftId === preTile.giftId
        if (idMatches) {
          const find = sel => [...tile.querySelectorAll(sel)].filter(visible)
          const title = find('.gift-label,.gift-name,.gift-title,[data-gift-name]')[0]
          const liveName = (title?.innerText || title?.dataset.giftName || '').trim()
          const isHoveredTile = /\bmouse-in\b/.test(cls)
          const nameConflict = Boolean(liveName && preTile?.name && liveName !== preTile.name)
          const name = nameConflict ? '' : (liveName || (isHoveredTile ? (preTile?.name || '') : ''))
          const unit = extractUnit(tile)
          const unitConflict = Boolean(preTile?.unit && unit !== preTile.unit)
          if (name && unit && !unitConflict) {
            const sendTextRe = /^(?:赠送|投喂|送出)(?:1个)?$/
            const clickAreas = find('.bottom-btn-section .user-click-send-area')
              .filter(b => sendTextRe.test((b.innerText || '').trim()))
            const rawBtns = clickAreas.length === 1
              ? clickAreas
              : find('button,.send-btn,.gift-send-btn,.send-gift-btn,.bl-button,[role=button],.bottom-btn-section div,.bottom-btn-section span,.bottom-btn-section a')
                  .filter(b => sendTextRe.test((b.innerText || '').trim()))
            const tileButtons = rawBtns.filter(b => !rawBtns.some(other => other !== b && b.contains(other)))
            const tileQty = find('input:not([type=hidden]):not([type=checkbox]):not([type=radio])')

            const activeMouseIn = visibleTiles.filter(t => /\bmouse-in\b/.test(String(t.className || '')))
            const panelOwnedByTile = (activeMouseIn.length === 1 && activeMouseIn[0] === tile) ||
              (Boolean(expected && expected.quantity > 1) && activeMouseIn.length === 0 && Boolean(liveName))
            const senderPanels = [...document.querySelectorAll(senderPanelSel)].filter(visible)
            let panelInput = null
            let panelBtn = null
            if (panelOwnedByTile && senderPanels.length === 1) {
              const panel = senderPanels[0]
              const inputs = [...panel.querySelectorAll('input.custom-feed-input')].filter(visible)
              const btns = [...panel.querySelectorAll('.custom-feed-button')].filter(visible)
                .filter(b => /^(赠送|投喂|送出)$/.test((b.innerText || '').trim()))
              if (inputs.length === 1 && btns.length === 1) {
                panelInput = inputs[0]
                panelBtn = btns[0]
              }
            }

            if (panelInput && panelBtn && tileQty.length === 0) {
              if (!expected) return { name, unit, supportsQty: true, mode: 'tile-panel' }
              if (expected.quantity === 1 && tileButtons.length === 1) {
                const res = verifyAndClick(name, unit, [], tileButtons)
                if (res) return { ...res, supportsQty: true, mode: 'tile-panel' }
              } else {
                const res = verifyAndClick(name, unit, [panelInput], [panelBtn])
                if (res) return { ...res, mode: 'tile-panel' }
              }
            } else {
              const res = verifyAndClick(name, unit, tileQty, tileButtons)
              if (res) return { ...res, mode: 'tile' }
            }
          }
        }
      }
    }

    return null
  }, {cards, rawGiftTiles, senderPanelSel, expected, commit, targetUrl, tileIndex, proof, proofOnly, preTile})
}

export async function scan(target, active, mousePage = target, proof = null) {
  const result = []
  const url = target.url()
  if (proof && !await quote(target, null, false, url, -1, proof, true)) return result
  await mousePage.mouse.move(2, 2).catch(() => {})
  await wait(120)
  await target.locator('#gift-control-vm').first().scrollIntoViewIfNeeded({timeout: 800}).catch(() => {})
  const preTiles = await readPreTiles(target, url, proof).catch(() => [])
  const items = target.locator(giftTiles)
  const count = Math.min(await items.count(), 24)
  for (let index = 0; index < count && active(); index++) {
    const pre = preTiles[index] || null
    try {
      await items.nth(index).hover({timeout:1500})
      await wait(380)
      const detail = await quote(target, null, false, url, index, proof, false, pre)
      if (detail && !result.some(r => r.name === detail.name)) {
        result.push({...detail, index, ...(pre?.giftId ? {giftId: pre.giftId} : {})})
      }
    } catch { /* transient or unsupported tiles cannot be offered */ }
  }
  await mousePage.mouse.move(2,2).catch(()=>{})
  return result
}

export async function deliver(target, action, current, offers, mousePage = target, proof = null) {
  const url = target.url()
  let attempted = false
  const allowed = () => current() && Number.isSafeInteger(action.deadline) &&
    Date.now() < action.deadline && url === target.url()
  const bound = async () => !proof || !!await quote(target, null, false, url, -1, proof, true)
  if (!allowed()) return 'blocked'
  try {
    if (!await bound() || !allowed()) return 'blocked'
    if (action.kind === 'chat') {
      const editor = target.locator(chatAreas).locator('textarea:visible')
      if (await editor.count() !== 1 || (await editor.inputValue()) !== '') return 'blocked'
      const editable = await editor.evaluate(el => !el.disabled && !el.readOnly)
      if (!editable) return 'blocked'
      const limit = await editor.evaluate(el => el.maxLength)
      if (limit > 0 && action.text.length > limit) return 'blocked'
      if (!await bound() || !allowed()) return 'blocked'
      await editor.fill(action.text, {timeout:1200})
      try {
        if (await editor.inputValue() !== action.text || !allowed()) return 'blocked'
        await wait(120)
        const textBtns = target.locator(chatAreas)
          .locator('button:visible, .send-btn:visible, .bl-button:visible, [role=button]:visible')
          .filter({hasText:/^\s*发送\s*$/})
        const send = (await textBtns.count()) === 1
          ? textBtns
          : target.locator(chatAreas).locator('.send-btn-wrapper:visible')
        if (await send.count() !== 1) return 'blocked'
        const isDisabled = await send.evaluate(el => el.matches(':disabled,[disabled],.disabled,[aria-disabled=true]'))
        if (isDisabled) return 'blocked'
        await send.click({trial:true,timeout:900})
        if (!allowed()) return 'blocked'
        attempted = true
        const clicked = await send.evaluate((button, expected)=>{
          if (expected.proof) {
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
              const topPath = /^https:\/\/live\.bilibili\.com\/([1-9]\d{0,18})\/?(?:[?#]|$)/.exec(expected.proof.topUrl || '')?.[1] || ''
              if (!topPath || window.top.location.href !== expected.proof.topUrl) return false
              const host = claim(window.top), source = claim(window)
              if (!source.room || source.room !== expected.proof.roomId) return false
              const matchesSource = id => Boolean(id) && (id === source.room || (Boolean(source.short) && id === source.short))
              if (!matchesSource(expected.proof.target) || !matchesSource(topPath)) return false
              if (expected.proof.activityShell) {
                const isAct = Boolean(window.top.__BILIACT_ENV__ || window.top.__BILIACT_PAGEINFO__ || window.top.__initialState)
                const childPath = /^https:\/\/live\.bilibili\.com\/blanc\/([1-9]\d{0,18})\/?(?:[?#]|$)/.exec(location.href)?.[1] || ''
                if (window === window.top || !host.missing || !isAct || !matchesSource(childPath) ||
                    !window.frameElement || window.frameElement.tagName !== 'IFRAME') return false
              } else if (!host.room || host.room !== expected.proof.roomId ||
                  (expected.proof.target !== host.room && expected.proof.target !== host.short) ||
                  (host.short && source.short && host.short !== source.short)) return false
            } catch { return false }
          }
          const editors = [...document.querySelectorAll('textarea')].filter(el =>
            el.closest(expected.areas) && el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden')
          if (editors.length !== 1 || editors[0].disabled || editors[0].readOnly ||
              editors[0].value !== expected.text) return false
          if(location.href !== expected.url || Date.now() >= expected.deadline ||
             button.matches(':disabled,[disabled],.disabled,[aria-disabled=true]') ||
             (!button.classList.contains('send-btn-wrapper') && button.innerText.trim() !== '发送')) return false
          button.click()
          return true
        }, {url, deadline:action.deadline, text:action.text, areas:chatAreas, proof}, {timeout:800})
        if (!clicked) return 'blocked'
        await wait(450)
        const toastErr = await hasErrorToast(target)
        const cleared = await editor.inputValue() === ''
        if (toastErr) return cleared ? 'unknown' : 'blocked'
        return cleared ? 'submitted' : 'unknown'
      } finally {
        if (await bound() && await editor.inputValue({timeout:500}) === action.text) {
          await editor.fill('',{timeout:500})
        }
      }
    }
    if (action.kind !== 'gift' || !Number.isSafeInteger(action.quantity) || action.quantity < 1) return 'blocked'
    const item = offers.find(r => r.name === action.name && r.unit === action.unit)
    if (!item) return 'blocked'
    if (item.supportsQty === false && action.quantity !== 1) return 'blocked'
    await mousePage.mouse.move(2, 2).catch(() => {})
    await wait(120)
    const preTiles = await readPreTiles(target, url, proof).catch(() => [])
    const pre = preTiles[item.index] || null
    if (item.mode !== 'card') {
      if (!pre || (pre.name && pre.name !== action.name) ||
          (pre.unit && pre.unit !== action.unit) || (item.giftId && pre.giftId !== item.giftId)) {
        return 'blocked'
      }
    }
    await target.locator(giftTiles).nth(item.index).hover({timeout:1500})
    await wait(380)
    const price = await quote(target, null, false, url, item.index, proof, false, pre)
    if (price?.name !== action.name || price.unit !== action.unit || !allowed()) return 'blocked'
    if (price.supportsQty) {
      if (price.mode === 'tile-panel') {
        const hasTileSingleBtn = action.quantity === 1 &&
          await target.locator(giftTiles).nth(item.index).locator('.bottom-btn-section .user-click-send-area:visible').count() === 1
        if (!hasTileSingleBtn) {
          const input = target.locator('#gift-control-vm .gift-sender-panel input.custom-feed-input:visible, .gift-sender-panel input.custom-feed-input:visible')
          if (await input.count() !== 1 || !await bound() || !allowed()) return 'blocked'
          await input.fill(String(action.quantity), {timeout:900})
          await wait(320)
        }
      } else {
        const scope = price.mode === 'card' ? target.locator(cards) : target.locator(giftTiles).nth(item.index)
        const input = scope.locator('input:visible:not([type=checkbox]):not([type=radio])')
        if (await input.count() !== 1 || !await bound() || !allowed()) return 'blocked'
        await input.fill(String(action.quantity),{timeout:900})
        await wait(320)
      }
    }
    if (!await quote(target, action, false, url, item.index, proof, false, pre) || !allowed()) return 'blocked'
    attempted = true
    if (!await quote(target, action, true, url, item.index, proof, false, pre)) return 'blocked'
    await wait(700)
    const dialog = await target.locator('[role=dialog]:visible,.bl-dialog:visible,.pay-panel:visible,.recharge-panel:visible,.geetest_captcha:visible,.login-panel-popover:visible').count()
    const toastErr = await hasErrorToast(target)
    return (dialog || toastErr) ? 'unknown' : 'submitted'
  } catch {
    return attempted ? 'unknown' : 'blocked'
  } finally {
    if (action.kind === 'gift') await mousePage.mouse.move(2, 2).catch(()=>{})
  }
}
