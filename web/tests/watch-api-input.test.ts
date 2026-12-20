import assert from 'node:assert/strict'
import test from 'node:test'
import { API_INPUT_UNAVAILABLE_HINT, isApiInputUnavailable } from '../src/watchShared.ts'

const shared = {source: 'share', room: '', audio_mode: 'off', media: {llm_api_vision: false}}

test('only blocks direct API when a shared tab has no model input', () => {
  assert.equal(isApiInputUnavailable('api', shared), true)
  assert.equal(isApiInputUnavailable('codex', shared), false)
  assert.equal(isApiInputUnavailable('agy', shared), false)
  assert.equal(isApiInputUnavailable('api', {...shared, source: 'page'}), false)
  assert.equal(isApiInputUnavailable('api', {...shared, source: 'login'}), false)
  for (const action of ['启用视觉', '绑定弹幕房间', '开启语音转写']) {
    assert.ok(API_INPUT_UNAVAILABLE_HINT.includes(action))
  }
})

test('vision, a bound room, or either transcription mode permits launching', () => {
  assert.equal(isApiInputUnavailable('api', {...shared, media: {llm_api_vision: true}}), false)
  assert.equal(isApiInputUnavailable('api', {...shared, room: '42'}), false)
  assert.equal(isApiInputUnavailable('api', {...shared, audio_mode: 'local'}), false)
  assert.equal(isApiInputUnavailable('api', {...shared, audio_mode: 'api'}), false)
})

test('uses actual watch state instead of a room draft and requires known media settings', () => {
  const withDraftRoom = {...shared, draftRoom: '42'}
  assert.equal(isApiInputUnavailable('api', withDraftRoom), true)
  assert.equal(isApiInputUnavailable('api', undefined), false)
  assert.equal(isApiInputUnavailable('api', {...shared, media: undefined}), false)
  assert.equal(isApiInputUnavailable('api', {
    ...shared, audio_mode: undefined, media: {...shared.media, audio_mode: 'off'},
  }), true)
})
