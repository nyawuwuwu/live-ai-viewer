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
}
const state = {
  id: '', source: '', room: '', status: 'idle', runner: {phase: 'idle'},
  outputs: {chat: false, gift: false, once: 0, daily: 0, used: 0, menu: [], notice: ''},
  lines: [], replies: [], media,
}
const browser = await chromium.launch({channel: 'msedge', headless: true, chromiumSandbox: true})
try {
  const page = await browser.newPage()
  page.setDefaultTimeout(6000)
  const errors = []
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
    if (path === '/v1/watch/state') return send({...state, audio_mode: media.audio_mode})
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
  assert.deepEqual(errors, [])
  console.log('PASS desktop audio status after saving API, local and off modes')
} finally {
  await browser.close()
}
