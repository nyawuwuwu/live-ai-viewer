import { useCallback, useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { ApiError, type OperatorApi } from './api'
import { parseManualBatteryInput, readManualBatteryNote, type ManualBatteryNote } from './mockManualBatteryValues'

const PATH = '/v1/operator/manual-battery-note'
type Operation = { kind: 'read' } | { kind: 'write'; battery: number | null }
type State =
  | { kind: 'waiting' | 'unavailable' }
  | { kind: 'missing' | 'read_failed' | 'write_failed'; epoch: number }
  | { kind: 'ready'; epoch: number; value: ManualBatteryNote; message: string }
type Active = { epoch: number; controller: AbortController }

export type OperatorNoteHealth = {
  healthy: boolean
  readEpoch: number
  currentEpoch: () => number
}

export default function OperatorManualBatteryNote({
  api, healthy, readEpoch, currentEpoch,
}: { api: OperatorApi } & OperatorNoteHealth) {
  const header = useId()
  const input = useId()
  const help = useId()
  const active = useRef<Active | null>(null)
  const [state, setState] = useState<State>({ kind: 'waiting' })
  const [editor, setEditor] = useState<{ epoch: number; value: string } | null>(null)
  const [busy, setBusy] = useState<Operation['kind'] | null>(null)

  const operate = useCallback(async (operation: Operation) => {
    if (active.current) return
    const request = { epoch: currentEpoch(), controller: new AbortController() }
    const signal = request.controller.signal
    active.current = request
    setBusy(operation.kind)
    setState({ kind: 'waiting' })
    setEditor(null)
    const current = () => active.current === request && !signal.aborted && request.epoch === currentEpoch()
    try {
      const result = operation.kind === 'read'
        ? await api.get<unknown>(PATH, signal)
        : await api.put<unknown>(PATH, { battery: operation.battery }, signal)
      if (!current()) return
      const value = readManualBatteryNote(result)
      if (operation.kind === 'write' && value.battery !== operation.battery) throw new Error('unconfirmed_note')
      setState({
        kind: 'ready', epoch: request.epoch, value,
        message: operation.kind === 'read' ? '' : value.battery === null ? '已清除手记。' : '已保存本机手记。',
      })
      setEditor({ epoch: request.epoch, value: value.battery === null ? '' : String(value.battery) })
    } catch (error) {
      if (!current()) return
      setState({
        kind: error instanceof ApiError && error.status === 404 && operation.kind === 'read'
          ? 'missing' : operation.kind === 'read' ? 'read_failed' : 'write_failed',
        epoch: request.epoch,
      })
    } finally {
      if (active.current === request) {
        active.current = null
        setBusy(null)
      }
    }
  }, [api, currentEpoch])

  useEffect(() => {
    function abort() {
      active.current?.controller.abort()
      active.current = null
    }
    function hide() {
      abort()
      setState({ kind: 'unavailable' })
      setEditor(null)
      setBusy(null)
    }
    void operate({ kind: 'read' })
    window.addEventListener('pagehide', hide)
    return () => {
      window.removeEventListener('pagehide', hide)
      abort()
    }
  }, [operate])

  useEffect(() => {
    if (active.current && active.current.epoch !== readEpoch) {
      active.current.controller.abort()
      active.current = null
      setBusy(null)
    }
  }, [readEpoch])

  const confirmed = healthy && 'epoch' in state && state.epoch === readEpoch
  const note = confirmed && state.kind === 'ready' ? state.value : null
  const missing = confirmed && state.kind === 'missing'
  const draft = confirmed && editor?.epoch === readEpoch ? editor.value : ''
  const number = parseManualBatteryInput(draft)
  const canWrite = () => note !== null && busy === null && !active.current && currentEpoch() === readEpoch
  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (canWrite() && number !== null) void operate({ kind: 'write', battery: number })
  }

  return <section className="card grid gap-2" aria-labelledby={header}>
    <h2 id={header}>电池手记（本人手动）</h2>
    <p><strong>B站官方电池余额：未接入</strong></p>
    {missing ? <p className="muted">此模式没有手记。</p> : <>
      <p className="muted" id={help}>
        不查询或自动同步，只记录本人填写的电池数和本机记录时间。与账号、人民币预算、报价、批准和发送无关。仅保留在当前本机服务进程，重启清空。
      </p>
      <dl>
        <dt>手工记录</dt>
        <dd>{note === null ? (busy === 'read' && healthy ? '正在读取' : '当前手记未确认')
          : note.battery === null ? '未填写（不是 0）' : `${note.battery} 电池`}</dd>
        {note?.recorded_at && <>
          <dt>本机记录时间</dt>
          <dd><time dateTime={note.recorded_at}>{new Date(note.recorded_at).toLocaleString('zh-CN')}</time></dd>
        </>}
      </dl>
      <form onSubmit={save} noValidate>
        <div className="field">
          <label htmlFor={input}>手工填写电池数</label>
          <input id={input} inputMode="numeric" autoComplete="off" spellCheck={false} maxLength={17}
            aria-describedby={help} aria-invalid={draft !== '' && number === null}
            value={draft} disabled={note === null || busy !== null}
            onChange={event => setEditor({ epoch: readEpoch, value: event.currentTarget.value })} />
        </div>
        {draft !== '' && number === null && <p className="muted">请填写 0 到 9007199254740991 之间的整数。</p>}
        <div className="actions">
          <button type="submit" className="button" disabled={note === null || number === null || busy !== null}>
            保存手记
          </button>
          <button type="button" className="button secondary" disabled={note?.battery == null || busy !== null}
            onClick={() => { if (canWrite()) void operate({ kind: 'write', battery: null }) }}>清除手记</button>
          <button type="button" className="button secondary" disabled={!healthy || busy !== null}
            onClick={() => { if (healthy && currentEpoch() === readEpoch) void operate({ kind: 'read' }) }}>
            重新读取手记
          </button>
        </div>
      </form>
      {confirmed && state.kind === 'write_failed' && <p role="alert" className="notice error">
        未能确认手记是否保存。请先重新读取，不会自动重试。
      </p>}
      {confirmed && state.kind === 'read_failed' && <p role="alert" className="notice error">暂时无法读取本机手记。</p>}
      {!note && busy === null && !confirmed && <p className="notice">手记已无法确认，恢复连接后请重新读取。</p>}
      {(busy !== null && healthy || confirmed && state.kind === 'ready' && state.message) &&
        <p className="notice" role="status">{busy === 'read' ? '正在读取本机手记…'
          : busy === 'write' ? '正在保存本机手记…' : state.kind === 'ready' ? state.message : ''}</p>}
    </>}
  </section>
}
