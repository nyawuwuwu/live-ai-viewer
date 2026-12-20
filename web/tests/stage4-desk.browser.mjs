import assert from 'node:assert/strict'

// Called only from the completely intercepted, ephemeral desktop/browser fixture.
export async function checkSharedAudio(page, media, navigate, holdState, failNextSave) {
  const audio = page.getByRole('checkbox', {name: '同时共享标签页声音', exact: true})
  const select = page.getByRole('button', {name:'选择标签页', exact:true})
  const stop = page.getByRole('button', {name:'停止观看', exact:true})
  await page.evaluate(() => {
    const fixture = window.syntheticShare = {requests:[], contexts:0, closed:0, nodes:[]}
    const interval = window.setInterval
    window.setInterval = (fn, ms, ...args) => {
      if (ms === 3000) { fixture.tick = fn; return interval.call(window, fn, 60000, ...args) }
      return interval.call(window, fn, ms, ...args)
    }
    const play = HTMLVideoElement.prototype.play
    HTMLVideoElement.prototype.play = function (...args) { fixture.video = this; return play.apply(this, args) }
    const toBlob = HTMLCanvasElement.prototype.toBlob
    HTMLCanvasElement.prototype.toBlob = function (callback, type, ...args) {
      // Delay the JPEG after readWav() has already copied PCM out of the ring.
      if (fixture.holdFrame && type === 'image/jpeg') {
        fixture.holdFrame = false
        fixture.finishFrame = () => toBlob.call(this, callback, type, ...args)
      } else toBlob.call(this, callback, type, ...args)
    }
    class Node { connect() {} disconnect() {this.disconnected = true} }
    class SyntheticContext {
      constructor() { fixture.contexts++ }
      sampleRate = 16000
      destination = new Node()
      createMediaStreamSource() {return new Node()}
      createGain() {return Object.assign(new Node(), {gain:{value:1}})}
      createScriptProcessor() {const p = new Node(); fixture.nodes.push(p); return p}
      async resume() {}
      async close() {fixture.closed++}
    }
    Object.defineProperty(window, 'AudioContext', {configurable:true, value:SyntheticContext})
    Object.defineProperty(navigator.mediaDevices, 'getDisplayMedia', {configurable:true, value:async options => {
      fixture.requests.push(options.audio)
      if (fixture.hold) await new Promise(resolve => {fixture.release = resolve})
      const canvas = document.createElement('canvas')
      canvas.width = canvas.height = 8
      canvas.getContext('2d').fillRect(0, 0, 8, 8)
      const stream = canvas.captureStream(1)
      const track = stream.getVideoTracks()[0]
      requestAnimationFrame(() => {
        canvas.getContext('2d').fillRect(0, 0, 8, 8)
        track.requestFrame()
      })
      Object.defineProperty(track, 'getSettings', {value:()=>({displaySurface:'browser'})})
      // The fake AudioContext ignores its input. A separate synthetic canvas track
      // supplies a valid track object without requesting any real media devices.
      if (options.audio) {
        const sentinel = track.clone()
        Object.defineProperty(stream, 'getAudioTracks', {value:()=>[sentinel]})
        Object.defineProperty(stream, 'getTracks', {value:()=>[track, sentinel]})
      }
      return stream
    }})
  })
  // Start checked, then turn off globally: the launch must ask the browser for video only.
  media.audio_mode = 'api'
  await audio.check()
  await page.getByText(/仅预览不会向听声 API 发送音频。已配置 API 转写/).waitFor()
  media.audio_mode = 'off'
  await page.getByText('全局音频已关闭', {exact:true}).waitFor()
  assert.equal(await audio.isDisabled(), true)
  assert.equal(await audio.isChecked(), false)
  await select.click()
  await stop.waitFor()
  assert.deepEqual(await page.evaluate(() => window.syntheticShare.requests), [false])
  media.audio_mode = 'local'
  await page.getByText(/本地听声（未向听声 API 发送音频）/).first().waitFor()
  assert.equal(await page.evaluate(() => window.syntheticShare.contexts), 0)
  await stop.click()
  await select.waitFor()
  await audio.check()

  // Now the chooser is opened with audio enabled, but the owner disables it before confirming.
  await page.evaluate(() => {window.syntheticShare.hold = true})
  await select.click()
  await page.waitForFunction(() => Boolean(window.syntheticShare.release))
  media.audio_mode = 'off'
  await page.getByText('全局音频已关闭', {exact:true}).waitFor()
  await page.evaluate(() => window.syntheticShare.release())
  await stop.waitFor()
  await page.getByText(/已关音频/).waitFor()
  assert.deepEqual(await page.evaluate(() => window.syntheticShare.requests), [false, true])
  assert.equal(await page.evaluate(() => window.syntheticShare.contexts), 0)
  media.audio_mode = 'local'
  await page.waitForFunction(() => window.syntheticShare.nodes.length === 1)
  media.audio_mode = 'off'
  await page.waitForFunction(() => {
    const f = window.syntheticShare
    return f.closed === 1 && f.nodes[0].disconnected && f.nodes[0].onaudioprocess === null
  })
  media.audio_mode = 'api'
  await page.waitForFunction(() => window.syntheticShare.nodes.length === 2)
  await page.getByText(/未授权听声 API，不发送音频/).first().waitFor()

  await page.waitForFunction(() => window.syntheticShare.video?.videoWidth > 0)
  await page.evaluate(() => {
    const f = window.syntheticShare
    f.holdFrame = true
    f.queued = f.nodes.at(-1).onaudioprocess
    f.queued({inputBuffer:{getChannelData:() => new Float32Array(4096).fill(.5)}})
    f.tick()
  })
  await page.waitForFunction(() => Boolean(window.syntheticShare.finishFrame))
  const old = holdState()
  try {
    await navigate('模型与感知')
    await old.waiting
    const mode = page.locator('#media-audio-mode')
    const save = page.getByRole('button', {name:'保存陪看设置', exact:true})
    await mode.selectOption('off')
    assert.equal(await page.evaluate(() => window.syntheticShare.closed), 1, 'unsaved change is not applied')
    await save.click()
    await page.getByText('设置已保存并实时生效。').waitFor()
    const revoked = await page.evaluate(() => {
      const f = window.syntheticShare
      return f.closed === 2 && f.nodes[1].disconnected && f.nodes[1].onaudioprocess === null
    })
    assert.equal(revoked, true, 'save disables the current tap before the held state poll returns')
    const frameRequest = page.waitForRequest(r => r.url().endsWith('/v1/watch/frame'))
    await page.evaluate(() => {
      const f = window.syntheticShare
      f.queued({inputBuffer:{getChannelData:() => new Float32Array(4096).fill(.75)}})
      f.finishFrame()
    })
    const frame = (await frameRequest).postDataJSON()
    assert.ok(frame.jpeg)
    assert.equal(Object.hasOwn(frame, 'wav'), false, 'the already encoded WAV is discarded')
    failNextSave()
    await mode.selectOption('local')
    await save.click()
    await page.getByRole('alert').filter({hasText:'无法写入本机设置'}).waitFor()
    assert.equal(await page.evaluate(() => window.syntheticShare.contexts), 2, 'failed save may not re-enable')
    const stale = page.waitForResponse(r => r.url().endsWith('/v1/watch/state'))
    old.release()
    assert.equal((await (await stale).json()).audio_mode, 'api')
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
    assert.equal(await page.evaluate(() => window.syntheticShare.contexts), 2, 'stale snapshot may not re-enable')
    await save.click()
    await page.getByText('设置已保存并实时生效。').waitFor()
    await page.waitForFunction(() => window.syntheticShare.contexts === 3)
  } finally { old.release() }
  console.log('PASS same-window acknowledged Settings off abandons already encoded WAV before delayed /state; pending/failed saves and stale snapshot cannot re-enable')
  await navigate('直播陪看')
  await stop.click()
  await select.waitFor()
  assert.equal(await page.evaluate(() => window.syntheticShare.closed), 3)
  console.log('PASS built UI: global off requests video only; chooser race, live off/on, retained cloud-preview warning, and no extra permission prompt')
}

