import { useCallback, useState, type FormEvent } from 'react';
import type { OperatorApi } from './api';
import { Field, friendlyError, LoadingOrError, SaveStatus, usePanelData } from './operatorForms';
import { decimalValue, integerValue } from './operatorFormValues';

type Mode = 'text_only' | 'asr_plus_vision' | 'omni_direct';
type DraftProvider = 'fake' | 'openai_compat' | 'gemini_native';
type Persistence = 'private_local_draft' | 'process_only';
type Perception = {
  mode: Mode;
  vision_enabled: boolean;
  frame_interval_sec: number;
  frame_diff_threshold: number;
  vad_min_clip_sec: number;
  vad_max_clip_sec: number;
  vad_silence_ms: number;
  fallback_to_asr: boolean;
};
type Snapshot = {
  provider: 'fake';
  model: 'fake';
  draft_provider: DraftProvider;
  perception: Perception;
  revision: number;
  effective_mode: 'text_only';
  external_connection_enabled: false;
  persistence: Persistence;
  applied: false;
};
type NumericKey = Exclude<keyof Perception, 'mode' | 'vision_enabled' | 'fallback_to_asr'>;
type Draft = {
  provider: DraftProvider;
  mode: Mode;
  vision: boolean;
  fallback: boolean;
  values: Record<NumericKey, string>;
};

const numericFields = [
  ['frame_interval_sec', '画面采样间隔（秒）'],
  ['frame_diff_threshold', '画面变化阈值（0–1）'],
  ['vad_min_clip_sec', '最短语音片段（秒）'],
  ['vad_max_clip_sec', '最长语音片段（秒）'],
  ['vad_silence_ms', '语音停顿阈值（毫秒）'],
] as const;
const providerNames: Record<DraftProvider, string> = {
  fake: 'FakeLLM（仅合成预览）',
  openai_compat: 'OpenAI 兼容方案（仅草稿）',
  gemini_native: 'Gemini 原生方案（仅草稿）',
};
const modeNames: Record<Mode, string> = {
  text_only: '纯文字',
  asr_plus_vision: '本地语音转写 + 可选画面',
  omni_direct: '全模态直接输入',
};

function draftFrom(value: Snapshot): Draft {
  return {
    provider: value.draft_provider,
    mode: value.perception.mode,
    vision: value.perception.vision_enabled,
    fallback: value.perception.fallback_to_asr,
    values: Object.fromEntries(numericFields.map(([key]) => [key, String(value.perception[key])])) as Draft['values'],
  };
}

function gather(draft: Draft, unchanged: Draft, saved: Snapshot): Perception {
  const perception: Perception = {
    ...saved.perception,
    mode: draft.mode,
    vision_enabled: draft.vision,
    fallback_to_asr: draft.fallback,
  };
  for (const [key, label] of numericFields) {
    if (draft.values[key] === unchanged.values[key]) continue;
    const raw = draft.values[key];
    switch (key) {
      case 'vad_silence_ms': {
        const milliseconds = integerValue(raw, label, 1);
        if (milliseconds > 60000) throw new Error('语音停顿阈值不能超过 60,000 毫秒。');
        perception[key] = milliseconds;
        break;
      }
      case 'frame_diff_threshold':
        perception[key] = decimalValue(raw, label, 0, 1);
        break;
      case 'frame_interval_sec':
        perception[key] = decimalValue(raw, label, 0.1, 3600);
        break;
      default:
        perception[key] = decimalValue(raw, label, 0.001, 60);
    }
  }
  if (perception.vad_min_clip_sec > perception.vad_max_clip_sec) throw new Error('最短语音片段不能超过最长语音片段。');
  return perception;
}

function OfflineConfig({ api }: { api: OperatorApi }) {
  const [state, setState] = useState<'hidden' | 'loading' | 'ready' | 'failed'>('hidden');
  const [config, setConfig] = useState('');
  const [error, setError] = useState('');

  async function show() {
    setState('loading');
    try {
      const { offline_config } = await api.get<{ offline_config: unknown }>('/v1/operator/export');
      if (offline_config == null) throw new Error('Missing export');
      setConfig(typeof offline_config === 'string' ? offline_config : JSON.stringify(offline_config, null, 2));
      setState('ready');
    } catch (issue) {
      setError(friendlyError(issue));
      setState('failed');
    }
  }
  return (
    <section className="card" aria-labelledby="offline-config-heading">
      <h2 id="offline-config-heading">离线配置片段</h2>
      <p className="muted">仅展示本地模拟可用的配置，不包含密钥，也不启用草稿里的外部模型。</p>
      {(state === 'hidden' || state === 'failed') && (
        <button type="button" className="button secondary" onClick={show}>查看离线配置片段</button>
      )}
      {state === 'failed' && <p role="alert" className="notice error">{error}</p>}
      {state === 'loading' && <p role="status" className="notice">正在读取配置…</p>}
      {state === 'ready' && (
        <>
          <button type="button" className="button secondary" onClick={() => { setState('hidden'); setConfig(''); }}>收起配置片段</button>
          <pre className="mt-3 whitespace-pre-wrap break-words" tabIndex={0} aria-label="可复制的离线配置">{config}</pre>
        </>
      )}
    </section>
  );
}

