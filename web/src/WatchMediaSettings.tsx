import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { ApiError, type OperatorApi } from './api';

export type AudioMode = 'off' | 'direct' | 'api' | 'local';
export type LlmApiProvider = 'openai_chat' | 'gemini_native' | 'anthropic_messages';
export type AudioApiProvider =
  | 'openai_transcriptions'
  | 'openai_audio_chat'
  | 'gemini_native'
  | 'deepseek_asr';
export type LocalAsrEngine = 'sensevoice' | 'faster_whisper' | 'custom';
export type LocalAsrDevice = 'cuda' | 'cpu' | 'auto';

export interface CliModelsInfo {
  codex: string[];
  agy: string[];
  agy_detected: boolean;
}

export interface MediaSettingsPublic {
  image_fast_sec: number;
  image_slow_sec: number;
  frame_diff_threshold: number;
  audio_mode: AudioMode;
  audio_ready: boolean;
  audio_interval_sec: number;
  audio_silence_rms: number;
  reply_cooldown_sec: number;
  hide_cli: boolean;
  codex_model: string;
  codex_effort: string;
  agy_model: string;
  agy_effort: string;
  llm_api_provider: LlmApiProvider;
  llm_api_base_url: string;
  llm_api_model: string;
  llm_api_vision: boolean;
  llm_api_temperature: number;
  llm_api_has_key: boolean;
  llm_api_key_hint: string;
  audio_api_provider: AudioApiProvider;
  audio_api_base_url: string;
  audio_api_model: string;
  audio_api_language: string;
  audio_api_prompt: string;
  audio_api_has_key: boolean;
  audio_api_key_hint: string;
  local_asr_engine: LocalAsrEngine;
  local_asr_device: LocalAsrDevice;
}

type Draft = {
  image_fast_sec: string;
  image_slow_sec: string;
  frame_diff_threshold: string;
  audio_mode: AudioMode;
  audio_interval_sec: string;
  audio_silence_rms: string;
  reply_cooldown_sec: string;
  hide_cli: boolean;
  codex_model: string;
  codex_effort: string;
  agy_model: string;
  agy_effort: string;
  llm_api_provider: LlmApiProvider;
  llm_api_base_url: string;
  llm_api_model: string;
  llm_api_key: string;
  llm_api_vision: boolean;
  llm_api_temperature: string;
  audio_api_provider: AudioApiProvider;
  audio_api_base_url: string;
  audio_api_model: string;
  audio_api_key: string;
  audio_api_language: string;
  audio_api_prompt: string;
  local_asr_engine: LocalAsrEngine;
  local_asr_device: LocalAsrDevice;
};

function makeDraft(value: MediaSettingsPublic): Draft {
  return {
    image_fast_sec: String(value.image_fast_sec),
    image_slow_sec: String(value.image_slow_sec),
    frame_diff_threshold: String(value.frame_diff_threshold),
    audio_mode: value.audio_mode,
    audio_interval_sec: String(value.audio_interval_sec),
    audio_silence_rms: String(value.audio_silence_rms),
    reply_cooldown_sec: String(value.reply_cooldown_sec),
    hide_cli: value.hide_cli,
    codex_model: value.codex_model ?? '',
    codex_effort: value.codex_effort ?? '',
    agy_model: value.agy_model ?? '',
    agy_effort: value.agy_effort ?? '',
    llm_api_provider: value.llm_api_provider ?? 'openai_chat',
    llm_api_base_url: value.llm_api_base_url ?? '',
    llm_api_model: value.llm_api_model ?? '',
    llm_api_key: '',
    llm_api_vision: Boolean(value.llm_api_vision),
    llm_api_temperature: String(value.llm_api_temperature ?? 0.7),
    audio_api_provider: value.audio_api_provider,
    audio_api_base_url: value.audio_api_base_url,
    audio_api_model: value.audio_api_model,
    audio_api_key: '',
    audio_api_language: value.audio_api_language,
    audio_api_prompt: value.audio_api_prompt,
    local_asr_engine: value.local_asr_engine || 'sensevoice',
    local_asr_device: value.local_asr_device || 'cuda',
  };
}

function parseIntInRange(raw: string, label: string, lo: number, hi: number): number {
  const trimmed = raw.trim();
  if (!/^\d+$/.test(trimmed)) {
    throw new Error(`${label}必须为 ${lo}–${hi} 的整数。`);
  }
  const num = Number(trimmed);
  if (!Number.isSafeInteger(num) || num < lo || num > hi) {
    throw new Error(`${label}须在 ${lo}–${hi} 之间。`);
  }
  return num;
}