export async function checkCatalogScope(page, origin, navigate) {
  await navigate('模型与感知')
  const catalog = page.locator('#llm-api-catalog')
  const fetchList = catalog.locator('..').getByRole('button')
  const url = page.locator('#llm-api-base-url')
  const key = page.locator('#llm-api-key')
  const base = 'https://synthetic.invalid/PrivateTenant'
  const apiPath = origin + '/v1/watch/model-catalog/api'
  let signalHeld, releaseHeld
  const hasHeld = new Promise(resolve => {signalHeld = resolve})
  const holding = new Promise(resolve => {releaseHeld = resolve})
  const requests = []
  await page.route(apiPath, async route => {
    const body = route.request().postDataJSON()
    requests.push(body)
    let model = body.base_url === base ? 'catalog-capital' : 'catalog-lower'
    if (body.api_key === 'synthetic-draft-B') model = 'catalog-draft-B'
    if (body.api_key === 'synthetic-draft-A') {
      signalHeld()
      await holding
      model = 'catalog-delayed-A'
    }
    // A deliberately delayed completion may already have been canceled by Chromium.
    try { await route.fulfill({json:{status:'ok', truncated:false, models:[{id:model}]}}) }
    catch (error) { if (body.api_key !== 'synthetic-draft-A') throw error }
  })
  await page.getByText('模型列表代理设置', {exact:true}).click()
  const fakeIp = page.getByRole('checkbox', {name:/仅影响 HTTPS 模型列表，保存后生效/})
  assert.equal(await fakeIp.isChecked(), false)
  await fakeIp.check()
  await page.getByRole('button', {name:'保存陪看设置'}).click()
  await page.getByText('设置已保存并实时生效。').waitFor()
  await navigate('直播陪看')
  await navigate('模型与感知')
  await page.getByText('模型列表代理设置', {exact:true}).click()
  assert.equal(await fakeIp.isChecked(), true)
  await url.fill(base)
  await fetchList.click()
  const option = id => catalog.locator('option[value="id:' + id + '"]')
  await option('catalog-capital').waitFor({state:'attached'})
  await url.fill(base.toLowerCase())
  assert.equal(await option('catalog-capital').count(), 0)
  await fetchList.click()
  await option('catalog-lower').waitFor({state:'attached'})
  await url.fill(base)
  await option('catalog-capital').waitFor({state:'attached'})
  assert.equal(await option('catalog-lower').count(), 0)
  await key.fill('synthetic-draft-A')
  assert.equal(await option('catalog-capital').count(), 0)
  await fetchList.click()
  await hasHeld
  await key.fill('synthetic-draft-B')
  await fetchList.click()
  await option('catalog-draft-B').waitFor({state:'attached'})
  await page.getByText(/草稿密钥对应的列表仅在当前页面保留/).waitFor()
  releaseHeld()
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
  assert.equal(await option('catalog-delayed-A').count(), 0)
  assert.equal(await option('catalog-draft-B').count(), 1)
  const names = await page.evaluate(() => Object.keys(localStorage).filter(k => k.startsWith('live-viewer-model-catalog'))
    .map(k => [k, localStorage.getItem(k)]))
  assert.equal(names.length, 1)
  assert.match(names[0][0], /^live-viewer-model-catalog:v2:api:openai_chat:[a-f0-9]{16}$/)
  assert.doesNotMatch(JSON.stringify(names), /PrivateTenant|synthetic\.invalid|synthetic-draft|catalog-draft/)
  assert.equal(requests.some(body => 'allow_proxy_fake_ip' in body), false, 'catalog calls never carry the saved-only proxy opt-in')
  await page.unroute(apiPath)
  console.log('PASS built UI: saved-only Fake-IP option, case-distinct caches and discarded stale credential response')
}
