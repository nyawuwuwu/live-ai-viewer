import { useCallback, useState, type FormEvent } from 'react';
import type { OperatorApi } from './api';
import { Field, friendlyError, LoadingOrError, SaveStatus, usePanelData } from './operatorForms';
import { decimalValue, integerValue } from './operatorFormValues';

import { modelDraftAcknowledgement, modelDraftSnapshot } from './operatorEvidence';
import type { DraftProvider, Mode, ModelDraftSnapshot as Snapshot, Perception } from './operatorEvidence';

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

function ModelEditor({ api, initial, reload, healthy, readEpoch, snapshotEpoch, currentEpoch }: {
  api: OperatorApi; initial: Snapshot; reload: () => void; healthy: boolean;
  readEpoch: number; snapshotEpoch: number; currentEpoch: () => number;
}) {
  const [saved, setSaved] = useState(initial);
  const [draft, setDraft] = useState(() => draftFrom(initial));
  const [saving, setSaving] = useState(false);
  const [needsRead, setNeedsRead] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const baseline = draftFrom(saved);
  const dirty = JSON.stringify(baseline) !== JSON.stringify(draft);
  const confirmed = healthy && readEpoch === snapshotEpoch && !needsRead;
  function change(next: Draft) {
    setDraft(next);
    setError('');
    setMessage('');
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const requestEpoch = currentEpoch();
    if (saving || !dirty || !confirmed || requestEpoch !== snapshotEpoch) return;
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
      const response = await api.put<unknown>('/v1/model-perception', {
        revision: saved.revision,
        draft_provider: draft.provider,
        perception,
      });
      if (currentEpoch() !== requestEpoch) return;
      const canonical = modelDraftAcknowledgement(response, saved.revision);
      setSaved(canonical);
      setDraft(draftFrom(canonical));
      setMessage(canonical.persistence === 'private_local_draft'
        ? '已保存本机草稿，未启动模型或媒体采集。'
        : '草稿只保存在当前进程，重启后丢失。不启动模型或媒体采集。');
    } catch (issue) {
      if (currentEpoch() !== requestEpoch) return;
      const status = typeof issue === 'object' && issue !== null && 'status' in issue ? issue.status : undefined;
      if (status !== 400 && status !== 413 && status !== 422) setNeedsRead(true);
      setError(friendlyError(issue, true));
    } finally {
      setSaving(false);
    }
  }

  return (
    <>
      <section className="card" aria-labelledby="effective-heading">
        <div className="section-header"><h2 id="effective-heading">本地能力</h2><span className="tag">{confirmed ? '未连接外部模型' : '运行状态无法确认'}</span></div>
        <p>{confirmed
          ? '当前实际模式：FakeLLM · 纯文字（仅本机合成）。本页不启动真实模型，也不代表已验证模型效果。'
          : '当前运行状态无法确认。本页不会启动真实模型。'}</p>
        <p className="muted">保存只更新草稿，不会连接 B站、启动媒体采集或上传媒体。</p>
      </section>
      <section className="card" aria-labelledby="model-draft-heading">
        <h2 id="model-draft-heading">模型与感知草稿</h2>
        <div className="notice my-4" role="status">
          <p><strong>服务端上次确认的草稿</strong></p>
          {confirmed ? (
            <>
              <dl className="grid gap-2 mt-2">
                <div><dt className="inline muted">提供方：</dt><dd className="inline">{providerNames[saved.draft_provider]}</dd></div>
                <div><dt className="inline muted">感知模式：</dt><dd className="inline">{modeNames[saved.perception.mode]}</dd></div>
                <div><dt className="inline muted">版本：</dt><dd className="inline">{saved.revision === 0 ? '0（服务端初始草稿）' : saved.revision}</dd></div>
                <div><dt className="inline muted">保存方式：</dt><dd className="inline">{saved.persistence === 'private_local_draft'
                  ? (saved.revision === 0 ? '配置为本机保存，初始草稿不代表已写入磁盘。' : '本机私有草稿')
                  : '仅当前进程，重启后丢失'}</dd></div>
              </dl>
              <p className="muted mt-2">这些是草稿值，不是正在使用的模型或感知模式。</p>
            </>
          ) : <p>暂无法确认草稿版本与保存方式，请重新读取。</p>}
        </div>
        <form onSubmit={submit} noValidate aria-label="编辑草稿">
          <fieldset disabled={saving} className="grid gap-4">
            <legend className="mb-2 font-semibold">当前编辑{dirty ? '（未保存）' : ''}</legend>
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
            {confirmed
              ? <SaveStatus message={message || (saved.revision === 0 && !dirty ? '当前编辑与服务端初始草稿一致。' : '')}
                  error={error} dirty={dirty} />
              : error && <p role="alert" className="notice error">{error}</p>}
            <div className="actions">
              <button type="submit" className="button" disabled={!dirty || saving || !confirmed}>{saving ? '正在保存…' : '保存模型与感知草稿'}</button>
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

export default function ModelPerception({ api, healthy, readEpoch, currentEpoch }: {
  api: OperatorApi; healthy: boolean; readEpoch: number; currentEpoch: () => number;
}) {
  const load = useCallback(async (signal: AbortSignal) => {
    // Status recovery is not a successful draft read. A response belongs to the
    // connectivity generation that started it, not the generation that displays it.
    const epoch = currentEpoch();
    const snapshot = modelDraftSnapshot(await api.get<unknown>('/v1/model-perception', signal));
    return { snapshot, epoch };
  }, [api, currentEpoch]);
  const { state, reload } = usePanelData(load);
  return (
    <section className="grid gap-4" aria-labelledby="model-heading">
      <header className="page-heading">
        <p className="eyebrow">输入与模型</p>
        <h1 id="model-heading">模型与感知</h1>
        <p className="muted">保存模型和感知草稿；这里不会自动启动或连接推理引擎。</p>
      </header>
      <LoadingOrError state={state} reload={reload} />
      {state.kind === 'ready' && (
        <ModelEditor api={api} initial={state.value.snapshot} reload={reload} healthy={healthy}
          readEpoch={readEpoch} snapshotEpoch={state.value.epoch} currentEpoch={currentEpoch} />
      )}
      <OfflineConfig api={api} />
    </section>
  );
}
