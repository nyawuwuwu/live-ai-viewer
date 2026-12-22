import assert from 'node:assert/strict'
import {fileURLToPath} from 'node:url'
import {chromium} from 'playwright-core'
import {checkPersonaSwitch} from '../../web/tests/persona-switch.browser.mjs'
import {checkSandboxModelCutover} from '../../web/tests/watch-sandbox.browser.mjs'
import {checkSharedAudio, checkCatalogScope} from '../../web/tests/stage4-desk.browser.mjs'

// Exercise the built desktop UI without a running server, account or model.
const origin = 'http://127.0.0.1:18889'
const dist = new URL('../../src/live_ai_viewer/web_dist/', import.meta.url)
const media = {
  audio_mode: 'off', audio_ready: false, audio_api_provider: 'openai_transcriptions',
  audio_api_model: '', audio_api_base_url: '', audio_api_language: 'zh', audio_api_prompt: '',
  local_asr_engine: 'sensevoice', local_asr_device: 'cuda',
  audio_interval_sec: 6, audio_silence_rms: 0.008, reply_cooldown_sec: 60,
  image_fast_sec: 5, image_slow_sec: 30, frame_diff_threshold: 0.06, hide_cli: true,
  llm_api_model: 'fixture', llm_api_base_url: 'http://127.0.0.1:8000/v1',
  llm_api_provider: 'openai_chat', llm_api_ready: true, llm_api_vision: false,
  llm_api_has_key: false, llm_config_version: '0'.repeat(32),
}
const state = {
  id: '', source: '', room: '', status: 'idle', runner: {phase: 'idle'}, battery_balance: null,
  outputs: {chat: false, gift: false, once: 10, daily: 20, used: 0, day: '2026-12-19', revision: 3,
    menu: [], all_menu: [], notice: '', whitelist: [], scanned: false, scan_pending: false,
    gift_history: [], receipt_in_flight: false},
  lines: [], replies: [], media, sessions: {api: true, codex: false, agy: false}, externalAccess: false,
}
const alternateChromium = process.env.WATCH_TEST_CHROMIUM
const browser = await chromium.launch({
  ...(alternateChromium ? {executablePath: alternateChromium} : {channel: 'msedge'}),
  headless: true, chromiumSandbox: true, args: ['--disable-background-networking', '--disable-component-update',
    '--disable-sync', '--disable-extensions', '--no-first-run', '--host-resolver-rules=MAP * ~NOTFOUND'],
})
try {
  const page = await browser.newPage({serviceWorkers: 'block'})
  page.setDefaultTimeout(6000)
  const errors = []
  const actions = []
  let allowReady = false
  let delayedState
  function holdStateReads() {
    let notify, release
    const arrived = new Promise(r => { notify = r })
    const wait = new Promise(r => { release = r })
    const hold = {notify, wait}
    delayedState = hold
    return {arrived, release() { if (delayedState === hold) delayedState = null; release() }}
  }
  let allowLocalPreview = true
  let starts = 0
  let preflightMode = 'failure'
  let ownerGiftBlocker = ''
  let holdStateReply, failNextMediaSave = false, failNextWatchStop = false
  const holdState = () => {
    let entered, release
    const waiting = new Promise(resolve => {entered = resolve})
    const held = new Promise(resolve => {release = resolve})
    holdStateReply = reply => { entered(); return held.then(reply) }
    const timeout = AbortSignal.timeout(6000)
    return {waiting: Promise.race([waiting, new Promise((_, reject) => timeout.addEventListener(
      'abort', () => reject(Error('old /state response was not captured')), {once:true}))]), release}
  }
  let receiptArrivesDuringGrant = false
  let staleAck = ''
  let tokenEpoch = 0
  let holdWhitelist = null
  let ledgerUnavailable = false
  const ledgerRows = []
  const acknowledged = new Set()
  function reviewOptions() {
    const o = state.outputs
    const next = ledgerRows.find(row => !acknowledged.has(row.key))
    let receipt = null
    if (next && state.id && !ledgerUnavailable && !o.receipt_in_flight) {
      const {key, ...summary} = next
      receipt = {...summary, token: Buffer.from([state.id, o.revision, key, tokenEpoch].join(':')).toString('base64url')}
    }
    return {...o, gift_review_required: Boolean(next || ledgerUnavailable || o.receipt_in_flight), review_receipt: receipt}
  }
  page.on('pageerror', err => errors.push(err.message))
  await page.addInitScript(() => sessionStorage.setItem('live-viewer-desktop', 'x'.repeat(48)))
  await page.route('**/*', async route => {
    const url = new URL(route.request().url())
    if (url.origin !== origin) return route.abort()
    const path = url.pathname
    const send = json => route.fulfill({json})
    if (path === '/ui/' || /^\/ui\/assets\/index-[\w-]+\.(js|css)$/.test(path)) {
      const file = new URL(path === '/ui/' ? 'index.html' : path.slice(4), dist)
      return route.fulfill({path: fileURLToPath(file)})
    }
    if (path === '/ui/desktop') return send({desktop: true})
    if (path === '/v1/status') return send({safety: {paused: false}, platform: 'desktop'})
    // Keep the startup snapshot stale throughout the test.
    if (path === '/v1/watch/preflight') {
      if (preflightMode === 'failure') return route.fulfill({status:503, json:{error:'unavailable'}})
      return send({audio_mode:'off', audio_ready:false, agy:true, codex:false,
        probe_errors:preflightMode === 'partial' ? ['codex'] : []})
    }
    if (path === '/v1/watch/state') {
      const ready = Boolean(state.id && allowReady)
      const running = state.runner.phase === 'running'
      const exact = ready && state.source === 'page'
      const snapshot = {...state, media:{...media}, outputs: reviewOptions(), audio_mode: media.audio_mode, ready,
        exact_room: exact, resolved_room: exact ? state.room : '',
        sessions: exact ? {...state.sessions} : {api:false,codex:false,agy:false},
        capture_epoch: state.source === 'share' ? state.id + '-epoch' : '',
        delivery_room_epoch: ready ? 1 : 0, logged_in: true, allowed: running || state.externalAccess,
        auth_mode: running ? 'managed_api' : state.externalAccess ? 'external' : '',
        cloud_audio_allowed: running, can_write: ready && (running || state.externalAccess),
        owner_message: {run: running ? 'fake-agent-run' : '', available: running, sequence: 0, gift_blocker: ownerGiftBlocker},
        local_preview_jpeg: !ready && state.id && allowLocalPreview ? '/9hzeW50aGV0aWMtb25seS1waXhlbHP/2Q==' : '',
        status: ready ? 'playing' : state.id && allowLocalPreview ? 'room_unverified' : state.status}
      const gate = holdStateReply
      holdStateReply = undefined
      const held = delayedState
      if (held) { held.notify(); await held.wait }
      return gate ? gate(() => send(snapshot)) : send(snapshot)
    }
    if (path === '/v1/watch/start' || path === '/v1/watch/client' || path === '/v1/watch/stop') {
      const body = route.request().postDataJSON()
      actions.push([path, body])
      if (path.endsWith('/start')) {
        const room = body.room.replace(/^https:\/\/live\.bilibili\.com\//, '').replace(/\/$/, '')
        Object.assign(state, {id: 'fake-session-' + ++starts, source: body.source, room, status: 'opening', battery_balance: null})
        return send({id: state.id, capture_epoch: state.source === 'share' ? state.id + '-epoch' : ''})
      }
      if (path.endsWith('/client')) {
        state.runner = {kind: body.kind, phase: 'running', detail: 'fixture'}
        return send(state.runner)
      }
      if (failNextWatchStop) {
        failNextWatchStop = false
        return route.fulfill({status:503, json:{error:'stop_unconfirmed'}})
      }
      Object.assign(state, {id: '', source: '', room: '', status: 'idle', runner: {phase: 'idle'}, battery_balance: null})
      Object.assign(state.outputs, {chat: false, gift: false})
      return send({stopped: true})
    }
    if (path === '/v1/watch/frame') return send({received:true})
    if (path === '/v1/watch/access') {
      const body = route.request().postDataJSON()
      actions.push([path, body])
      state.externalAccess = body.allow
      return send({})
    }
    if (path === '/v1/watch/session/reset') {
      const body = route.request().postDataJSON()
      actions.push([path, body])
      if (body.kind === 'api') return route.fulfill({status: 503, json: {error: 'history_storage_unavailable'}})
      return send({sessions: {...state.sessions}})
    }
    if (['/v1/watch/permissions', '/v1/watch/permissions/revoke', '/v1/watch/rescan',
      '/v1/watch/gift-whitelist', '/v1/watch/gift-review/ack'].includes(path)) {
      const body = route.request().postDataJSON()
      actions.push([path, body])
      const o = state.outputs
      const conflict = code => route.fulfill({status: 409, json: {error: code}})
      if (!state.id || state.id !== body.id) return conflict('stale')
      if (path.endsWith('/revoke')) {
        // Simulate another operator update since this switch was rendered.
        o.revision += 1
        const channels = Object.keys(body).filter(k => k !== 'id')
        if (!channels.length || channels.some(k => !['chat', 'gift'].includes(k) || body[k] !== false)) {
          return conflict('unexpected_write')
        }
        for (const channel of channels) o[channel] = false
      } else if (path.endsWith('/rescan')) {
        o.scanned = true
        o.all_menu = [{name: '合成花', unit: 1}, {name: '合成星', unit: 2}]
        o.menu = o.all_menu.filter(entry => !o.whitelist.length || o.whitelist.includes(entry.name))
      } else {
        if (path.endsWith('/ack') && staleAck) {
          if (staleAck === 'revision') ++o.revision
          else ++tokenEpoch
          staleAck = ''
        }
        if (body.revision !== o.revision) return conflict('stale')
        if (path.endsWith('/gift-whitelist')) {
          if (holdWhitelist) {
            holdWhitelist.started()
            await holdWhitelist.promise
          }
          o.whitelist = body.names
          o.menu = o.all_menu.filter(entry => !body.names.length || body.names.includes(entry.name))
        } else if (path.endsWith('/ack')) {
          if (o.receipt_in_flight) return conflict('gift_review_required')
          if (ledgerUnavailable) return route.fulfill({status: 503, json: {error: 'budget_unavailable'}})
          const current = reviewOptions().review_receipt
          if (!current || body.review_token !== current.token) return conflict('stale_gift_review')
          acknowledged.add(ledgerRows.find(row => !acknowledged.has(row.key)).key)
        } else {
          if (!allowReady || state.runner.phase !== 'running') return conflict('unexpected_write')
          if (body.gift && !o.gift) {
            if (receiptArrivesDuringGrant) { o.receipt_in_flight = true; receiptArrivesDuringGrant = false }
            if (reviewOptions().gift_review_required) return conflict('gift_review_required')
          }
          Object.assign(o, {chat: body.chat, gift: body.gift})
        }
      }
      o.revision += 1
      return send(reviewOptions())
    }
    if (path === '/v1/watch/cli-models') return send({codex: [], agy: []})
    if (path === '/v1/watch/media') {
      if (route.request().method() === 'POST') {
        if (failNextMediaSave) {
          failNextMediaSave = false
          return route.fulfill({status:503, json:{error:'media_storage_unavailable'}})
        }
        Object.assign(media, route.request().postDataJSON())
        media.audio_ready = media.audio_mode === 'api' && Boolean(media.audio_api_model)
      }
      return send(media)
    }
    return route.fulfill({status: 404, json: {error: 'unavailable'}})
  })
  await page.goto(origin + '/ui/')
  const navigate = label => page.locator('nav').getByRole('button', {name: label, exact: true}).click()
  const badge = label => page.locator('[aria-label="本机运行体检"]').getByText('听声：' + label)
  const preflightPanel = page.locator('[aria-label="本机运行体检"]')
  await preflightPanel.getByRole('alert').filter({hasText:'本机预检失败'}).waitFor()
  preflightMode = 'partial'
  await preflightPanel.getByRole('button', {name:'刷新预检'}).click()
  await preflightPanel.getByRole('alert').filter({hasText:'部分预检失败：Codex'}).waitFor()
  await preflightPanel.getByText('Codex：检测失败').waitFor()
  await preflightPanel.getByText('反重力：可用').waitFor()
  preflightMode = 'ok'
  await preflightPanel.getByRole('button', {name:'刷新预检'}).click()
  await preflightPanel.getByRole('alert').waitFor({state:'hidden'})
  console.log('PASS full and partial preflight failure; refresh recovers and preserves unrelated probe results')
  await badge('已关闭').waitFor()
  for (const [mode, label] of [['api', '已配置'], ['local', '本地待配置'], ['off', '已关闭']]) {
    await navigate('模型与感知')
    await page.locator('#media-audio-mode').selectOption(mode)
    if (mode === 'api') {
      await page.locator('#media-api-base-url').fill('http://127.0.0.1:8000/v1')
      await page.locator('#media-api-model').fill('fixture')
    }
    await page.getByRole('button', {name: '保存陪看设置'}).click()
    await page.getByText('设置已保存并实时生效。').waitFor()
    await navigate('直播陪看')
    await badge(label).waitFor()
    assert.equal(await badge(label).evaluate(el => el.classList.contains('positive')), mode === 'api')
  }
  console.log('PASS desktop audio status after saving API, local and off modes')

  await page.getByRole('button', {name: '自定义 API', exact: true}).click()
  await page.getByText('未选择直播', {exact: true}).waitFor()
  await page.locator('#watch-room').fill('https://live.bilibili.com/42/')
  const launch = page.getByRole('button', {name: '一键启动观众'})
  const chatSwitch = page.getByRole('switch', {name: '发弹幕'})
  const giftSwitch = page.getByRole('switch', {name: '送礼物'})
  assert.equal(await chatSwitch.isDisabled(), true)
  assert.equal(await giftSwitch.isDisabled(), true)
  assert.equal(await page.getByRole('button', {name: '预设发弹幕'}).count(), 0)
  assert.equal(await page.getByRole('button', {name: '预设送礼物'}).count(), 0)
  // A configured ASR service is not consent to use it in preview.
  Object.assign(media, {audio_mode: 'api', audio_ready: true})
  await page.getByText(/仅预览不会向听声 API 发送音频。已配置 API 转写/).waitFor()
  await page.getByRole('button', {name: '仅预览'}).click()
  await page.getByText('已选择 · 本地预览', {exact: true}).waitFor()
  await page.getByAltText('本地直播预览画面').waitFor()
  assert.equal(await page.getByText('等待确认房间', {exact: true}).count(), 0)
  assert.equal(await chatSwitch.isDisabled(), true)
  assert.equal(await giftSwitch.isDisabled(), true)
  assert.deepEqual(actions, [['/v1/watch/start', {source: 'page', room: 'https://live.bilibili.com/42/', allow_cloud_audio: false}]])
  await page.getByText('账号当前余额：未读取（登录后看播可见）', {exact:true}).waitFor()
  allowReady = true
  state.battery_balance = 0
  await page.getByText('已选择', {exact: true}).waitFor()
  await page.getByText('账号当前余额：0 电池（约 0.0元，仅本机可见）', {exact:true}).waitFor()
  state.battery_balance = 128
  const oldWallet = page.getByText('账号当前余额：128 电池（约 12.8元，仅本机可见）', {exact:true})
  await oldWallet.waitFor()
  const oldRead = holdStateReads()
  await oldRead.arrived
  await page.evaluate(() => {
    Object.defineProperty(document, 'hidden', {value:true, configurable:true})
    document.dispatchEvent(new Event('visibilitychange'))
  })
  await oldWallet.waitFor({state:'detached'})
  const docReturn = holdStateReads()
  state.battery_balance = 129
  await page.evaluate(() => {
    delete document.hidden
    document.dispatchEvent(new Event('visibilitychange'))
  })
  await docReturn.arrived
  const staleReply = page.waitForResponse(async response => response.url().endsWith('/v1/watch/state') &&
    (await response.json().catch(() => ({}))).battery_balance === 128)
  oldRead.release()
  await staleReply
  await page.getByText('账号当前余额：未读取（登录后看播可见）', {exact:true}).waitFor()
  assert.equal(await oldWallet.count(), 0)
  docReturn.release()
  const currentWallet = page.getByText('账号当前余额：129 电池（约 12.9元，仅本机可见）', {exact:true})
  await currentWallet.waitFor()
  await navigate('模型与感知')
  await currentWallet.waitFor({state:'detached'})
  state.battery_balance = 130
  const panelReturn = holdStateReads()
  await navigate('直播陪看')
  await panelReturn.arrived
  assert.equal(await currentWallet.count(), 0)
  await page.getByText('账号当前余额：未读取（登录后看播可见）', {exact:true}).waitFor()
  panelReturn.release()
  await page.getByText('账号当前余额：130 电池（约 13.0元，仅本机可见）', {exact:true}).waitFor()
  assert.equal(await page.getByAltText('本地直播预览画面').count(), 0)
  assert.equal(await chatSwitch.isDisabled(), true)
  const noAudio = page.getByText('未授权听声 API，不发送音频', {exact: true})
  await noAudio.waitFor()
  await page.getByRole('button', {name: '允许外部接入'}).click()
  await page.getByRole('button', {name: '撤销外部授权'}).waitFor()
  await noAudio.waitFor()
  assert.equal(actions.filter(([path]) => path === '/v1/watch/client').length, 0)
  await page.getByRole('button', {name: '撤销外部授权'}).click()
  const reset = page.getByRole('button', {name: '清除并新开会话'})
  await reset.click()
  await page.getByRole('alert').filter({hasText: '未能从本机清除会话记录'}).waitFor()
  assert.deepEqual(actions.at(-1), ['/v1/watch/session/reset', {id: 'fake-session-1', kind: 'api'}])
  assert.equal(await reset.isVisible(), true)
  console.log('PASS local preview and external MCP do not imply cloud audio; reset 503 is visible')
  const engines = page.getByRole('group', {name: '选择启动方式', exact: true})
  for (const [kind, label] of [['codex', 'Codex CLI'], ['agy', '反重力 CLI']]) {
    await engines.getByRole('button', {name: label, exact: true}).click()
    assert.equal(await reset.count(), 0)
    await page.getByRole('button', {name: '清除该房间会话', exact: true}).click()
    await page.getByRole('status').filter({hasText: '已清除该房间的 ' + label + ' 会话记录。'}).waitFor()
    assert.deepEqual(actions.at(-1), ['/v1/watch/session/reset', {id: 'fake-session-1', kind}])
  }
  console.log('PASS canonically verified CLI rooms allow a scoped reset without an advertised reusable session')
  await engines.getByRole('button', {name: '自定义 API', exact: true}).click()
  await page.getByRole('button', {name: '允许并启动 自定义 API'}).click()
  await page.getByText('自定义 API · 运行中').waitFor()
  assert.equal(actions.filter(([path]) => path === '/v1/watch/permissions').length, 0)
  ownerGiftBlocker = 'midnight_guard'
  await page.getByText(/北京时间 23:59:45 至 23:59:59 暂停送礼/).waitFor()
  ownerGiftBlocker = ''
  const watchId = state.id
  await page.getByRole('button', {name: '扫描礼物', exact: true}).click()
  const flower = page.getByRole('button', {name: /合成花/})
  await flower.waitFor()
  assert.deepEqual(actions.at(-1), ['/v1/watch/rescan', {id: watchId}])
  assert.equal(await giftSwitch.getAttribute('aria-checked'), 'false')
  const scanRevision = state.outputs.revision
  let wlStarted, wlRelease
  const wlStartedPromise = new Promise(r => { wlStarted = r })
  holdWhitelist = { started: wlStarted, promise: new Promise(r => { wlRelease = r }) }
  await flower.click()
  await wlStartedPromise
  assert.equal(await giftSwitch.isDisabled(), true, 'gift toggle must stay disabled while whitelist saves')
  wlRelease()
  holdWhitelist = null
  await page.getByRole('button', {name: /合成花/, pressed: true}).waitFor()
  assert.equal(await giftSwitch.isDisabled(), false)
  assert.deepEqual(actions.at(-1), ['/v1/watch/gift-whitelist', {id: watchId, revision: scanRevision, names: ['合成花']}])
  assert.equal(actions.some(([path]) => path === '/v1/watch/permissions'), false)

  const chatRevision = state.outputs.revision
  await chatSwitch.click()
  await page.getByRole('switch', {name: '发弹幕', checked: true}).waitFor()
  assert.deepEqual(actions.at(-1), ['/v1/watch/permissions', {id: watchId, revision: chatRevision, chat: true, gift: false}])
  const giftRevision = state.outputs.revision
  await giftSwitch.click()
  await page.getByRole('switch', {name: '送礼物', checked: true}).waitFor()
  assert.equal(await giftSwitch.getAttribute('aria-checked'), 'true')
  assert.ok((await giftSwitch.getAttribute('aria-describedby')).includes('watch-gift-scope'))
  const tabWarning = page.getByText(/关闭工作台标签页.*屏幕共享/)
  await tabWarning.waitFor()
  assert.match(await tabWarning.innerText(), /不会停止后台观看.*不会关闭已开启的送礼[\s\S]*停止观看.*退出/)
  assert.ok((await giftSwitch.getAttribute('aria-describedby')).split(' ').includes(await tabWarning.getAttribute('id')))
  assert.deepEqual(actions.at(-1), ['/v1/watch/permissions', {
    id: watchId, revision: giftRevision, chat: true, gift: true,
  }])
  await chatSwitch.click()
  await page.getByRole('switch', {name: '发弹幕', checked: false}).waitFor()
  assert.deepEqual(actions.at(-1), ['/v1/watch/permissions/revoke', {id: watchId, chat: false}])
  assert.equal(await giftSwitch.getAttribute('aria-checked'), 'true')
  let wlOffStarted, wlOffRelease
  const wlOffStartedPromise = new Promise(r => { wlOffStarted = r })
  holdWhitelist = { started: wlOffStarted, promise: new Promise(r => { wlOffRelease = r }) }
  await page.getByRole('button', {name: /合成星/}).click()
  await wlOffStartedPromise
  assert.equal(await giftSwitch.isDisabled(), false, 'disabling gift must stay available during whitelist save')
  wlOffRelease()
  holdWhitelist = null
  await page.getByRole('button', {name: /合成星/, pressed: true}).waitFor()
  await giftSwitch.click()
  await page.getByRole('switch', {name: '送礼物', checked: false}).waitFor()
  assert.deepEqual(actions.at(-1), ['/v1/watch/permissions/revoke', {id: watchId, gift: false}])
  console.log('PASS scan/edit with gift off, revision-fenced grants and independent revokes after stale revision')

  receiptArrivesDuringGrant = true
  const staleGrantRevision = state.outputs.revision
  await giftSwitch.click()
  await page.getByText(/还有未决互动回执/).waitFor()
  assert.deepEqual(actions.at(-1), ['/v1/watch/permissions', {id: watchId, revision: staleGrantRevision, chat: false, gift: true}])
  assert.equal(await giftSwitch.isDisabled(), true)
  const ack = page.getByRole('button', {name: '我已在 B 站核对这一笔'})
  assert.equal(await ack.count(), 0)

  // Model a new process/watch: no in-memory receipt history, just unresolved ledger rows.
  const stopWatch = page.getByRole('button', {name: '停止观看', exact: true})
  failNextWatchStop = true
  await stopWatch.click()
  await page.getByRole('alert').filter({hasText:'尚未确认旧的后台观看窗口已关闭'}).waitFor()
  assert.equal(await launch.count(), 0, 'unconfirmed prior closure cannot be reported as an idle watcher')
  await stopWatch.click()
  await launch.waitFor()
  await page.getByText(/账号当前余额：/).waitFor({state: 'hidden'})
  console.log('PASS rejected ordinary stop explains that the old viewer must be closed before restart')
  const orphan = {key: 'orphan', reference: 'ABCD01234567', day: '2026-12-18', name: '上次合成星', quantity: 2, unit: 3, total: 6, delivery: 'pending'}
  const unknown = {key: 'unknown', reference: 'ABCD01234568', day: '2026-12-19', name: '上次合成花', quantity: 1, unit: 2, total: 2, delivery: 'unknown'}
  const twin = {...unknown, key:'unknown-twin', reference:'ABCD01234569'}
  ledgerRows.push(orphan, unknown, twin)
  const unchangedLedger = structuredClone(ledgerRows)
  ledgerUnavailable = true
  Object.assign(state.outputs, {revision: 0, menu: [], all_menu: [], scanned: false, used: unknown.total,
    gift_history: [], receipt_in_flight: false})
  await launch.click()
  await page.getByText('自定义 API · 运行中').waitFor()
  const restartedId = state.id
  assert.notEqual(restartedId, watchId)
  await page.getByText(/暂时无法读取可核对的送礼记录/).waitFor()
  await page.getByText('账号当前余额：未读取（登录后看播可见）', {exact:true}).waitFor()
  assert.equal(await page.getByText(/余额：\d+ 电池/).count(), 0)
  state.battery_balance = 207
  await page.getByText('账号当前余额：207 电池（约 20.7元，仅本机可见）', {exact:true}).waitFor()
  assert.equal(await giftSwitch.isDisabled(), true)
  assert.equal(await ack.count(), 0)
  ledgerUnavailable = false
  const review = page.locator('#watch-gift-review')
  const shownOrphan = review.getByText(/账本日 2026-12-18.*上次合成星.*× 2.*单个 3 电池，合计 6 电池.*未收到最终回执/)
  await shownOrphan.waitFor()
  const reference = value => review.getByText('本地核对编号（非平台订单号）：' + value, {exact:true})
  await reference(orphan.reference).waitFor()
  assert.equal(await review.getByText(/上次合成花/).count(), 0)
  assert.equal(await page.getByText(/本场送礼记录/).count(), 0)
  await ack.waitFor()
  assert.equal(await giftSwitch.isDisabled(), true)
  const ackRequest = () => ['/v1/watch/gift-review/ack', {
    id: restartedId, revision: state.outputs.revision, review_token: reviewOptions().review_receipt.token,
  }]
  const beforeRevisionConflict = ackRequest()
  assert.equal((await review.textContent()).includes(beforeRevisionConflict[1].review_token), false)
  staleAck = 'revision'
  await ack.click()
  await page.getByRole('alert').filter({hasText: '本次操作未生效'}).waitFor()
  assert.deepEqual(actions.at(-1), beforeRevisionConflict)
  assert.equal(await giftSwitch.isDisabled(), true)
  const beforeTokenConflict = ackRequest()
  staleAck = 'token'
  await ack.click()
  await page.getByRole('alert').filter({hasText: '待核对记录已更新，本次未确认'}).waitFor()
  assert.deepEqual(actions.at(-1), beforeTokenConflict)
  assert.equal(acknowledged.size, 0)
  assert.equal(await giftSwitch.isDisabled(), true)
  const freshOrphanAck = ackRequest()
  await ack.click()
  await review.getByText(/账本日 2026-12-19.*上次合成花.*× 1.*合计 2 电池.*结果不明/).waitFor()
  assert.deepEqual(actions.at(-1), freshOrphanAck)
  assert.equal(await shownOrphan.count(), 0)
  assert.equal(await giftSwitch.isDisabled(), true)
  await reference(unknown.reference).waitFor()
  assert.equal(await reference(twin.reference).count(), 0)
  const unknownAck = ackRequest()
  await ack.click()
  await reference(twin.reference).waitFor()
  assert.deepEqual(actions.at(-1), unknownAck)
  assert.equal(await reference(unknown.reference).count(), 0)
  assert.equal(await giftSwitch.isDisabled(), true)
  assert.equal(await giftSwitch.getAttribute('aria-checked'), 'false')
  const twinAck = ackRequest()
  await ack.click()
  await ack.waitFor({state: 'hidden'})
  assert.deepEqual(actions.at(-1), twinAck)
  assert.equal(await giftSwitch.getAttribute('aria-checked'), 'false')
  assert.equal(state.outputs.used, unknown.total)
  assert.deepEqual(ledgerRows, unchangedLedger)
  assert.deepEqual([...acknowledged], [orphan.key, unknown.key, twin.key])
  console.log('PASS identical same-day receipts display distinct local references, progress separately and never re-arm the switch')
  await giftSwitch.click() // separate explicit enable after both reviews
  await page.getByRole('switch', {name: '送礼物', checked: true}).waitFor()
  console.log('PASS active pending, unavailable ledger and post-restart receipts lock gifts; exact one-by-one ACK rejects stale revision and token without settling or re-arming')
  await stopWatch.click()
  await launch.waitFor()

  allowReady = false
  allowLocalPreview = false
  await launch.click()
  await page.getByText('等待指定房间的画面或弹幕…').waitFor()
  await page.getByRole('button', {name: '停止启动并结束观看'}).click()
  await launch.waitFor()
  assert.equal(actions.filter(([path]) => path === '/v1/watch/permissions').length, 4)
  assert.equal(actions.filter(([path]) => path === '/v1/watch/client').length, 2)
  assert.deepEqual(actions.at(-1), ['/v1/watch/stop', {id: 'fake-session-3'}])
  await page.getByRole('button', {name: '共享标签页', exact: true}).click()
  assert.equal(await giftSwitch.isDisabled(), true)
  await checkSharedAudio(page, media, navigate, holdState, () => {failNextMediaSave = true})
  await checkCatalogScope(page, origin, navigate)
  await checkPersonaSwitch(page, origin, navigate)
  await checkSandboxModelCutover(page, origin, navigate)
  assert.deepEqual(errors, [])
  console.log('PASS direct interaction switches and launch cancellation (mock HTTP only)')
} finally {
  await browser.close()
}
