import { useCallback, useState, type FormEvent } from 'react';
import type { OperatorApi } from './api';
import { Field, friendlyError, LoadingOrError, SaveStatus, usePanelData } from './operatorForms';
import { utf8Length } from './operatorFormValues';

type Snapshot = {
  name: string;
  instructions: string;
  revision: number;
  persistence: 'private_local_draft' | 'process_only';
  applied: false;
};
type Preview = {
  mode: 'fake_preview';
  persona_revision: number;
  proposal: { proposal_type: 'send_message' | 'silence'; text?: string; reason: string };
  external_model_calls: 0;
  applied: false;
};

function PersonaEditor({ api, initial, reload }: { api: OperatorApi; initial: Snapshot; reload: () => void }) {
  const [saved, setSaved] = useState(initial);
  const [name, setName] = useState(initial.name);
  const [instructions, setInstructions] = useState(initial.instructions);
  const [saving, setSaving] = useState(false);
  const [previewing, setPreviewing] = useState(false);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [previewError, setPreviewError] = useState('');
  const dirty = name !== saved.name || instructions !== saved.instructions;
  const bytes = utf8Length(instructions);
  const invalidName = name.trim().length === 0 || Array.from(name.trim()).length > 128;
  const tooLong = bytes > 4096;
  const blankInstructions = instructions.trim().length === 0;
  const busy = saving || previewing;

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!dirty || busy) return;
    setMessage('');
    setError('');
    if (invalidName || blankInstructions || tooLong) {
      setError(invalidName ? '请填写 1–128 个字符的人设名称。'
        : blankInstructions ? '请填写风格与指令，不要只输入空白。' : '风格与指令须在 4,096 字节以内。');
      return;
    }
    setSaving(true);
    try {
      const canonical = await api.put<Snapshot>('/v1/persona', { name, instructions, revision: saved.revision });
      setSaved(canonical);
      setName(canonical.name);
      setInstructions(canonical.instructions);
      setPreview(null);
      setPreviewError('');
      setMessage(canonical.persistence === 'private_local_draft'
        ? '人设草稿已保存在本机，未应用到运行中的会话。'
        : '人设草稿已保存到当前进程，重启后会清除，未应用到运行中的会话。');
    } catch (issue) {
      setError(friendlyError(issue, true));
    } finally {
      setSaving(false);
    }
  }

  async function getPreview() {
    if (busy || dirty) return;
    setPreviewing(true);
    setPreviewError('');
    setPreview(null);
    try {
      const result = await api.post<Preview>('/v1/persona/preview');
      if (result.persona_revision !== saved.revision) {
        setPreviewError('已经有另一份保存版本。请重新读取后再预览。');
      } else {
        setPreview(result);
      }
    } catch (issue) {
      setPreviewError(friendlyError(issue));
    } finally {
      setPreviewing(false);
    }
  }

  return (
    <>
      <section className="card" aria-labelledby="persona-draft-heading">
        <div className="section-header">
          <h2 id="persona-draft-heading">本地人设草稿</h2>
          <span className="tag">{saved.persistence === 'private_local_draft' ? '本机草稿' : '进程内草稿'}</span>
        </div>
        <p className="muted">写希望采用的语气、用词和回复长度。不要填入账号、密码、密钥或直播观众的个人信息。</p>
        <form onSubmit={submit} noValidate>
          <fieldset disabled={busy} className="grid gap-4">
            <Field label="人设名称">
              <input required type="text" maxLength={128} autoComplete="off" value={name}
                onChange={(event) => { setName(event.target.value); setMessage(''); setError(''); }} />
            </Field>
            <Field label="风格与指令" help={
              tooLong ? `已超出限制：${bytes.toLocaleString('zh-CN')} / 4,096 字节`
                : `${bytes.toLocaleString('zh-CN')} / 4,096 字节（中文通常占多个字节）`
            }>
              <textarea required rows={8} maxLength={4096} autoComplete="off" aria-invalid={tooLong || (dirty && blankInstructions)} value={instructions}
                onChange={(event) => { setInstructions(event.target.value); setMessage(''); setError(''); }} />
            </Field>
            <SaveStatus message={message} error={error} dirty={dirty} />
            <div className="actions">
              <button type="submit" className="button" disabled={!dirty || busy}>
                {saving ? '正在保存…' : '保存人设草稿'}
              </button>
              <button type="button" className="button secondary" onClick={reload}>
                {dirty ? '放弃草稿并重新读取' : '重新读取'}
              </button>
            </div>
          </fieldset>
        </form>
      </section>
      <section className="card" aria-labelledby="persona-preview-heading">
        <h2 id="persona-preview-heading">模拟预览</h2>
        <p className="muted">使用已保存的草稿版本和固定的合成示例。只验证建议流程，不代表真实模型的人设效果，不会发送消息。</p>
        {dirty && <p className="notice">草稿已修改，请先保存再预览。</p>}
        <button type="button" className="button secondary" disabled={busy || dirty} onClick={getPreview}>
          {previewing ? '正在预览…' : '预览模拟示例'}
        </button>
        {previewError && <p role="alert" className="notice error">{previewError}</p>}
        {preview && !dirty && (
          <div role="status" className="notice" aria-live="polite">
            <p><strong>{preview.proposal.proposal_type === 'silence' ? '建议：不回复' : '建议：回复'}</strong></p>
            {preview.proposal.text && <p className="break-words">{preview.proposal.text}</p>}
            <p className="muted">{preview.proposal.reason}</p>
            <p className="muted">外部模型调用：0；未应用；未发送。</p>
          </div>
        )}
      </section>
    </>
  );
}

export default function PersonaStudio({ api }: { api: OperatorApi }) {
  const load = useCallback((signal: AbortSignal) => api.get<Snapshot>('/v1/persona', signal), [api]);
  const { state, reload } = usePanelData(load);
  return (
    <section className="grid gap-4" aria-labelledby="persona-heading">
      <header className="page-heading">
        <p className="eyebrow">对话风格</p>
        <h1 id="persona-heading">人设工作室</h1>
        <p className="muted">写下风格，保存到本地，再用模拟示例检查建议流程。</p>
      </header>
      <LoadingOrError state={state} reload={reload} />
      {state.kind === 'ready' && <PersonaEditor api={api} initial={state.value} reload={reload} />}
    </section>
  );
}
