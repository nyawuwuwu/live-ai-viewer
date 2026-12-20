import assert from 'node:assert/strict';
import { test } from 'node:test';
import { draftApiKeys, updateMediaDraft } from '../src/watchMediaDraft.ts';

const initial = {
  llm_api_provider: 'openai_chat', llm_api_base_url: 'https://main.invalid/v1', llm_api_key: 'fixture-main',
  audio_api_provider: 'openai_transcriptions', audio_api_base_url: 'https://audio.invalid/A',
  audio_api_key: 'fixture-audio-A', audio_api_model: 'synthetic', audio_api_language: 'zh',
};

test('switching the audio provider or tenant immediately drops only its unsaved key from the save payload', () => {
  for (const sourceChange of [
    { audio_api_base_url: 'https://audio.invalid/B' },
    { audio_api_provider: 'openai_audio_chat' },
  ]) {
    const changed = updateMediaDraft(initial, sourceChange);
    assert.equal(changed.audio_api_key, '');
    assert.deepEqual(draftApiKeys(changed), { llm_api_key: 'fixture-main' });
    assert.equal(initial.audio_api_key, 'fixture-audio-A'); // Previous state is not mutated.
    const back = updateMediaDraft(changed, {
      audio_api_base_url: initial.audio_api_base_url, audio_api_provider: initial.audio_api_provider,
    });
    assert.equal(back.audio_api_key, ''); // Toggling the source back cannot resurrect a draft.
    const reentered = updateMediaDraft(changed, { audio_api_key: '  fixture-audio-B  ' });
    assert.deepEqual(draftApiKeys(reentered), {
      llm_api_key: 'fixture-main', audio_api_key: 'fixture-audio-B',
    });
  }
});

test('unrelated edits and selecting the already displayed audio destination preserve both draft credentials', () => {
  const next = updateMediaDraft(initial, {
    audio_api_model: 'synthetic-2', audio_api_language: 'ja',
    audio_api_provider: initial.audio_api_provider, audio_api_base_url: initial.audio_api_base_url,
  });
  assert.deepEqual(draftApiKeys(next), { llm_api_key: 'fixture-main', audio_api_key: 'fixture-audio-A' });
  const llmChange = updateMediaDraft(next, { llm_api_base_url: 'https://other.invalid/v1' });
  assert.deepEqual(draftApiKeys(llmChange), { audio_api_key: 'fixture-audio-A' });
  assert.deepEqual(draftApiKeys(updateMediaDraft(llmChange, { audio_api_key: '  ' })), {});
});
