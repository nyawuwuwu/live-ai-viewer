import assert from 'node:assert/strict'
import test from 'node:test'
import { API_INPUT_UNAVAILABLE_HINT, isApiInputUnavailable } from '../src/watchShared.ts'

const shared = {
  source: 'share',
  room: '',
  audio_mode: 'off',
  share_has_audio: false,
  media: {llm_api_vision: false, audio_ready: false},
}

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

test('vision, a bound room, or ready transcription with an audio track permits launching', () => {
  assert.equal(isApiInputUnavailable('api', {...shared, media: {llm_api_vision: true}}), false)
  assert.equal(isApiInputUnavailable('api', {...shared, room: '42'}), false)
  assert.equal(isApiInputUnavailable('api', {
    ...shared, audio_mode: 'local', share_has_audio: true, media: {llm_api_vision: false, audio_ready: true},
  }), false)
  assert.equal(isApiInputUnavailable('api', {
    ...shared, audio_mode: 'api', share_has_audio: true, media: {llm_api_vision: false, audio_ready: true},
  }), false)
})

test('blocks when audio_mode is enabled but either audio_ready or share_has_audio is missing', () => {
  assert.equal(isApiInputUnavailable('api', {
    ...shared, audio_mode: 'local', share_has_audio: true, media: {llm_api_vision: false, audio_ready: false},
  }), true)
  assert.equal(isApiInputUnavailable('api', {
    ...shared, audio_mode: 'api', share_has_audio: false, media: {llm_api_vision: false, audio_ready: true},
  }), true)
  assert.equal(isApiInputUnavailable('api', {
    ...shared, audio_mode: 'api', share_has_audio: true, media: {llm_api_vision: false, audio_ready: undefined},
  }), true)
  assert.equal(isApiInputUnavailable('api', {
    ...shared, audio_mode: 'api', share_has_audio: undefined, media: {llm_api_vision: false, audio_ready: true},
  }), true)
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
