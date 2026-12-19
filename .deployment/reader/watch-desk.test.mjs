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
  outputs: {chat: false, gift: false, once: 10, daily: 20, used: 0, menu: [], notice: '', whitelist: []},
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
      return send({...state, audio_mode: media.audio_mode, ready, exact_room: ready,
        status: ready ? 'playing' : state.status})
    }
    if (path === '/v1/watch/start' || path === '/v1/watch/client' || path === '/v1/watch/stop') {
      const body = route.request().postDataJSON()
      actions.push([path, body])
      if (path.endsWith('/start')) {
        Object.assign(state, {id: 'fake-session', source: body.source, room: body.room, status: 'opening'})
        return send({id: state.id})
      }
      if (path.endsWith('/client')) {
        state.runner = {kind: body.kind, phase: 'running', detail: 'fixture'}
        return send(state.runner)
      }
      Object.assign(state, {id: '', source: '', room: '', status: 'idle', runner: {phase: 'idle'}})
      return send({stopped: true})
    }
    if (path === '/v1/watch/permissions') {
      actions.push([path, route.request().postDataJSON()])
      return route.fulfill({status: 409, json: {error: 'unexpected_write'}})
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
  await page.locator('#watch-room').fill('https://live.bilibili.com/42/')
  const launch = page.getByRole('button', {name: '一键启动观众'})
  await launch.click()
  await page.getByText('等待指定房间的画面或弹幕…').waitFor()
  assert.equal(actions.length, 1)
  allowReady = true
  await page.getByText('自定义 API · 运行中').waitFor()
  assert.deepEqual(actions, [
    ['/v1/watch/start', {source: 'page', room: '42', note: ''}],
    ['/v1/watch/client', {id: 'fake-session', room: '42', kind: 'api'}],
  ])
  const giftSwitch = page.getByRole('switch', {name: '送礼物'})
  assert.equal(await giftSwitch.getAttribute('aria-checked'), 'false')
  assert.ok((await giftSwitch.getAttribute('aria-describedby')).includes('watch-gift-scope'))
  await page.getByText('白名单为空表示不限制礼物种类。', {exact: false}).waitFor()
  await page.getByRole('button', {name: '停止观看', exact: true}).click()
  await launch.waitFor()

  allowReady = false
  await launch.click()
  await page.getByText('等待指定房间的画面或弹幕…').waitFor()
  await page.getByRole('button', {name: '停止启动并结束观看'}).click()
  await launch.waitFor()
  assert.equal(actions.filter(([path]) => path === '/v1/watch/client').length, 1)
  assert.deepEqual(actions.at(-1), ['/v1/watch/stop', {id: 'fake-session'}])
  assert.deepEqual(errors, [])
  console.log('PASS one-click exact-room launch, cancel, and pre-enable gift guidance')
} finally {
  await browser.close()
}