function parseFloatInRange(raw: string, label: string, lo: number, hi: number): number {
  const trimmed = raw.trim();
  if (!/^\d+(?:\.\d+)?$/.test(trimmed)) {
    throw new Error(`${label}必须为 ${lo}–${hi} 的数字。`);
  }
  const num = Number(trimmed);
  if (!Number.isFinite(num) || num < lo || num > hi) {
    throw new Error(`${label}须在 ${lo}–${hi} 之间。`);
  }
  return num;
}

const TEST_STATUS_LABELS: Record<string, string> = {
  ok: '听声 API 连接正常',
  empty: '听声 API 已连接并正常返回',
  config_incomplete: '请先填写模型名称和 API Key（DeepSeek ASR 免填模型名；本机回环服务可免填密钥）后保存。',
  auth_error: 'API 鉴权失败（401/403），请核对密钥。',
  timeout: '请求超时，请检查网络或接口地址。',
  http_error: '请求未成功，请检查接口地址、模型名称和网络。',
  local_unavailable: '本地听声接口已预留（暂未加载本地模型权重）。',
};

const LLM_TEST_STATUS_LABELS: Record<string, string> = {
  ok: '主对话 API 连接正常',
  config_incomplete: '请先填写模型名称与 API Key（本机回环服务可免填密钥）后保存。',
  auth_error: 'API 鉴权失败（401/403），请核对密钥。',
  rate_limit: '接口触发限流（429），请稍后重试或检查额度。',
  timeout: '请求超时，请检查网络或 Base URL。',
  http_error: '请求未成功，请检查接口地址、模型名称和协议类型。',
};

const DEFAULT_CLI_MODELS: CliModelsInfo = {
  codex: ['gpt-5.4', 'gpt-5.4-mini', 'gpt-5.3-codex', 'gpt-5.2-codex', 'gpt-5-codex', 'o4-mini'],
  agy: [
    'gemini-4-hydrogen-high',
    'gemini-3.1-pro-high',
    'gemini-3.1-pro-low',
    'gemini-3-flash',
    'claude-sonnet-4-6',
    'claude-opus-4-6-thinking',
    'gpt-oss-120b-medium',
  ],
  agy_detected: false,
};

