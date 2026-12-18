import { useCallback, useEffect, useId, useRef, useState, type FormEvent } from 'react'
import type { OperatorApi } from './api'
import { parseManualBatteryInput, readManualBatteryNote, type ManualBatteryNote } from './mockManualBatteryValues'

const PATH = '/v1/mock-mao-lab/manual-battery-note'
type Operation = { kind: 'read' } | { kind: 'write', battery: number | null }

export default function MockManualBatteryNote({ api }: { api: OperatorApi }) {
  const title = useId()
  const input = useId()
  const help = useId()
  const [note, setNote] = useState<ManualBatteryNote | null>(null)
  const [draft, setDraft] = useState('')
  const [operation, setOperation] = useState<Operation | null>(null)
  const [message, setMessage] = useState('')
  const [fault, setFault] = useState('')
  const active = useRef<AbortController | null>(null)

  const operate = useCallback(async (next: Operation) => {
    if (active.current) return
    const controller = new AbortController()
    active.current = controller
    setOperation(next)
    setMessage('')
    setFault('')
    try {
      const result = next.kind === 'read'
        ? await api.get<unknown>(PATH, controller.signal)
        : await api.put<unknown>(PATH, { battery: next.battery }, controller.signal)
      if (controller.signal.aborted || active.current !== controller) return
      const current = readManualBatteryNote(result)
      if (next.kind === 'write' && current.battery !== next.battery) {
        throw new Error('unexpected_manual_battery_note')
      }
      setNote(current)
      setDraft(current.battery === null ? '' : String(current.battery))
      if (next.kind === 'write') setMessage(current.battery === null ? '已清除手记。' : '已保存本机手记。')
    } catch {
      if (controller.signal.aborted || active.current !== controller) return
      setNote(null)
      setFault(next.kind === 'write'
        ? '未能确认手记是否保存。请先重新读取，不会自动重试。'
        : '暂时无法读取本机手记。')
    } finally {
      if (active.current === controller) {
        active.current = null
        setOperation(null)
      }
    }
  }, [api])

  useEffect(() => {
    setNote(null)
    setDraft('')
    setOperation(null)
    setMessage('')
    setFault('')
    void operate({ kind: 'read' })
    const cancel = () => {
      active.current?.abort()
      active.current = null
    }
    const hide = () => {
      cancel()
      setNote(null)
      setDraft('')
      setOperation(null)
      setMessage('')
      setFault('')
    }
    window.addEventListener('pagehide', hide)
    return () => {
      window.removeEventListener('pagehide', hide)
      cancel()
    }
  }, [operate])

  const valid = parseManualBatteryInput(draft)
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!note || valid === null || active.current) return
    void operate({ kind: 'write', battery: valid })
  }

  return <section className="card grid gap-2" aria-labelledby={title}>
    <h2 id={title}>电池手记（本人手动）</h2>
    <p><strong>哔哩哔哩官方电池余额：未接入</strong></p>
    <p className="muted" id={help}>
      不是实时余额，不关联账号，不参与人民币预算、报价、发送或扣款。仅保留在本地演练进程中，刷新或退出后重新授权可见，重启服务即清空。
    </p>
    <dl>
      <dt>手工记录</dt>
      <dd>{note === null ? (fault ? '暂不可读取' : '正在读取') : note.battery === null ? '未填写（不是 0）' : `${note.battery} 电池`}</dd>
      {note?.recorded_at && <>
        <dt>本机记录时间（保存时生成）</dt>
        <dd><time dateTime={note.recorded_at}>{new Date(note.recorded_at).toLocaleString('zh-CN')}</time></dd>
      </>}
    </dl>
    <form onSubmit={submit}>
      <div className="field">
        <label htmlFor={input}>手工填写电池数</label>
        {/* Allow one extra digit so a too-long paste cannot be truncated to a valid value. */}
        <input id={input} inputMode="numeric" autoComplete="off" spellCheck={false} maxLength={17}
          aria-describedby={help} aria-invalid={draft !== '' && valid === null}
          value={draft} disabled={note === null || operation !== null}
          onChange={event => setDraft(event.currentTarget.value)} />
      </div>
      <div className="actions">
        <button type="submit" className="button"
          disabled={note === null || valid === null || operation !== null}>保存手记</button>
        <button type="button" className="button secondary"
          disabled={note?.battery == null || operation !== null}
          onClick={() => void operate({ kind: 'write', battery: null })}>清除手记</button>
        <button type="button" className="button secondary" disabled={operation !== null}
          onClick={() => void operate({ kind: 'read' })}>重新读取手记</button>
      </div>
    </form>
    {draft && valid === null && <p className="muted">请填写 0 到 9007199254740991 之间的整数。</p>}
    {fault && <p className="notice error" role="alert">{fault}</p>}
    {(operation !== null || message) && <p className="notice" role="status">
      {operation?.kind === 'read' ? '正在读取本机手记…'
        : operation?.kind === 'write' ? '正在保存本机手记…' : message}
    </p>}
  </section>
}
