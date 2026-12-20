import assert from 'node:assert/strict'
import {fileURLToPath} from 'node:url'
import {chromium} from 'playwright-core'

// Every URL is intercepted, the tab stream is a painted canvas, all API results are fixtures.
const origin = 'http://127.0.0.1:18917'
const dist = new URL('../../src/live_ai_viewer/web_dist/', import.meta.url)
const saved = 'own-synthetic-desktop-session-for-regression-only'
const args = ['--disable-background-networking', '--disable-component-update', '--disable-sync',
  '--disable-extensions', '--no-first-run', '--host-resolver-rules=MAP * ~NOTFOUND']
async function bounded(promise, label) {
  const timeout = AbortSignal.timeout(6000)
  return Promise.race([promise, new Promise((_, reject) => timeout.addEventListener('abort',
    () => reject(Error(label)), {once:true}))])
}

function latch() {
  let open
  const wait = new Promise(resolve => {open = resolve})
  return {wait, open}
}

const browser = await chromium.launch({
  ...(process.env.WATCH_TEST_CHROMIUM ? {executablePath: process.env.WATCH_TEST_CHROMIUM} : {channel: 'msedge'}),
  args, headless: true, chromiumSandbox: true,
})
try {
  for (const scenario of ['capture', 'quick']) {
    const page = await browser.newPage({serviceWorkers: 'block'})
    page.setDefaultTimeout(7000)
    const errors = []
    const aborted = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('requestfailed', req => {
      if (req.url().endsWith('/v1/watch/frame')) aborted.push(req.failure()?.errorText)
    })
    await page.addInitScript(({token, scenario}) => {
      sessionStorage.setItem('live-viewer-desktop', token)
      if (scenario === 'quick') {
        // Deliberately allow a ready response from the fake transport after cancellation.
        const fetch = window.fetch.bind(window)
        window.fetch = async (input, init) => {
          if (input !== '/v1/watch/state') return fetch(input, init)
          const response = await fetch(input, {...init, signal:undefined})
          // Verify the synthetic transport really got the stale body before
          // OperatorApi can discard its branch due to the canceled signal.
          if ((await response.clone().json()).ready) window.lateReadyReceived = true
          return response
        }
      }
      const interval = window.setInterval
      window.setInterval = (fn, ms, ...args) => {
        if (ms === 3000) { window.fixtureTick = fn; return interval.call(window, fn, 60000, ...args) }
        return interval.call(window, fn, ms, ...args)
      }
      const play = HTMLVideoElement.prototype.play
      HTMLVideoElement.prototype.play = function (...args) { window.fixtureVideo = this; return play.apply(this, args) }
      class FakeNode { connect() {} disconnect() {this.disconnected = true} }
      window.fixtureProcessors = []
      class FakeAudioContext {
        sampleRate = 16000
        destination = new FakeNode()
        createMediaStreamSource() {return new FakeNode()}
        createGain() {return Object.assign(new FakeNode(), {gain:{value:1}})}
        createScriptProcessor() {const proc = new FakeNode(); window.fixtureProcessors.push(proc); return proc}
        async resume() {}
        async close() {}
      }
      Object.defineProperty(window, 'AudioContext', {value:FakeAudioContext})
      Object.defineProperty(navigator.mediaDevices, 'getDisplayMedia', {value: async options => {
        const canvas = document.createElement('canvas')
        canvas.width = canvas.height = 4
        canvas.getContext('2d').fillRect(0, 0, 4, 4)
        const stream = canvas.captureStream(1)
        const track = stream.getVideoTracks()[0]
        Object.defineProperty(track, 'getSettings', {value: () => ({displaySurface: 'browser'})})
        window.fixtureTrack = track
        if (options.audio) {
          const sentinel = track.clone()
          window.fixtureAudioTrack = sentinel
          Object.defineProperty(stream, 'getAudioTracks', {value:()=>[sentinel]})
          Object.defineProperty(stream, 'getTracks', {value:()=>[track, sentinel]})
        }
        requestAnimationFrame(() => {
          canvas.getContext('2d').fillRect(0, 0, 4, 4)
          track.requestFrame()
        })
        return stream
      }})
    }, {token:saved, scenario})
    const media = {audio_mode:scenario === 'capture' ? 'local' : 'off', llm_api_ready:true, llm_api_model:'fixture', llm_api_base_url:'http://127.0.0.1:8321'}
    const outputs = {chat:false, gift:false, once:0, daily:0, used:0, day:'2026-01-01', revision:1,
      menu:[], whitelist:[], notice:'', gift_history:[]}
    let mode = '', reading = false, id = '', source = '', clients = 0, stops = 0, frames = 0
    let holdState = false, ordinaryStops = 0
    const stopFailures = ['network', 503, 403]
    const frameSent = latch(), allowFrame409 = latch(), staleSeen = latch(), allowStaleState = latch(), allowStopLoss = latch()
    const readySeen = latch(), allowLateReady = latch()
    await page.route('**/*', route => {
      const url = new URL(route.request().url())
      if (url.origin !== origin) return route.abort()
      const path = url.pathname
      const send = (json, status = 200) => route.fulfill({json, status})
      if (path === '/ui/' || /^\/ui\/assets\/index-[\w-]+\.(js|css)$/.test(path)) {
        return route.fulfill({path: fileURLToPath(new URL(path === '/ui/' ? 'index.html' : path.slice(4), dist))})
      }
      if (path === '/ui/desktop') return send({desktop:true})
      if (path === '/v1/status') return send({safety:{paused:false}})
      if (path === '/v1/watch/preflight') return send({audio_mode:'off', llm_api_ready:true})
      if (path === '/v1/watch/start') {
        source = route.request().postDataJSON().source
        id = 'synthetic-' + scenario
        return send({id, capture_epoch:'synthetic-epoch'})
      }
      if (path === '/v1/watch/state') {
        const payload = {id, source, room: source === 'page' ? '42' : '',
          status:id ? source === 'share' ? 'playing' : 'opening' : 'idle',
          runner:{kind:'',phase:'idle',detail:''}, allowed:Boolean(mode), auth_mode:mode, external:reading,
          capture_epoch:'synthetic-epoch', ready:source === 'share', exact_room:false,
          can_write:false, outputs, media, lines:[], replies:[], version:0, jpeg:'', audio:false}
        if (scenario === 'quick' && source === 'page') {
          readySeen.open()
          return allowLateReady.wait.then(() => send({...payload, ready:true, exact_room:true, status:'playing'}))
        }
        if (holdState) {
          staleSeen.open()
          return allowStaleState.wait.then(() => send({...payload, id:'', source:'', status:'idle', ready:false, capture_epoch:''}))
        }
        return send(payload)
      }
      if (path === '/v1/watch/frame') {
        frames++
        frameSent.open()
        return allowFrame409.wait.then(() => send({error:'inactive'}, 409)).catch(error => {
          if (!aborted.length) throw error
        })
      }
      if (path === '/v1/watch/access') {
        mode = route.request().postDataJSON().allow ? 'external' : ''
        return send({allowed:Boolean(mode)})
      }
      if (path === '/v1/watch/mcp-info') return send({watch_id:id, watch_active:Boolean(id), source,
        bridge_ready:true, watch_ready:source === 'share', allowed:Boolean(mode), auth_mode:mode,
        // Deliberately no task; a managed grant must still never look like external permission.
        runner_active:false, external_connected:reading, agent_age:0})
      if (path === '/v1/watch/emergency-stop') {
        assert.equal(route.request().method(), 'POST')
        assert.equal(route.request().postData(), null)
        const failure = stopFailures[stops++]
        if (failure === 'network') return allowStopLoss.wait.then(() => route.abort('connectionreset'))
        if (failure) return send({error:'unconfirmed'}, failure)
        return send({stopped:true})
      }
      if (path === '/v1/watch/stop') { ordinaryStops++; return send({stopped:true}) }
      if (path === '/v1/watch/client') clients++
      return send({error:'unexpected'}, 404)
    })
    await page.goto(origin + '/ui/')
    const button = name => page.getByRole('button', {name, exact:true})
    const nav = name => page.locator('nav').getByRole('button', {name, exact:true}).click()
    if (scenario === 'capture') {
      await button('共享标签页').click()
      await page.getByRole('checkbox', {name:'同时共享标签页声音', exact:true}).check()
      await button('选择标签页').click()
      await button('允许外部接入').click()
      await button('撤销外部授权').waitFor()
      assert.equal(await button('允许并启动 Codex CLI').isDisabled(), true)
      await nav('外部接入')
      await page.getByText('已允许外部 MCP', {exact:true}).waitFor()
      await button('撤销授权').waitFor()
      await page.getByText('未连接', {exact:true}).waitFor()
      mode = 'managed_api'
      await page.getByText('内置客户端使用中 · 未授权外部', {exact:true}).waitFor()
      assert.equal(await button('允许外部 MCP 客户端陪看').isDisabled(), true)
      await nav('直播陪看')
      await page.waitForFunction(() => window.fixtureVideo?.videoWidth > 0 && window.fixtureProcessors.length === 1)
      await page.evaluate(() => window.fixtureTick())
      await bounded(frameSent.wait, 'synthetic frame did not enter hold')
      holdState = true
      await bounded(staleSeen.wait, 'old /state response was not captured')
    } else {
      await button('自定义 API').click()
      await page.locator('#watch-room').fill('42')
      await button('一键启动观众').click()
      await page.getByText('等待指定房间的画面或弹幕…', {exact:true}).waitFor()
      await bounded(readySeen.wait, 'quick bootstrap did not read the held room state')
    }
    for (let i = 0; i < stopFailures.length; i++) {
      await button('退出').click()
      if (scenario === 'capture' && i === 0) {
        try {
          await button('正在停止…').waitFor()
          const idle = page.waitForResponse(r => r.url().endsWith('/v1/watch/state'))
          allowStaleState.open()
          assert.equal((await (await idle).json()).id, '')
          allowFrame409.open()
          const mediaSuspended = await page.evaluate(() => window.fixtureTrack.readyState === 'live'
            && window.fixtureAudioTrack.readyState === 'live' && !window.fixtureTrack.enabled && !window.fixtureAudioTrack.enabled
            && window.fixtureVideo.paused && window.fixtureProcessors[0]?.onaudioprocess === null)
          assert.equal(mediaSuspended, true, 'pending logout suspends media without releasing the selected tracks')
          await button('停止观看').waitFor()
        } finally { allowStopLoss.open() }
      } else if (scenario === 'quick' && i === 0) {
        try {
          await button('正在停止…').waitFor()
          allowLateReady.open()
          await page.waitForFunction(() => window.lateReadyReceived === true)
          await page.getByText(/已暂停自动启动/).waitFor()
          assert.equal(await button('停止启动并结束观看').isEnabled(), true)
          assert.equal(clients, 0, 'late ready must not launch while emergency stop is unconfirmed')
        } finally { allowStopLoss.open() }
      }
      await page.getByRole('alert').filter({hasText:'停止后端陪看失败'}).waitFor()
      assert.equal(await page.evaluate(() => sessionStorage.getItem('live-viewer-desktop')), saved)
      if (scenario === 'capture') {
        assert.equal(await page.evaluate(() => window.fixtureTrack.readyState), 'live')
        await button('停止观看').waitFor()
        await page.evaluate(() => {
          window.fixtureTick()
          return new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
        })
        assert.equal(frames, 1, 'a failed attempt must not resume uploads')
        assert.equal(await page.evaluate(() => window.fixtureProcessors.length), 1)
        assert.ok(aborted.includes('net::ERR_ABORTED'), 'unconfirmed logout aborts the already sent request')
      } else {
        assert.equal(await button('停止启动并结束观看').isEnabled(), true)
        assert.equal(clients, 0)
        assert.equal(ordinaryStops, 0, 'unconfirmed logout keeps manual stop without sending it automatically')
      }
    }
    await button('退出').click()
    await page.getByRole('heading', {name:'请从启动窗口重新打开'}).waitFor()
    assert.equal(await page.evaluate(() => sessionStorage.getItem('live-viewer-desktop')), null)
    if (scenario === 'capture') await page.waitForFunction(() =>
      window.fixtureTrack.readyState === 'ended' && window.fixtureAudioTrack.readyState === 'ended')
    assert.equal(clients, 0)
    assert.equal(stops, stopFailures.length + 1)
    assert.deepEqual(errors, [])
    await page.close()
    console.log('PASS built UI: failed logout preserved session and ' + scenario + '; confirmed retry released it')
    if (scenario === 'capture') console.log('PASS logout pending/lost/503/403 suspends sampling and aborts uploads; overlapping frame 409 and idle state cannot release or re-arm')
    else console.log('PASS late ready after lost/503/403 logout never launches; exact manual stop remains available until confirmed logout')
  }
} finally {
  await browser.close()
}
