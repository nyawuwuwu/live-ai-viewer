import { useCallback, useEffect, useMemo, useState, type FormEvent } from 'react';
import { ApiError, type OperatorApi } from './api';
import { CatalogPicker, useModelCatalog } from './WatchCatalogPicker';
import { draftApiKeys, updateMediaDraft } from './watchMediaDraft';
import { catalogApiInput, forgetCachedCatalog, nextCodexEffort, OFFLINE_CODEX_EFFORTS } from './watchModelCatalog';

export type AudioMode = 'off' | 'api' | 'local';
export type LlmApiProvider = 'openai_chat' | 'gemini_native' | 'anthropic_messages';
export type AudioApiProvider =
  | 'openai_transcriptions'
  | 'openai_audio_chat'
  | 'gemini_native'
  | 'deepseek_asr';
export type LocalAsrEngine = 'sensevoice' | 'faster_whisper' | 'custom';
export type LocalAsrDevice = 'cuda' | 'cpu' | 'auto';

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
  allow_proxy_fake_ip: boolean;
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
  allow_proxy_fake_ip: boolean;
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
    allow_proxy_fake_ip: value.allow_proxy_fake_ip === true,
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

export default function WatchMediaSettings({
  api,
  onAudioOffSaved,
}: {
  api: OperatorApi;
  onAudioOffSaved: () => void;
}) {
  const [saved, setSaved] = useState<MediaSettingsPublic | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const catalogInput = useMemo(() => catalogApiInput(
    draft?.llm_api_provider ?? 'openai_chat', draft?.llm_api_base_url ?? '',
    draft?.llm_api_key ?? '', false,
  ), [draft?.llm_api_provider, draft?.llm_api_base_url, draft?.llm_api_key]);
  const [credentialRevision, setCredentialRevision] = useState(0);
  const apiCatalog = useModelCatalog(api, 'api', catalogInput, credentialRevision);
  const codexCatalog = useModelCatalog(api, 'codex');
  const agyCatalog = useModelCatalog(api, 'agy');
  const codexEntry = codexCatalog.view.models.find(model => model.id === draft?.codex_model.trim());
  const reportedEfforts = codexEntry?.efforts;
  const codexEfforts = reportedEfforts ?? OFFLINE_CODEX_EFFORTS;
  const unlistedEffort = Boolean(draft?.codex_effort && !codexEfforts.includes(draft.codex_effort));
  const needsEffortChoice = unlistedEffort && reportedEfforts !== undefined;
  const keepOldEffort = needsEffortChoice && draft?.codex_model.trim() === saved?.codex_model
    && draft?.codex_effort === saved?.codex_effort;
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
  }, [load]);

  const dirty = Boolean(
    saved && draft && JSON.stringify(draft) !== JSON.stringify(makeDraft(saved)),
  );

  function updateDraft(patch: Partial<Draft>) {
    setDraft((prev) => prev ? updateMediaDraft(prev, patch) : prev);
    setError('');
    setMessage('');
    setTestNotice('');
    setLlmTestNotice('');
  }

  function chooseCodexModel(id: string) {
    if (!draft) return;
    updateDraft({
      codex_model: id,
      codex_effort: nextCodexEffort(draft.codex_model, id, draft.codex_effort, codexCatalog.view.models),
    });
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
      if (needsEffortChoice && !keepOldEffort) throw new Error('当前 Codex 模型没有列出原思考深度，请改为默认或选择已列出的深度。');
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
        // Do not reapply an unlisted legacy setting when saving unrelated changes.
        ...(!keepOldEffort && { codex_model: draft.codex_model.trim(), codex_effort: draft.codex_effort }),
        agy_model: draft.agy_model.trim(),
        agy_effort: '',
        llm_api_provider: draft.llm_api_provider,
        llm_api_base_url: draft.llm_api_base_url.trim(),
        allow_proxy_fake_ip: draft.allow_proxy_fake_ip,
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
        ...draftApiKeys(draft),
      };
    } catch (issue) {
      setError(issue instanceof Error ? issue.message : '请检查输入参数。');
      return;
    }

    setSaving(true);
    try {
      const updated = await api.post<MediaSettingsPublic>('/v1/watch/media', payload);
      if (updated.audio_mode === 'off') onAudioOffSaved();
      if (saved && draft.llm_api_key.trim()) {
        forgetCachedCatalog('api', {provider: saved.llm_api_provider, base_url: saved.llm_api_base_url});
        setCredentialRevision(value => value + 1);
      }
      setSaved(updated);
      setDraft(makeDraft(updated));
      setMessage('设置已保存并实时生效。');
    } catch (issue) {
      setError(
        issue instanceof ApiError && issue.code === 'llm_api_origin_changed'
          ? '主对话的服务地址或接口协议已变更。请填入对应密钥，或先清除旧密钥。'
          : issue instanceof ApiError && issue.code === 'audio_api_origin_changed'
          ? '听声的服务地址或接口协议已变更。请填入对应密钥，或先清除旧密钥。'
          : issue instanceof ApiError && issue.code === 'media_storage_unavailable'
          ? '无法写入本机设置，请检查私有数据目录权限和磁盘空间。'
          : issue instanceof ApiError && issue.status === 400
          ? '请检查模型名称和服务地址。非本机服务必须使用 HTTPS；地址不能包含账号、密码、查询参数或片段。'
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
      // The saved key can be cleared while the form is pointed at a different draft endpoint.
      if (saved) forgetCachedCatalog('api', {provider: saved.llm_api_provider, base_url: saved.llm_api_base_url});
      setSaved(updated);
      setDraft((prev) => (prev ? { ...prev, llm_api_key: '' } : makeDraft(updated)));
      setCredentialRevision(value => value + 1);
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
    <section aria-labelledby="watch-media-heading" className="watch-tools">
      <header className="section-header">
        <div>
          <p className="eyebrow">MODEL &amp; PERCEPTION</p>
          <h1 id="watch-media-heading">模型与感知设置</h1>
          <p className="muted">
            配置 Codex / 反重力 CLI 与自定义直连 API，以及画面帧差采样、主播语音转写和 AI 发言间隔。
          </p>
        </div>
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
        <form onSubmit={(e) => void save(e)} noValidate className="watch-tools-form">
          <section className="card" aria-labelledby="interaction-cli-heading">
            <div className="section-header">
              <div>
                <h2 id="interaction-cli-heading">CLI 模型与窗口（Codex / 反重力）</h2>
                <p className="muted">分别读取本机 CLI 支持的模型列表并自动保存供下次选择（不会启动对话）；默认不内置过时预设，也可直接手填 ID 后保存。</p>
              </div>
              <span className="tag">主力模式</span>
            </div>
            <div className="settings-subgrid">
              <div className="settings-subcard">
                <h3>Codex CLI</h3>
                <CatalogPicker
                  id="cli-codex-preset" source="codex" catalog={codexCatalog}
                  modelId={draft.codex_model} onChoose={chooseCodexModel} disabled={saving}
                />
                <div className="field">
                  <label htmlFor="cli-codex-model">模型 ID（留空用 Codex 默认）</label>
                  <input
                    id="cli-codex-model"
                    value={draft.codex_model}
                    maxLength={128}
                    placeholder="如 gpt-5.4"
                    onChange={(e) => chooseCodexModel(e.target.value)}
                  />
                </div>
                <div className="field">
                  <label htmlFor="cli-codex-effort">思考深度（reasoning effort）</label>
                  <select
                    id="cli-codex-effort"
                    value={needsEffortChoice ? '#choose' : draft.codex_effort}
                    aria-describedby="cli-codex-effort-note"
                    onChange={(e) => updateDraft({ codex_effort: e.target.value })}
                  >
                    {needsEffortChoice && <option value="#choose" disabled hidden>请重新选择</option>}
                    <option value="">{codexEntry?.default_effort ? `模型默认（${codexEntry.default_effort}）` : '模型默认'}</option>
                    {codexEfforts.map(effort => <option key={effort} value={effort}>{effort}</option>)}
                    {unlistedEffort && !needsEffortChoice &&
                      <option value={draft.codex_effort}>{draft.codex_effort}（原设置，未验证）</option>}
                  </select>
                  <small id="cli-codex-effort-note">
                    {needsEffortChoice
                      ? `当前模型未列出原深度「${draft.codex_effort}」。${keepOldEffort ? '仍可保存其他设置。' : '保存前请重新选择。'}`
                      : reportedEfforts !== undefined ? '深度来自已获取的模型列表。'
                        : '获取 Codex 模型列表后会自动对齐支持的深度；未拉取时可暂选常用深度。'}
                  </small>
                </div>
              </div>

              <div className="settings-subcard">
                <h3>反重力 CLI</h3>
                <CatalogPicker
                  id="cli-agy-preset" source="agy" catalog={agyCatalog}
                  modelId={draft.agy_model} onChoose={id => updateDraft({ agy_model: id })} disabled={saving}
                />
                <div className="field">
                  <label htmlFor="cli-agy-model">模型 ID（可手填）</label>
                  <input
                    id="cli-agy-model"
                    value={draft.agy_model}
                    maxLength={128}
                    placeholder="如 gemini-4-hydrogen-high"
                    onChange={(e) => updateDraft({ agy_model: e.target.value })}
                  />
                  <small className="muted">
                    反重力模型 ID 本身已按思考强度（low / medium / high / xhigh）划分，直接选择对应档位即可。
                  </small>
                </div>
              </div>
            </div>
            <label className="check-row">
              <input
                type="checkbox"
                checked={draft.hide_cli}
                onChange={(e) => updateDraft({ hide_cli: e.target.checked })}
              />
              <span>后台隐藏 CLI 命令行窗口（取消勾选可在 Windows 弹出实时输出窗口便于排查）</span>
            </label>
          </section>

          <section className="card" aria-labelledby="llm-api-heading">
            <div className="section-header">
              <div>
                <h2 id="llm-api-heading">自定义对话 API（直连陪看与试聊）</h2>
                <p className="muted">
                  不依赖本机 CLI，工作台直接调用下方 API 看播、发弹幕、送礼与「人设试聊」（按已核验房间记忆上下文）。
                </p>
              </div>
              <span className={'tag ' + (saved.llm_api_model ? 'positive' : '')}>
                {saved.llm_api_model ? `${saved.llm_api_model}${saved.llm_api_has_key ? '' : ' · 无密钥'}` : '未配置'}
              </span>
            </div>
            <div className="actions">
              <small>快速填入常用示例：</small>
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
                <label htmlFor="llm-api-provider">接口协议</label>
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
                <label htmlFor="llm-api-base-url">Base URL（留空用官方默认）</label>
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
                      ? '同一协议和地址可留空复用已存密钥'
                      : '仅存本机私有配置；本机回环地址可留空'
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
              <div className="field">
                <label htmlFor="llm-api-model">对话模型 ID（可手填）</label>
                <input
                  id="llm-api-model"
                  value={draft.llm_api_model}
                  maxLength={128}
                  placeholder="如 deepseek-chat / gemini-2.5-flash / gpt-4o-mini"
                  onChange={(e) => updateDraft({ llm_api_model: e.target.value })}
                />
              </div>
              <CatalogPicker
                id="llm-api-catalog" source="api" catalog={apiCatalog}
                modelId={draft.llm_api_model} onChoose={id => updateDraft({ llm_api_model: id })} disabled={saving}
              />
            </div>
            <label className="check-row">
              <input
                type="checkbox"
                checked={draft.llm_api_vision}
                onChange={(e) => updateDraft({ llm_api_vision: e.target.checked })}
              />
              <span>该模型支持看图（开启后随更新附带直播截图；纯文本模型如 deepseek-chat 请保持关闭）</span>
            </label>
            <details>
              <summary>模型列表代理设置</summary>
              <label className="check-row">
                <input type="checkbox" checked={draft.allow_proxy_fake_ip}
                  onChange={e => updateDraft({ allow_proxy_fake_ip: e.target.checked })} />
                <span>允许本机代理的 Fake-IP（198.18.0.0/15）；仅影响 HTTPS 模型列表，保存后生效。</span>
              </label>
            </details>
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
              {dirty && <small>请先点击底部保存，再测试对话 API。</small>}
            </div>
            {llmTestNotice && (
              <p className={llmTestOk ? 'notice' : 'notice error'} role="status">
                {llmTestNotice}
              </p>
            )}
          </section>

          <section className="card" aria-labelledby="vision-cadence-heading">
            <div className="section-header">
              <div>
                <h2 id="vision-cadence-heading">画面帧差采样与发言节奏</h2>
                <p className="muted">
                  本机预览保持每 3 秒刷新；传给 AI 的画面按帧差自动调频，纯弹幕或语音更新不会重复发送旧图。
                </p>
              </div>
              <span className="tag">
                画面 {saved.image_fast_sec}s/{saved.image_slow_sec}s · 发言 {saved.reply_cooldown_sec}s
              </span>
            </div>
            <div className="form-grid">
              <div className="field">
                <label htmlFor="media-fast-sec">画面变化大时采样间隔（秒，3–60）</label>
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
                <label htmlFor="media-slow-sec">画面变化小时采样间隔（秒，5–300）</label>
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
          </section>

          <section className="card" aria-labelledby="audio-listening-heading">
            <div className="section-header">
              <div>
                <h2 id="audio-listening-heading">主播语音与听声转写</h2>
                <p className="muted">
                  工作台的「仅预览」不会向听声 API 发送音频，单独允许外部 MCP 接入也不会开启 API 转写。
                  选择 API 转写并启动内置观众后，人声片段可能发往所配服务（本机或云端）。后台观看时本机扬声器不会出声。
                </p>
              </div>
              <span className={'tag ' + (draft.audio_mode === 'api' && saved.audio_ready ? 'positive' : '')}>
                {draft.audio_mode === 'api'
                  ? 'API 转写'
                  : draft.audio_mode === 'local'
                    ? '本地听声（预留）'
                    : '已关闭音频'}
              </span>
            </div>
            <div className="form-grid-3">
              <div className="field">
                <label htmlFor="media-audio-mode">音频处理方式</label>
                <select
                  id="media-audio-mode"
                  value={draft.audio_mode}
                  onChange={(e) => updateDraft({ audio_mode: e.target.value as AudioMode })}
                >
                  <option value="api">API 转写（推荐）</option>
                  <option value="local">本地听声接口（预留）</option>
                  <option value="off">关闭音频采集</option>
                </select>
              </div>
              <div className="field">
                <label htmlFor="media-audio-interval">切片间隔（秒，3–60）</label>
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
            {draft.audio_mode !== 'off' && (
              <small>每段最多转写 10 秒，转写过慢时最多保留最近 120 秒待处理音频并丢弃更早片段。</small>
            )}

            {draft.audio_mode === 'local' && (
              <div className="settings-subcard">
                <h3>本地 ASR 引擎（接口预留）</h3>
                <div className="form-grid">
                  <div className="field">
                    <label htmlFor="media-local-engine">目标引擎</label>
                    <select
                      id="media-local-engine"
                      value={draft.local_asr_engine}
                      onChange={(e) =>
                        updateDraft({ local_asr_engine: e.target.value as LocalAsrEngine })
                      }
                    >
                      <option value="sensevoice">SenseVoiceSmall（中文直播/唱歌/BGM 推荐）</option>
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
                  当前仅预留本地听声后端接口（未内置权重）。若本机已运行独立 Whisper/SenseVoice HTTP 服务，请选择上方「API 转写（推荐）」并填写 Base URL 为 <code>http://127.0.0.1:8000/v1</code>（免密钥）。
                </p>
              </div>
            )}

            {draft.audio_mode === 'api' && (
              <div className="settings-subcard">
                <h3>转写服务配置</h3>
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
                        Gemini 原生音频 (generateContent · 分辨说话/唱歌/BGM 最准)
                      </option>
                      <option value="deepseek_asr">
                        DeepSeek 语音识别 (/v1/tools/asr)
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
                    <label htmlFor="media-api-base-url">Base URL（留空用官方默认）</label>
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
                          : '仅存本机私有配置；本机回环地址可留空'
                      }
                      onChange={(e) => updateDraft({ audio_api_key: e.target.value })}
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="media-api-lang">语言代码（可选）</label>
                    <input
                      id="media-api-lang"
                      value={draft.audio_api_language}
                      maxLength={16}
                      placeholder="zh / ja / en"
                      onChange={(e) => updateDraft({ audio_api_language: e.target.value })}
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="media-api-prompt">热词 / 提示（可选）</label>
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
                      清除已存听声密钥
                    </button>
                  )}
                  {dirty && <small>请先点击底部保存，再测试听声 API。</small>}
                </div>
                {testNotice && (
                  <p className={testOk ? 'notice' : 'notice error'} role="status">
                    {testNotice}
                  </p>
                )}
              </div>
            )}
          </section>

          <div className={'card sticky-save-bar' + (dirty ? ' dirty' : '')}>
            <div className="section-header">
              <div className="actions">
                <button type="submit" className="button" disabled={saving || !dirty}>
                  {saving ? '保存中…' : '保存陪看设置'}
                </button>
                {dirty && (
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
                    放弃未保存修改
                  </button>
                )}
              </div>
              {message ? (
                <span className="tag positive" role="status">{message}</span>
              ) : dirty ? (
                <span className="tag">有未保存修改</span>
              ) : (
                <small>设置已同步，后台陪看将持续运行直至手动停止。</small>
              )}
            </div>
          </div>
        </form>
      )}
    </section>
  );
}