export default function WatchMediaSettings({
  api,
  onWatch,
}: {
  api: OperatorApi;
  onWatch: () => void;
}) {
  const [saved, setSaved] = useState<MediaSettingsPublic | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [cliModels, setCliModels] = useState<CliModelsInfo>(DEFAULT_CLI_MODELS);
  const [loadingModels, setLoadingModels] = useState(false);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testingLlm, setTestingLlm] = useState(false);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [testNotice, setTestNotice] = useState('');
  const [testOk, setTestOk] = useState(true);
  const [llmTestNotice, setLlmTestNotice] = useState('');
  const [llmTestOk, setLlmTestOk] = useState(true);

  const loadCliModels = useCallback(async () => {
    setLoadingModels(true);
    try {
      const models = await api.get<CliModelsInfo>('/v1/watch/cli-models');
      if (models && Array.isArray(models.codex) && Array.isArray(models.agy)) {
        setCliModels(models);
      }
    } catch {
      // Fallback to built-in presets if CLI enumeration is unavailable.
    } finally {
      setLoadingModels(false);
    }
  }, [api]);

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const data = await api.get<MediaSettingsPublic>('/v1/watch/media');
      setSaved(data);
      setDraft(makeDraft(data));
    } catch {
      setError('无法读取陪看采样与模型设置，请检查本机服务连接。');
    } finally {
      setLoading(false);
    }
  }, [api]);

  useEffect(() => {
    void load();
    void loadCliModels();
  }, [load, loadCliModels]);

  const dirty = Boolean(
    saved && draft && JSON.stringify(draft) !== JSON.stringify(makeDraft(saved)),
  );

  function updateDraft(patch: Partial<Draft>) {
    setDraft((prev) => (prev ? { ...prev, ...patch } : prev));
    setError('');
    setMessage('');
    setTestNotice('');
    setLlmTestNotice('');
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!draft || saving) return;
    setError('');
    setMessage('');
    setTestNotice('');
    setLlmTestNotice('');
    let payload: Record<string, unknown>;
    try {
      const fast = parseIntInRange(draft.image_fast_sec, '高变化采样间隔', 3, 60);
      const slow = parseIntInRange(draft.image_slow_sec, '低变化采样间隔', 5, 300);
      if (fast > slow) {
        throw new Error('高变化采样间隔不能大于低变化采样间隔。');
      }
      const threshold = parseFloatInRange(draft.frame_diff_threshold, '帧差阈值', 0.01, 0.5);
      const interval = parseIntInRange(draft.audio_interval_sec, '语音采集/听声频率', 3, 60);
      const rms = parseFloatInRange(draft.audio_silence_rms, '静音过滤阈值', 0.001, 0.2);
      const cooldown = parseIntInRange(draft.reply_cooldown_sec, 'AI 发言最短间隔', 5, 300);
      const temp = parseFloatInRange(draft.llm_api_temperature, '直连 API 温度', 0, 1.5);
      payload = {
        image_fast_sec: fast,
        image_slow_sec: slow,
        frame_diff_threshold: threshold,
        audio_mode: draft.audio_mode,
        audio_interval_sec: interval,
        audio_silence_rms: rms,
        reply_cooldown_sec: cooldown,
        hide_cli: draft.hide_cli,
        codex_model: draft.codex_model.trim(),
        codex_effort: draft.codex_effort,
        agy_model: draft.agy_model.trim(),
        agy_effort: draft.agy_effort,
        llm_api_provider: draft.llm_api_provider,
        llm_api_base_url: draft.llm_api_base_url.trim(),
        llm_api_model: draft.llm_api_model.trim(),
        llm_api_vision: draft.llm_api_vision,
        llm_api_temperature: temp,
        audio_api_provider: draft.audio_api_provider,
        audio_api_base_url: draft.audio_api_base_url.trim(),
        audio_api_model: draft.audio_api_model.trim(),
        audio_api_language: draft.audio_api_language.trim(),
        audio_api_prompt: draft.audio_api_prompt.trim(),
        local_asr_engine: draft.local_asr_engine,
        local_asr_device: draft.local_asr_device,
      };
      if (draft.llm_api_key.trim()) {
        payload.llm_api_key = draft.llm_api_key.trim();
      }
      if (draft.audio_api_key.trim()) {
        payload.audio_api_key = draft.audio_api_key.trim();
      }
    } catch (issue) {
      setError(issue instanceof Error ? issue.message : '请检查输入参数。');
      return;
    }

    setSaving(true);
    try {
      const updated = await api.post<MediaSettingsPublic>('/v1/watch/media', payload);
      setSaved(updated);
      setDraft(makeDraft(updated));
      setMessage('设置已保存并实时生效。');
    } catch (issue) {
      setError(
        issue instanceof ApiError && issue.code === 'llm_api_origin_changed'
          ? '主对话服务地址已变更。请填写新地址的密钥，或先清除已保存的主对话密钥。'
          : issue instanceof ApiError && issue.code === 'audio_api_origin_changed'
          ? '听声服务地址已变更。请填写新地址的密钥，或先清除已保存的听声密钥。'
          : issue instanceof ApiError && issue.code === 'media_storage_unavailable'
          ? '无法写入本机设置，请检查私有数据目录权限和磁盘空间。'
          : issue instanceof ApiError && issue.status === 400
          ? '请检查模型名称和服务地址。地址不能包含账号、密码、查询参数或片段。'
          : '保存失败，请检查工作台连接。',
      );
    } finally {
      setSaving(false);
    }
  }

  async function clearLlmKey() {
    if (saving || testing || testingLlm) return;
    setSaving(true);
    setError('');
    setMessage('');
    setLlmTestNotice('');
    try {
      const updated = await api.post<MediaSettingsPublic>('/v1/watch/media', {
        clear_llm_api_key: true,
      });
      setSaved(updated);
      setDraft((prev) => (prev ? { ...prev, llm_api_key: '' } : makeDraft(updated)));
      setMessage('已清除已保存的主对话 API Key。');
    } catch {
      setError('清除对话密钥失败，请重试。');
    } finally {
      setSaving(false);
    }
  }

  async function testLlmApi() {
    if (testingLlm || saving || dirty) return;
    setTestingLlm(true);
    setError('');
    setLlmTestNotice('');
    try {
      const res = await api.post<{ ok: boolean; status: string; sample: string }>(
        '/v1/watch/llm/test',
      );
      setLlmTestOk(res.ok);
      const baseText = LLM_TEST_STATUS_LABELS[res.status] ?? '测试已完成。';
      setLlmTestNotice(res.sample ? `${baseText}（返回：${res.sample}）` : baseText);
    } catch {
      setLlmTestOk(false);
      setLlmTestNotice('测试请求失败，请检查连接。');
    } finally {
      setTestingLlm(false);
    }
  }

  async function clearApiKey() {
    if (saving || testing || testingLlm) return;
    setSaving(true);
    setError('');
    setMessage('');
    setTestNotice('');
    try {
      const updated = await api.post<MediaSettingsPublic>('/v1/watch/media', {
        clear_audio_api_key: true,
      });
      setSaved(updated);
      setDraft((prev) => (prev ? { ...prev, audio_api_key: '' } : makeDraft(updated)));
      setMessage('已清除已保存的听声 API Key。');
    } catch {
      setError('清除密钥失败，请重试。');
    } finally {
      setSaving(false);
    }
  }

  async function testAudioApi() {
    if (testing || saving || dirty) return;
    setTesting(true);
    setError('');
    setTestNotice('');
    try {
      const res = await api.post<{ ok: boolean; status: string; sample: string }>(
        '/v1/watch/media/test',
      );
      setTestOk(res.ok);
      const baseText = TEST_STATUS_LABELS[res.status] ?? '测试已完成。';
      setTestNotice(res.sample ? `${baseText}（返回：${res.sample}）` : baseText);
    } catch {
      setTestOk(false);
      setTestNotice('测试请求失败，请检查连接。');
    } finally {
      setTesting(false);
    }
  }

  return (
    <section aria-labelledby="watch-media-heading" className="grid gap-4">
      <header className="page-heading">
        <div className="section-header">
          <div>
            <p className="eyebrow">DESKTOP WATCH PERCEPTION</p>
            <h1 id="watch-media-heading">陪看模型、采样与听声设置</h1>
          </div>
          <button type="button" className="button secondary compact" onClick={onWatch}>
            返回直播陪看
          </button>
        </div>
        <p className="muted">
          配置直连大模型 API、Codex / 反重力 CLI 模型与思考深度，以及画面帧差频率、无头静音音频转写和 AI 发言冷却。
        </p>
      </header>

      {loading && <p className="notice">正在读取设置…</p>}
      {!loading && error && (
        <div className="notice error" role="alert">
          {error}{' '}
          {!draft && (
            <button type="button" className="button compact secondary" onClick={() => void load()}>
              重试
            </button>
          )}
        </div>
      )}

      {draft && saved && (
        <form onSubmit={(e) => void save(e)} noValidate className="grid gap-4">
          <section className="card grid gap-3" aria-labelledby="llm-api-heading">
            <div className="section-header">
              <h2 id="llm-api-heading">主对话大模型 API（直连陪看）</h2>
              <span className="tag">
                {saved.llm_api_model ? `${saved.llm_api_model}${saved.llm_api_has_key ? '' : '（无密钥）'}` : '未配置'}
              </span>
            </div>
            <p className="muted">
              无需启动 Codex 或反重力 CLI，工作台直接调用下方 API 看播、发弹幕和送礼物（按直播间自动记忆上下文，保存后可在直播陪看页点「允许并启动 API」）。
            </p>
            <div className="actions">
              <button
                type="button"
                className="button compact secondary"
                onClick={() =>
                  updateDraft({
                    llm_api_provider: 'openai_chat',
                    llm_api_base_url: 'https://api.deepseek.com/v1',
                    llm_api_model: 'deepseek-chat',
                    llm_api_vision: false,
                  })
                }
              >
                DeepSeek V3
              </button>
              <button
                type="button"
                className="button compact secondary"
                onClick={() =>
                  updateDraft({
                    llm_api_provider: 'gemini_native',
                    llm_api_base_url: 'https://generativelanguage.googleapis.com',
                    llm_api_model: 'gemini-2.5-flash',
                    llm_api_vision: true,
                  })
                }
              >
                Gemini 2.5 Flash（看图）
              </button>
              <button
                type="button"
                className="button compact secondary"
                onClick={() =>
                  updateDraft({
                    llm_api_provider: 'openai_chat',
                    llm_api_base_url: 'https://api.openai.com/v1',
                    llm_api_model: 'gpt-4o-mini',
                    llm_api_vision: true,
                  })
                }
              >
                OpenAI GPT-4o mini（看图）
              </button>
              <button
                type="button"
                className="button compact secondary"
                onClick={() =>
                  updateDraft({
                    llm_api_provider: 'anthropic_messages',
                    llm_api_base_url: 'https://api.anthropic.com',
                    llm_api_model: 'claude-sonnet-4-5',
                    llm_api_vision: true,
                  })
                }
              >
                Claude Sonnet（看图）
              </button>
              <button
                type="button"
                className="button compact secondary"
                onClick={() =>
                  updateDraft({
                    llm_api_provider: 'openai_chat',
                    llm_api_base_url: 'http://127.0.0.1:11434/v1',
                    llm_api_model: 'qwen2.5:7b',
                    llm_api_vision: false,
                  })
                }
              >
                本机 Ollama（免密钥）
              </button>
            </div>
            <div className="form-grid">
              <div className="field">
                <label htmlFor="llm-api-provider">对话 API 协议</label>
                <select
                  id="llm-api-provider"
                  value={draft.llm_api_provider}
                  onChange={(e) => updateDraft({ llm_api_provider: e.target.value as LlmApiProvider })}
                >
                  <option value="openai_chat">OpenAI 兼容 (/chat/completions · DeepSeek / 硅基流动 / OpenAI / Ollama)</option>
                  <option value="gemini_native">Gemini 原生 (generateContent)</option>
                  <option value="anthropic_messages">Anthropic Claude (/v1/messages)</option>
                </select>
              </div>
              <div className="field">
                <label htmlFor="llm-api-model">模型名称</label>
                <input
                  id="llm-api-model"
                  value={draft.llm_api_model}
                  maxLength={128}
                  placeholder="如 deepseek-chat / gemini-2.5-flash / gpt-4o-mini"
                  onChange={(e) => updateDraft({ llm_api_model: e.target.value })}
                />
              </div>
              <div className="field">
                <label htmlFor="llm-api-base-url">接口 Base URL（留空用官方默认）</label>
                <input
                  id="llm-api-base-url"
                  value={draft.llm_api_base_url}
                  maxLength={512}
                  placeholder={
                    draft.llm_api_provider === 'gemini_native'
                      ? 'https://generativelanguage.googleapis.com'
                      : draft.llm_api_provider === 'anthropic_messages'
                        ? 'https://api.anthropic.com'
                        : 'https://api.deepseek.com/v1 或 https://api.openai.com/v1'
                  }
                  onChange={(e) => updateDraft({ llm_api_base_url: e.target.value })}
                />
              </div>
              <div className="field">
                <label htmlFor="llm-api-key">API Key</label>
                <input
                  id="llm-api-key"
                  type="password"
                  autoComplete="new-password"
                  maxLength={512}
                  value={draft.llm_api_key}
                  placeholder={
                    saved.llm_api_has_key
                      ? `已保存（${saved.llm_api_key_hint}），同一服务留空保留`
                      : '输入密钥（仅存本机私有配置；本机回环地址可留空）'
                  }
                  onChange={(e) => updateDraft({ llm_api_key: e.target.value })}
                />
              </div>
              <div className="field">
                <label htmlFor="llm-api-temp">温度 Temperature（0.0–1.5）</label>
                <input
                  id="llm-api-temp"
                  type="number"
                  min={0}
                  max={1.5}
                  step={0.1}
                  value={draft.llm_api_temperature}
                  onChange={(e) => updateDraft({ llm_api_temperature: e.target.value })}
                />
              </div>
            </div>
            <label className="flex items-center gap-2">
              <input
                type="checkbox"
                checked={draft.llm_api_vision}
                onChange={(e) => updateDraft({ llm_api_vision: e.target.checked })}
              />
              该模型支持看图（开启后将随更新附带直播截图；纯文本模型如 deepseek-chat 请保持关闭）
            </label>
            <div className="actions">
              <button
                type="button"
                className="button secondary compact"
                disabled={testingLlm || saving || dirty}
                onClick={() => void testLlmApi()}
              >
                {testingLlm ? '测试中…' : '测试对话 API'}
              </button>
              {saved.llm_api_has_key && (
                <button
                  type="button"
                  className="button danger compact"
                  disabled={saving || testingLlm}
                  onClick={() => void clearLlmKey()}
                >
                  清除已存对话密钥
                </button>
              )}
              {dirty && <small className="muted">修改后请先点击下方保存，再测试对话 API。</small>}
            </div>
            {llmTestNotice && (
              <p className={llmTestOk ? 'notice' : 'notice error'} role="status">
                {llmTestNotice}
              </p>
            )}
          </section>
          <section className="card" aria-labelledby="vision-cadence-heading">
            <div className="section-header">
              <h2 id="vision-cadence-heading">画面帧差采样（给 AI）</h2>
              <span className="tag">
                {saved.image_fast_sec}s / {saved.image_slow_sec}s
              </span>
            </div>
            <p className="muted">
              工作台本地预览仍每 3 秒刷新；发给 AI 的图片会按帧差自动调频，且纯弹幕或语音唤醒不会重复重发旧图。
            </p>
            <div className="form-grid">
              <div className="field">
                <label htmlFor="media-fast-sec">变化大时采样间隔（秒，3–60）</label>
                <input
                  id="media-fast-sec"
                  type="number"
                  min={3}
                  max={60}
                  step={1}
                  value={draft.image_fast_sec}
                  onChange={(e) => updateDraft({ image_fast_sec: e.target.value })}
                />
              </div>
              <div className="field">
                <label htmlFor="media-slow-sec">变化小时采样间隔（秒，5–300）</label>
                <input
                  id="media-slow-sec"
                  type="number"
                  min={5}
                  max={300}
                  step={1}
                  value={draft.image_slow_sec}
                  onChange={(e) => updateDraft({ image_slow_sec: e.target.value })}
                />
              </div>
              <div className="field">
                <label htmlFor="media-diff-threshold">帧差阈值（0.01–0.50）</label>
                <input
                  id="media-diff-threshold"
                  type="number"
                  min={0.01}
                  max={0.5}
                  step={0.01}
                  value={draft.frame_diff_threshold}
                  onChange={(e) => updateDraft({ frame_diff_threshold: e.target.value })}
                />
              </div>
            </div>
          </section>

          <section className="card" aria-labelledby="audio-listening-heading">
            <div className="section-header">
              <h2 id="audio-listening-heading">主播语音与听声设置</h2>
              <span className="tag">
                {draft.audio_mode === 'direct'
                  ? '全模态直传'
                  : draft.audio_mode === 'api'
                    ? '独立听声 API'
                    : draft.audio_mode === 'local'
                      ? '本地听声接口（预留）'
                      : '已关闭音频'}
              </span>
            </div>
            <p className="muted">
              「后台看直播」在无头 Edge 中静音采集音频，本机扬声器不会出声。推荐开启「独立听声 API」把主播说话/唱歌实时转成文字。
            </p>
            <div className="form-grid">
              <div className="field">
                <label htmlFor="media-audio-mode">音频处理方式</label>
                <select
                  id="media-audio-mode"
                  value={draft.audio_mode}
                  onChange={(e) => updateDraft({ audio_mode: e.target.value as AudioMode })}
                >
                  <option value="api">独立听声 API（推荐 · 支持云端或本机 Whisper/SenseVoice 服务）</option>
                  <option value="local">本地听声接口（预留 · 需挂载本地 ASR 后端）</option>
                  <option value="direct">直传模型（仅支持音频的外部 MCP 客户端）</option>
                  <option value="off">关闭音频采集</option>
                </select>
              </div>
              <div className="field">
                <label htmlFor="media-audio-interval">语音频率 / 切片间隔（秒，3–60）</label>
                <input
                  id="media-audio-interval"
                  type="number"
                  min={3}
                  max={60}
                  step={1}
                  value={draft.audio_interval_sec}
                  onChange={(e) => updateDraft({ audio_interval_sec: e.target.value })}
                />
              </div>
              <div className="field">
                <label htmlFor="media-silence-rms">静音过滤阈值 RMS（0.001–0.20）</label>
                <input
                  id="media-silence-rms"
                  type="number"
                  min={0.001}
                  max={0.2}
                  step={0.001}
                  value={draft.audio_silence_rms}
                  onChange={(e) => updateDraft({ audio_silence_rms: e.target.value })}
                />
              </div>
            </div>

            {draft.audio_mode === 'direct' && (
              <p className="notice">
                提示：反重力 CLI 与 Codex CLI 暂不支持通过 MCP 直传原始 WAV 音频；若想让 AI 听懂主播说话或唱歌，请改选「独立听声 API」将语音转成文字。
              </p>
            )}

            {draft.audio_mode === 'local' && (
              <div className="grid gap-3">
                <div className="form-grid">
                  <div className="field">
                    <label htmlFor="media-local-engine">本地 ASR 引擎（接口预留）</label>
                    <select
                      id="media-local-engine"
                      value={draft.local_asr_engine}
                      onChange={(e) =>
                        updateDraft({ local_asr_engine: e.target.value as LocalAsrEngine })
                      }
                    >
                      <option value="sensevoice">SenseVoiceSmall（中文直播/唱歌/BGM 标签推荐）</option>
                      <option value="faster_whisper">faster-whisper (large-v3-turbo)</option>
                      <option value="custom">自定义本地实现 (Custom)</option>
                    </select>
                  </div>
                  <div className="field">
                    <label htmlFor="media-local-device">推理设备</label>
                    <select
                      id="media-local-device"
                      value={draft.local_asr_device}
                      onChange={(e) =>
                        updateDraft({ local_asr_device: e.target.value as LocalAsrDevice })
                      }
                    >
                      <option value="cuda">GPU (CUDA)</option>
                      <option value="cpu">CPU</option>
                      <option value="auto">自动选择</option>
                    </select>
                  </div>
                </div>
                <p className="notice">
                  当前仅预留本地听声后端接口（未内置下载模型权重，测试或运行时会返回“未加载权重”）。若本机已跑独立 Whisper/SenseVoice HTTP 服务，请先在上方选择「独立听声 API」并填 Base URL 为 <code>http://127.0.0.1:8000/v1</code>（免密钥）。
                </p>
              </div>
            )}

            {draft.audio_mode === 'api' && (
              <div className="grid gap-3">
                <div className="form-grid">
                  <div className="field">
                    <label htmlFor="media-api-provider">听声 API 协议</label>
                    <select
                      id="media-api-provider"
                      value={draft.audio_api_provider}
                      onChange={(e) =>
                        updateDraft({ audio_api_provider: e.target.value as AudioApiProvider })
                      }
                    >
                      <option value="openai_transcriptions">
                        OpenAI 兼容转写 (/audio/transcriptions · Whisper/SenseVoice)
                      </option>
                      <option value="openai_audio_chat">
                        OpenAI 兼容音频对话 (/chat/completions · input_audio)
                      </option>
                      <option value="gemini_native">
                        Gemini 原生音频 (generateContent · inline_data · 最准分说话/唱歌/BGM)
                      </option>
                      <option value="deepseek_asr">
                        DeepSeek 官方语音识别 (/v1/tools/asr · 批式)
                      </option>
                    </select>
                  </div>
                  <div className="field">
                    <label htmlFor="media-api-model">模型名称</label>
                    <input
                      id="media-api-model"
                      value={draft.audio_api_model}
                      maxLength={128}
                      placeholder={
                        draft.audio_api_provider === 'gemini_native'
                          ? '如 gemini-2.5-flash'
                          : draft.audio_api_provider === 'openai_audio_chat'
                            ? '如 gpt-4o-mini-audio-preview'
                            : draft.audio_api_provider === 'deepseek_asr'
                              ? 'DeepSeek ASR 无需填写模型名'
                              : '如 whisper-1 / FunAudioLLM/SenseVoiceSmall'
                      }
                      onChange={(e) => updateDraft({ audio_api_model: e.target.value })}
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="media-api-base-url">接口 Base URL（留空用官方默认）</label>
                    <input
                      id="media-api-base-url"
                      value={draft.audio_api_base_url}
                      maxLength={512}
                      placeholder={
                        draft.audio_api_provider === 'gemini_native'
                          ? 'https://generativelanguage.googleapis.com'
                          : draft.audio_api_provider === 'deepseek_asr'
                            ? 'https://api.deepseek.com/v1'
                            : 'https://api.openai.com/v1 或本机 http://127.0.0.1:8000/v1'
                      }
                      onChange={(e) => updateDraft({ audio_api_base_url: e.target.value })}
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="media-api-key">API Key</label>
                    <input
                      id="media-api-key"
                      type="password"
                      autoComplete="new-password"
                      maxLength={512}
                      value={draft.audio_api_key}
                      placeholder={
                        saved.audio_api_has_key
                          ? `已保存（${saved.audio_api_key_hint}），同一服务留空保留`
                          : '输入密钥（仅存本机私有配置，不回传）'
                      }
                      onChange={(e) => updateDraft({ audio_api_key: e.target.value })}
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="media-api-lang">语言代码（转写接口用，可选）</label>
                    <input
                      id="media-api-lang"
                      value={draft.audio_api_language}
                      maxLength={16}
                      placeholder="zh / ja / en"
                      onChange={(e) => updateDraft({ audio_api_language: e.target.value })}
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="media-api-prompt">补充词汇/提示（可选）</label>
                    <input
                      id="media-api-prompt"
                      value={draft.audio_api_prompt}
                      maxLength={200}
                      placeholder="如主播昵称、游戏术语"
                      onChange={(e) => updateDraft({ audio_api_prompt: e.target.value })}
                    />
                  </div>
                </div>
                <div className="actions">
                  <button
                    type="button"
                    className="button secondary compact"
                    disabled={testing || saving || dirty}
                    onClick={() => void testAudioApi()}
                  >
                    {testing ? '测试中…' : '测试听声 API'}
                  </button>
                  {saved.audio_api_has_key && (
                    <button
                      type="button"
                      className="button danger compact"
                      disabled={saving || testing}
                      onClick={() => void clearApiKey()}
                    >
                      清除已存密钥
                    </button>
                  )}
                  {dirty && <small className="muted">修改后请先点击下方保存，再测试接口。</small>}
                </div>
                {testNotice && (
                  <p className={testOk ? 'notice' : 'notice error'} role="status">
                    {testNotice}
                  </p>
                )}
              </div>
            )}
          </section>

          <section className="card grid gap-3" aria-labelledby="interaction-cli-heading">
            <div className="section-header">
              <h2 id="interaction-cli-heading">CLI 模型、发言频率与窗口</h2>
              <button
                type="button"
                className="button secondary compact"
                disabled={loadingModels}
                onClick={() => void loadCliModels()}
              >
                {loadingModels ? '刷新中…' : '刷新反重力可用模型'}
              </button>
            </div>
            <div className="form-grid">
              <div className="field">
                <label htmlFor="cli-codex-preset">Codex 模型预设</label>
                <select
                  id="cli-codex-preset"
                  value={
                    draft.codex_model === ''
                      ? ''
                      : cliModels.codex.includes(draft.codex_model)
                        ? draft.codex_model
                        : '__custom__'
                  }
                  onChange={(e) => {
                    const val = e.target.value;
                    if (val !== '__custom__') updateDraft({ codex_model: val });
                  }}
                >
                  <option value="">跟随 Codex 默认配置</option>
                  {cliModels.codex.map((m) => (
                    <option key={m} value={m}>
                      {m}
                    </option>
                  ))}
                  {draft.codex_model !== '' && !cliModels.codex.includes(draft.codex_model) && (
                    <option value="__custom__">自定义（{draft.codex_model}）</option>
                  )}
                </select>
              </div>
              <div className="field">
                <label htmlFor="cli-codex-model">Codex 模型 ID（可直接修改，留空用默认）</label>
                <input
                  id="cli-codex-model"
                  value={draft.codex_model}
                  maxLength={128}
                  placeholder="留空用 Codex 默认，如 gpt-5.4"
                  onChange={(e) => updateDraft({ codex_model: e.target.value })}
                />
              </div>
              <div className="field">
                <label htmlFor="cli-codex-effort">Codex 思考深度（reasoning effort）</label>
                <select
                  id="cli-codex-effort"
                  value={draft.codex_effort}
                  onChange={(e) => updateDraft({ codex_effort: e.target.value })}
                >
                  <option value="">默认</option>
                  <option value="low">low</option>
                  <option value="medium">medium</option>
                  <option value="high">high</option>
                  <option value="xhigh">xhigh</option>
                </select>
              </div>

              <div className="field">
                <label htmlFor="cli-agy-preset">
                  反重力模型预设{cliModels.agy_detected ? '（已自动探测本机）' : ''}
                </label>
                <select
                  id="cli-agy-preset"
                  value={
                    draft.agy_model === ''
                      ? ''
                      : cliModels.agy.includes(draft.agy_model)
                        ? draft.agy_model
                        : '__custom__'
                  }
                  onChange={(e) => {
                    const val = e.target.value;
                    if (val !== '__custom__') updateDraft({ agy_model: val });
                  }}
                >
                  <option value="">跟随反重力默认配置</option>
                  {cliModels.agy.map((m) => (
                    <option key={m} value={m}>
                      {m}
                    </option>
                  ))}
                  {draft.agy_model !== '' && !cliModels.agy.includes(draft.agy_model) && (
                    <option value="__custom__">自定义（{draft.agy_model}）</option>
                  )}
                </select>
              </div>
              <div className="field">
                <label htmlFor="cli-agy-model">反重力模型 ID（可直接修改）</label>
                <input
                  id="cli-agy-model"
                  value={draft.agy_model}
                  maxLength={128}
                  placeholder="如 gemini-4-hydrogen-high"
                  onChange={(e) => updateDraft({ agy_model: e.target.value })}
                />
              </div>
              <div className="field">
                <label htmlFor="cli-agy-effort">反重力思考深度（effort）</label>
                <select
                  id="cli-agy-effort"
                  value={draft.agy_effort}
                  onChange={(e) => updateDraft({ agy_effort: e.target.value })}
                >
                  <option value="">默认</option>
                  <option value="none">none</option>
                  <option value="low">low</option>
                  <option value="medium">medium</option>
                  <option value="high">high</option>
                  <option value="xhigh">xhigh</option>
                  <option value="max">max</option>
                </select>
              </div>

              <div className="field">
                <label htmlFor="media-reply-cooldown">AI 发言最短间隔（秒，5–300）</label>
                <input
                  id="media-reply-cooldown"
                  type="number"
                  min={5}
                  max={300}
                  step={1}
                  value={draft.reply_cooldown_sec}
                  onChange={(e) => updateDraft({ reply_cooldown_sec: e.target.value })}
                />
              </div>
            </div>
            <label className="flex items-center gap-2">
              <input
                type="checkbox"
                checked={draft.hide_cli}
                onChange={(e) => updateDraft({ hide_cli: e.target.checked })}
              />
              后台隐藏 Codex / 反重力 CLI 窗口（取消勾选可在 Windows 弹出实时输出窗口便于观察）
            </label>
            <p className="muted">
              后台陪看与看播进程将持续运行直到手动点停止、切换暂停或关掉服务端窗口（已取消 75 秒休眠自动停播设定）。
            </p>
          </section>

          <section className="card">
            {message && (
              <p className="notice" role="status">
                {message}
              </p>
            )}
            <div className="actions">
              <button type="submit" className="button" disabled={saving || !dirty}>
                {saving ? '保存中…' : '保存陪看设置'}
              </button>
              <button
                type="button"
                className="button secondary"
                disabled={saving}
                onClick={() => {
                  setDraft(makeDraft(saved));
                  setError('');
                  setMessage('');
                  setTestNotice('');
                  setLlmTestNotice('');
                }}
              >
                {dirty ? '放弃未保存修改' : '重置草稿'}
              </button>
            </div>
          </section>
        </form>
      )}
    </section>
  );
}