function ModelEditor({ api, initial, reload }: { api: OperatorApi; initial: Snapshot; reload: () => void }) {
  const [saved, setSaved] = useState(initial);
  const [draft, setDraft] = useState(() => draftFrom(initial));
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const baseline = draftFrom(saved);
  const dirty = JSON.stringify(baseline) !== JSON.stringify(draft);
  function change(next: Draft) {
    setDraft(next);
    setError('');
    setMessage('');
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saving || !dirty) return;
    setError('');
    setMessage('');
    let perception: Perception;
    try {
      perception = gather(draft, baseline, saved);
    } catch (issue) {
      setError(issue instanceof Error ? issue.message : '请检查感知设置。');
      return;
    }
    setSaving(true);
    try {
      const canonical = await api.put<Snapshot>('/v1/model-perception', {
        revision: saved.revision,
        draft_provider: draft.provider,
        perception,
      });
      setSaved(canonical);
      setDraft(draftFrom(canonical));
      setMessage(canonical.persistence === 'private_local_draft'
        ? '已保存本机草稿，未启动模型或媒体采集。'
        : '草稿只保存在当前进程，重启后丢失。不启动模型或媒体采集。');
    } catch (issue) {
      setError(friendlyError(issue, true));
    } finally {
      setSaving(false);
    }
  }

  return (
    <>
      <section className="card" aria-labelledby="effective-heading">
        <div className="section-header"><h2 id="effective-heading">本地能力</h2><span className="tag">未连接外部模型</span></div>
        <p>本工作台不启动真实模型；FakeLLM 仅在合成预览中使用。</p>
        <p className="muted">保存这页只会保存草稿，不会启动模型、摄像头、麦克风，也不会上传媒体。</p>
      </section>
      <section className="card" aria-labelledby="model-draft-heading">
        <div className="section-header">
          <h2 id="model-draft-heading">模型与感知草稿</h2>
          <span className="tag">{saved.persistence === 'private_local_draft' ? '本机草稿' : '进程内草稿'}</span>
        </div>
        <form onSubmit={submit} noValidate>
          <fieldset disabled={saving} className="grid gap-4">
            <div className="form-grid">
              <Field label="草稿模型提供方">
                <select value={draft.provider} onChange={(event) => change({ ...draft, provider: event.target.value as DraftProvider })}>
                  {Object.entries(providerNames).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
                </select>
              </Field>
              <Field label="感知模式">
                <select value={draft.mode} onChange={(event) => change({ ...draft, mode: event.target.value as Mode })}>
                  {Object.entries(modeNames).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
                </select>
              </Field>
            </div>
            {draft.mode === 'omni_direct' && (
              <p className="notice">全模态需要模型实际支持音频；这里仅记录草稿，不会测试能力或自动连接。</p>
            )}
            <div className="form-grid">
              <label className="flex items-center gap-2">
                <input type="checkbox" checked={draft.vision} onChange={(event) => change({ ...draft, vision: event.target.checked })} />
                允许使用采样画面（草稿）
              </label>
              <label className="flex items-center gap-2">
                <input type="checkbox" checked={draft.fallback} onChange={(event) => change({ ...draft, fallback: event.target.checked })} />
                全模态不可用时改为转写（草稿）
              </label>
            </div>
            <div className="form-grid">
              {numericFields.map(([key, label]) => (
                <Field key={key} label={label}>
                  <input type="text" inputMode={key === 'vad_silence_ms' ? 'numeric' : 'decimal'} autoComplete="off"
                    value={draft.values[key]} onChange={(event) => change({ ...draft, values: { ...draft.values, [key]: event.target.value } })} />
                </Field>
              ))}
            </div>
            <SaveStatus message={message} error={error} dirty={dirty} />
            <div className="actions">
              <button type="submit" className="button" disabled={!dirty || saving}>{saving ? '正在保存…' : '保存模型与感知草稿'}</button>
              <button type="button" className="button secondary" onClick={reload}>
                {dirty ? '放弃草稿并重新读取' : '重新读取'}
              </button>
            </div>
          </fieldset>
        </form>
      </section>
    </>
  );
}

export default function ModelPerception({ api }: { api: OperatorApi }) {
  const load = useCallback((signal: AbortSignal) => api.get<Snapshot>('/v1/model-perception', signal), [api]);
  const { state, reload } = usePanelData(load);
  return (
    <section className="grid gap-4" aria-labelledby="model-heading">
      <header className="page-heading">
        <p className="eyebrow">输入与模型</p>
        <h1 id="model-heading">模型与感知</h1>
        <p className="muted">保存模型和感知草稿；这里不会自动启动或连接推理引擎。</p>
      </header>
      <LoadingOrError state={state} reload={reload} />
      {state.kind === 'ready' && <ModelEditor api={api} initial={state.value} reload={reload} />}
      <OfflineConfig api={api} />
    </section>
  );
}
