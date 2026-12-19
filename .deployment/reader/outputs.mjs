// Only interact with visible controls in the same numeric live room. No payment flow.
const giftTiles = '#gift-control-vm .gift-item:visible, .gift-control-panel .gift-item:visible, .gift-panel .gift-item:visible, .gift-list .gift-item:visible'
const rawGiftTiles = '#gift-control-vm .gift-item, .gift-control-panel .gift-item, .gift-panel .gift-item, .gift-list .gift-item'
const cards = '.gift-card,.gift-detail,.gift-panel-popover,.gift-info-panel,.gift-hover-panel,.gift-popup,.gift-panel-card,.gift-detail-panel,.gift-select-panel,.gift-item-panel,.gift-info-container,.gift-tip,.gift-popover,.gift-tooltip,.gift-panel-detail,.gift-popover-panel,.gift-batch-panel,.gift-send-panel,.gift-hover-card'
const chatAreas = '#chat-control-panel-vm, .chat-control-panel, .chat-input-ctnr, .chat-input-container, .chat-input-panel'
const toastErrors = '.link-toast.error:visible, .live-toast.error:visible, .bili-toast:visible, .link-toast:visible'
const toastErrorRe = /不足|充值|失败|登录|频繁|上限|禁言|敏感|屏蔽|验证|异常|限制|请先/
const wait = ms => new Promise(resolve => setTimeout(resolve, ms))

async function hasErrorToast(target) {
  const texts = await target.locator(toastErrors).allInnerTexts().catch(() => [])
  return texts.some(t => toastErrorRe.test(t || ''))
}

async function quote(target, expected, commit, targetUrl, tileIndex = -1, proof = null, proofOnly = false) {
  return target.evaluate(({cards, rawGiftTiles, expected, commit, targetUrl, tileIndex, proof, proofOnly}) => {
    if (location.href !== targetUrl || !/^https:\/\/live\.bilibili\.com\/(?:blanc\/)?\d+\/?(?:[?#]|$)/.test(targetUrl)) return null
    // Count a click only after checking the actual control's document and
    // parent in the same browser callback as the price/commit operation.
    if (proof) {
      try {
        const claim = (w) => {
          const m = w.__NEPTUNE_IS_MY_WAIFU__
          const rows = [m?.roomInitRes?.data, m?.roomInfoRes?.data?.room_info]
          const ids = key => [...new Set(rows.map(row => String(row?.[key] || '')).filter(x => /^[1-9]\d{0,18}$/.test(x)))]
          const room = ids('room_id'), short = ids('short_id')
          return room.length === 1 && short.length <= 1 ? [room[0], short[0] || ''] : []
        }
        const [topRoom, topShort] = claim(window.top), [room, short] = claim(window)
        if (window.top.location.href !== proof.topUrl || topRoom !== proof.roomId || room !== proof.roomId ||
            (proof.target !== topRoom && proof.target !== topShort) || (topShort && short && topShort !== short)) return null
      } catch { return null }
    }
    if (proofOnly) return true
    const unsafeRe = /充值|支付|购买|盲盒|随机|抽奖|续费|红包|开通|余额不足|包裹|银瓜子/
    const visible = el => !!el && !!el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden'
    const extractUnit = (root) => {
      const panelPrices = [...root.querySelectorAll('.panel-price,.gift-price')].filter(visible)
      if (panelPrices.length) {
        const prices = panelPrices.map(el => (el.innerText || '').trim().match(/^([1-9]\d{0,7})\s*电池$/)?.[1])
        return prices[0] && prices.every(price => price === prices[0]) ? Number(prices[0]) : null
      }
      const matches = [...(root.innerText || '').matchAll(/(?:^|[^\d.,])([1-9]\d{0,7})\s*电池/g)].map(m => Number(m[1]))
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
      const all = card.innerText || ''
      if (!unsafeRe.test(all)) {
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
    }

    // Path B: modern Bilibili inline .gift-item tile hover panel
    if (tileIndex >= 0) {
      const visibleTiles = [...document.querySelectorAll(rawGiftTiles)].filter(visible)
      const tile = visibleTiles[tileIndex]
      if (tile) {
        const cls = String(tile.className || '')
        const all = tile.innerText || ''
        if (!/\b(package|bag)\b/i.test(cls) && !unsafeRe.test(all)) {
          const find = sel => [...tile.querySelectorAll(sel)].filter(visible)
          const title = find('.gift-label,.gift-name,.gift-title,[data-gift-name]')[0]
          const name = (title?.innerText || title?.dataset.giftName || '').trim()
          const unit = extractUnit(tile)
          const qty = find('input:not([type=hidden]):not([type=checkbox]):not([type=radio])')
          const rawBtns = find('button,.send-btn,.gift-send-btn,.send-gift-btn,.bl-button,[role=button],.bottom-btn-section div,.bottom-btn-section span,.bottom-btn-section a')
            .filter(b => /^(赠送|投喂|送出)$/.test((b.innerText || '').trim()))
          const buttons = rawBtns.filter(b => !rawBtns.some(other => other !== b && b.contains(other)))
          const res = verifyAndClick(name, unit, qty, buttons)
          if (res) return { ...res, mode: 'tile' }
        }
      }
    }

    return null
  }, {cards, rawGiftTiles, expected, commit, targetUrl, tileIndex, proof, proofOnly})
}

export async function scan(target, active, mousePage = target, proof = null) {
  const result = []
  const url = target.url()
  if (proof && !await quote(target, null, false, url, -1, proof, true)) return result
  const items = target.locator(giftTiles)
  const count = Math.min(await items.count(), 24)
  for (let index = 0; index < count && active(); index++) {
    try {
      await items.nth(index).hover({timeout:650})
      await wait(300)
      const detail = await quote(target, null, false, url, index, proof)
      if (detail && !result.some(r => r.name === detail.name)) result.push({...detail,index})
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
              const claim = (w) => {
                const m = w.__NEPTUNE_IS_MY_WAIFU__
                const rows = [m?.roomInitRes?.data, m?.roomInfoRes?.data?.room_info]
                const ids = key => [...new Set(rows.map(row => String(row?.[key] || '')).filter(x => /^[1-9]\d{0,18}$/.test(x)))]
                const room = ids('room_id'), short = ids('short_id')
                return room.length === 1 && short.length <= 1 ? [room[0], short[0] || ''] : []
              }
              const [topRoom, topShort] = claim(window.top), [room, short] = claim(window)
              if (window.top.location.href !== expected.proof.topUrl || topRoom !== expected.proof.roomId || room !== expected.proof.roomId ||
                  (expected.proof.target !== topRoom && expected.proof.target !== topShort) || (topShort && short && topShort !== short)) return false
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
    await target.locator(giftTiles).nth(item.index).hover({timeout:900})
    await wait(380)
    const price = await quote(target, null, false, url, item.index, proof)
    if (price?.name !== action.name || price.unit !== action.unit || !allowed()) return 'blocked'
    if (price.supportsQty) {
      const scope = price.mode === 'card' ? target.locator(cards) : target.locator(giftTiles).nth(item.index)
      const input = scope.locator('input:visible:not([type=checkbox]):not([type=radio])')
      if (await input.count() !== 1 || !await bound() || !allowed()) return 'blocked'
      await input.fill(String(action.quantity),{timeout:900})
      await wait(320)
    }
    if (!await quote(target, action, false, url, item.index, proof) || !allowed()) return 'blocked'
    attempted = true
    if (!await quote(target, action, true, url, item.index, proof)) return 'blocked'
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
