interface ApiDestinations {
  llm_api_provider: string;
  llm_api_base_url: string;
  llm_api_key: string;
  audio_api_provider: string;
  audio_api_base_url: string;
  audio_api_key: string;
}

// Only a newly typed key lives in the draft. Saved keys remain bound by the backend.
export function updateMediaDraft<T extends ApiDestinations>(prev: T, patch: Partial<T>): T {
  const next = { ...prev, ...patch };
  if (next.llm_api_provider !== prev.llm_api_provider || next.llm_api_base_url !== prev.llm_api_base_url) {
    next.llm_api_key = '';
  }
  if (next.audio_api_provider !== prev.audio_api_provider || next.audio_api_base_url !== prev.audio_api_base_url) {
    next.audio_api_key = '';
  }
  return next;
}

export function draftApiKeys(draft: Pick<ApiDestinations, 'llm_api_key' | 'audio_api_key'>) {
  const llm = draft.llm_api_key.trim();
  const audio = draft.audio_api_key.trim();
  return { ...(llm && { llm_api_key: llm }), ...(audio && { audio_api_key: audio }) };
}
