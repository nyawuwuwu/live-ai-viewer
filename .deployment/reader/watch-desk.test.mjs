import assert from 'node:assert/strict'
import {fileURLToPath} from 'node:url'
import {chromium} from 'playwright-core'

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
}
const state = {
  id: '', source: '', room: '', status: 'idle', runner: {phase: 'idle'},
  outputs: {chat: false, gift: false, once: 10, daily: 20, used: 0, day: '2026-12-19', revision: 3, menu: [], notice: '', whitelist: []},
  lines: [], replies: [], media,
}
const alternateChromium = process.env.WATCH_TEST_CHROMIUM
const browser = await chromium.launch(alternateChromium
  ? {executablePath: alternateChromium, headless: true}
  : {channel: 'msedge', headless: true, chromiumSandbox: true})
try {
  const page = await browser.newPage()
  page.setDefaultTimeout(6000)
  const errors = []
  const actions = []
  let allowReady = false
  let starts = 0
  page.on('pageerror', err => errors.push(err.message))
  await page.addInitScript(() => sessionStorage.setItem('live-viewer-desktop', 'x'.repeat(48)))
  await page.route('**/*', route => {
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
    if (path === '/v1/watch/preflight') return send({audio_mode: 'off', audio_ready: false})
    if (path === '/v1/watch/state') {
      const ready = Boolean(state.id && allowReady)
      const running = state.runner.phase === 'running'
      return send({...state, audio_mode: media.audio_mode, ready, exact_room: ready,
        delivery_room_epoch: ready ? 1 : 0, logged_in: true, allowed: running, can_write: ready && running,
        owner_message: {run: running ? 'fake-agent-run' : '', available: running, sequence: 0},
        status: ready ? 'playing' : state.status})
    }
    if (path === '/v1/watch/start' || path === '/v1/watch/client' || path === '/v1/watch/stop') {
      const body = route.request().postDataJSON()
      actions.push([path, body])
      if (path.endsWith('/start')) {
        const room = body.room.replace(/^https:\/\/live\.bilibili\.com\//, '').replace(/\/$/, '')
        Object.assign(state, {id: 'fake-session-' + ++starts, source: body.source, room, status: 'opening'})
        return send({id: state.id})
      }
      if (path.endsWith('/client')) {
        state.runner = {kind: body.kind, phase: 'running', detail: 'fixture'}
        return send(state.runner)
      }
      Object.assign(state, {id: '', source: '', room: '', status: 'idle', runner: {phase: 'idle'}})
      Object.assign(state.outputs, {chat: false, gift: false})
      return send({stopped: true})
    }
    if (path === '/v1/watch/permissions') {
      const body = route.request().postDataJSON()
      actions.push([path, body])
      if (!allowReady || state.runner.phase !== 'running' || state.id !== body.id ||
          body.confirmation?.run !== 'fake-agent-run') return route.fulfill({status: 409, json: {error: 'unexpected_write'}})
      Object.assign(state.outputs, {chat: body.chat, gift: body.gift, revision: state.outputs.revision + 1})
      return send(state.outputs)
    }
    if (path === '/v1/watch/cli-models') return send({codex: [], agy: []})
    if (path === '/v1/watch/media') {
      if (route.request().method() === 'POST') {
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
  const confirm = page.getByRole('button', {name: '启用本场选择'})
  const draftChat = page.getByRole('button', {name: '预设发弹幕'})
  const draftGift = page.getByRole('button', {name: '预设送礼物'})
  await draftChat.click()
  await draftGift.click()
  assert.deepEqual(actions, [])
  assert.equal(await confirm.isDisabled(), true)
  await page.getByRole('button', {name: '仅预览'}).click()
  await page.getByText('已选择 · 等待确认', {exact: true}).waitFor()
  assert.deepEqual(actions, [['/v1/watch/start', {source: 'page', room: 'https://live.bilibili.com/42/'}]])
  allowReady = true
  await page.getByText('已选择', {exact: true}).waitFor()
  assert.equal(await confirm.isDisabled(), true)
  await page.getByRole('button', {name: '允许并启动 自定义 API'}).click()
  await page.getByText('自定义 API · 运行中').waitFor()
  assert.equal(actions.filter(([path]) => path === '/v1/watch/permissions').length, 0)
  await confirm.click()
  const giftSwitch = page.getByRole('switch', {name: '送礼物'})
  await page.getByRole('switch', {name: '送礼物', checked: true}).waitFor()
  assert.equal(await giftSwitch.getAttribute('aria-checked'), 'true')
  assert.ok((await giftSwitch.getAttribute('aria-describedby')).includes('watch-gift-scope'))
  assert.deepEqual(actions.at(-1), ['/v1/watch/permissions', {
    id: 'fake-session-1', revision: 3, chat: true, gift: true,
    confirmation: {room: '42', run: 'fake-agent-run', room_epoch: 1,
      budget: {once: 10, daily: 20, used: 0, day: '2026-12-19'}},
  }])
  await page.getByRole('button', {name: '停止观看', exact: true}).click()
  await launch.waitFor()

  allowReady = false
  await draftGift.click()
  await launch.click()
  await page.getByText('等待指定房间的画面或弹幕…').waitFor()
  await page.getByRole('button', {name: '停止启动并结束观看'}).click()
  await launch.waitFor()
  assert.equal(await confirm.count(), 0)
  assert.equal(actions.filter(([path]) => path === '/v1/watch/permissions').length, 1)
  assert.equal(actions.filter(([path]) => path === '/v1/watch/client').length, 1)
  assert.deepEqual(actions.at(-1), ['/v1/watch/stop', {id: 'fake-session-2'}])
  await draftGift.click()
  await page.locator('#watch-room').fill('43')
  assert.equal(await confirm.count(), 0)
  await page.getByRole('button', {name: '共享标签页', exact: true}).click()
  assert.equal(await draftGift.isDisabled(), true)
  assert.deepEqual(errors, [])
  console.log('PASS pending interaction, explicit same-room activation and cancellation (mock HTTP only)')
} finally {
  await browser.close()
}
