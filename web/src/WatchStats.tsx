import { useEffect, useState } from 'react'
import type { OperatorApi } from './api'
import { copyText } from './clipboard'

const delivery = { submitted:'已提交', local:'仅本地', limited:'限频或超长', blocked:'已拦截', unknown:'结果未知', pending:'待确认' }
type Delivery = keyof typeof delivery
const states = Object.keys(delivery) as Delivery[]
const sources: Record<string,string> = {page:'后台网页',share:'共享标签页'}
type Stats = {
  active:boolean, source:string, status:string, room:string, duration_sec:number, version:number
  last_diff:number|null, line_count:number, speech_count:number, session_batteries:number
  reply_counts: Record<Delivery|'total',number>
  runner:{kind:string,phase:string}, agent_age:number|null
  replies:{time:string,text:string,delivery:Delivery}[]
  outputs:{day:string, used:number, daily:number, once:number, chat:boolean, gift:boolean, budget_unavailable?:boolean,
    whitelist:string[], gift_history:{time:string,name:string,quantity:number,total:number,delivery:Delivery}[]}
}
function formatYuan(batteries: number) {
  return `${(Math.max(0, Math.trunc(batteries)) / 10).toFixed(1)}元`
}

function duration(seconds:number) {
  return [Math.floor(seconds/3600), Math.floor(seconds/60)%60, seconds%60]
    .map(value => String(value).padStart(2,'0')).join(':')
}

// Export only locally defined labels and counters. Even a short reply may contain account details.
function summary(s: Stats) {
  return [
    '陪看复盘 · ' + duration(s.duration_sec),
    '内容更新 ' + s.version + ' 次，语音转写 ' + s.speech_count + ' 条',
    '回复 ' + s.reply_counts.total + ' 条 · ' + states.map(k => delivery[k]+' '+s.reply_counts[k]).join(' / '),
    '本场占用 ' + s.session_batteries + ' 电池（含待核对）',
    s.outputs.budget_unavailable ? '当日电池账本暂不可用' : '当日已用 ' + s.outputs.used + ' / ' + s.outputs.daily + ' 电池',
  ].join('\n')
}

export default function WatchStats({api}:{api:OperatorApi}) {
  const [stats,setStats] = useState<Stats>()
  const [failed,setFailed] = useState(false)
  const [notice,setNotice] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    let timer = 0
    async function poll() {
      try {
        const next = await api.get<Stats>('/v1/watch/stats',controller.signal)
        if (!controller.signal.aborted) {setStats(next);setFailed(false)}
      } catch { if (!controller.signal.aborted) setFailed(true) }
      if (!controller.signal.aborted) timer = window.setTimeout(poll, 4000)
    }
    void poll()
    return () => {controller.abort();window.clearTimeout(timer)}
  }, [api])
  const out = stats?.outputs
  const hasSession = stats && (stats.active || stats.status === 'ended')
  return <article className="card">
    <header className="section-header">
      <h2>{stats?.status === 'ended' ? '最近一场' : '本场陪看'}统计与复盘</h2>
      <span className="tag">{stats?.active ? '观看中' : hasSession ? '已结束' : '未观看'}</span>
    </header>
    {failed && <p className="notice error" role="alert">统计暂时无法更新，正在重试。</p>}
    {!hasSession && <p className="muted">开始直播陪看后显示本场数据。试聊不会计入统计。</p>}
    {stats && out && <>
      {hasSession && <div className="metric-grid">
        <div><small>输入源与房间</small><strong>{sources[stats.source]} {stats.room}</strong></div>
        <div><small>观看时长</small><strong>{duration(stats.duration_sec)}</strong></div>
        <div><small>内容更新 / 最近帧差</small><strong>{stats.version} 次 / {stats.last_diff ?? '—'}</strong></div>
        <div><small>语音转写 / 近期弹幕</small><strong>{stats.speech_count} / {stats.line_count} 条</strong></div>
      </div>}
      {out.budget_unavailable ? <p role="alert">电池账本暂不可用，本场占用 {stats.session_batteries} 电池。</p> : <div className="budget-line">
        <strong>今日已用 {formatYuan(out.used)} / {formatYuan(out.daily)}（{out.used}/{out.daily} 电池）</strong>
        <progress aria-label="今日电池使用进度" max={Math.max(1,out.daily)} value={out.used} />
        <span>剩余 {formatYuan(Math.max(0,out.daily-out.used))} · 本场占用 {formatYuan(stats.session_batteries)}</span>
      </div>}
      <p className="muted">含待核对金额，按北京时间 0 点重置。已提交表示已操作网页，到账结果以平台为准。</p>
      {hasSession && <>
        <div className="actions">
          <strong>回复 {stats.reply_counts.total} 条</strong>
          {states.filter(k => stats.reply_counts[k] > 0).map(k => (
            <span key={k} className="tag">{delivery[k]} {stats.reply_counts[k]}</span>
          ))}
        </div>
        <div className="tools-pair">
          <div><h3>最近回复</h3>
            {!stats.replies.length && <p className="muted">暂无回复</p>}
            <ul className="tools-log">{stats.replies.slice().reverse().map((r,i) =>
              <li key={i}><small>{r.time} · {delivery[r.delivery]}</small><p>{r.text}</p></li>)}</ul>
          </div>
          <div><h3>最近送礼</h3>
            {!out.gift_history.length && <p className="muted">暂无送礼记录</p>}
            <ul className="tools-log">{out.gift_history.slice().reverse().map((g,i) =>
              <li key={i}><small>{g.time} · {delivery[g.delivery]}</small><p>{g.name} × {g.quantity} · {g.total} 电池</p></li>)}</ul>
          </div>
        </div>
        <div className="actions">
          <button type="button" className="button secondary compact" onClick={async () => {
            setNotice(await copyText(summary(stats), null) ? '已复制统计数字，已省略房号和原文。' : '请允许浏览器访问剪贴板。')
          }}>复制本场复盘摘要</button>
          <small role="status">{notice}</small>
        </div>
      </>}
    </>}
  </article>
}
