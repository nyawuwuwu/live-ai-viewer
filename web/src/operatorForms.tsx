import { cloneElement, useEffect, useId, useState, type ReactElement, type ReactNode } from 'react';

export type FetchState<T> =
  | { kind: 'loading' }
  | { kind: 'failed'; message: string }
  | { kind: 'ready'; value: T };

export function friendlyError(error: unknown, writing = false): string {
  const status =
    typeof error === 'object' && error !== null && 'status' in error ? error.status : undefined;
  if (status === 401 || status === 403) return '当前操作者权限已失效，请返回连接页重新授权。';
  if (status === 409) return '配置与当前状态冲突。请重新读取后再手动保存。';
  if (status === 503 && typeof error === 'object' && error !== null && 'code' in error
    && error.code === 'operator_review_storage_unavailable')
    return '本机查看标记暂不可用，请重新读取核对记录。结果和保留额度不受此标记影响。';
  if (status === 503) return '本地服务或草稿存储暂不可用，请先重新读取确认当前状态。';
  if (status === 413) return '内容超出本地接口的大小限制，请缩短后再试。';
  if (status === 400 || status === 422)
    return '本地服务没有接受这些值。请检查范围、选项或屏蔽规则，再手动保存。';
  return writing
    ? '未能确认保存结果。没有自动重试，请重新读取确认后再操作。'
    : '未能读取本地服务，请确认控制台仍在运行后重试。';
}

export function usePanelData<T>(load: (signal: AbortSignal) => Promise<T>) {
  const [version, setVersion] = useState(0);
  const [state, setState] = useState<FetchState<T>>({ kind: 'loading' });
  useEffect(() => {
    const controller = new AbortController();
    load(controller.signal).then(
      (value) => {
        if (!controller.signal.aborted) setState({ kind: 'ready', value });
      },
      (error: unknown) => {
        if (!controller.signal.aborted)
          setState({ kind: 'failed', message: friendlyError(error) });
      },
    );
    return () => controller.abort();
  }, [load, version]);
  const reload = () => {
    setState({ kind: 'loading' });
    setVersion((v) => v + 1);
  };
  return { state, reload };
}

export function LoadingOrError({
  state,
  reload,
}: {
  state: FetchState<unknown>;
  reload: () => void;
}) {
  if (state.kind === 'loading') return <p role="status" className="notice">正在读取本地配置…</p>;
  if (state.kind === 'failed')
    return (
      <div className="notice error">
        <p role="alert">{state.message}</p>
        <button type="button" className="button secondary" onClick={reload}>重新读取</button>
      </div>
    );
  return null;
}

export function Field({ label, help, children }: {
  label: string;
  help?: ReactNode;
  children: ReactElement<{ id?: string; 'aria-describedby'?: string }>;
}) {
  const id = useId();
  return (
    <div className="field">
      <label htmlFor={id}>{label}</label>
      {cloneElement(children, { id, 'aria-describedby': help ? `${id}-hint` : undefined })}
      {help && <small id={`${id}-hint`} className="muted">{help}</small>}
    </div>
  );
}

export function SaveStatus({ message, error, dirty }: { message: string; error: string; dirty: boolean }) {
  return (
    <>
      {error && <p role="alert" className="notice error">{error}</p>}
      <p role="status" aria-live="polite" className={message ? 'notice' : 'muted'}>
        {message || (dirty ? '有未保存的改动。' : '草稿已与已保存的设置同步。')}
      </p>
    </>
  );
}

