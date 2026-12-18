import { useId } from 'react'
import type { AutoChatCount, AutoChatPhase } from './mockMaoAutoChat'
import type { useMockMaoAutoChat } from './useMockMaoAutoChat'

const phases: Record<AutoChatPhase, string> = {
  ready: '尚未启动本机自动演练。',
  running: '服务端正在运行本机自动演练。',
  completed: '本机自动演练已结束。',
  stopped: '本机自动演练已停止。停止前确认的结果不会撤销。',
  unknown: '本机自动演练结果未知。不会重试。',
  failed: '本机自动演练未成功。不会重试。',
}

const labels: Record<AutoChatCount, string> = {
  ordinary_events: '普通合成弹幕',
  ordinary_model_calls: '普通弹幕触发的 FakeLLM 调用',
  model_calls: 'FakeLLM 调用',
  idle_mentions: '没有新弹幕时唤醒的点名',
  silences: '保持沉默',
  confirmed: '本次自动演练已确认的模拟回执',
  rate_limited: '被共享发送间隔拦截',
}

export default function MockMaoAutoChatControls({ auto, manualBusy }: {
  auto: ReturnType<typeof useMockMaoAutoChat>, manualBusy: boolean
}) {
  const id = useId()
  return <section className="grid gap-2" aria-labelledby={id}>
    <h3 id={id}>自动模拟监听</h3>
    <p className="muted">使用固定的本机合成观察、触发与 FakeLLM，不连接真实模型、直播间或钱包。</p>
    <p className="muted">15 秒决策冷却和 30 秒点名有效期使用服务端虚拟时钟，不用实际等待。模拟弹幕仍共用独立的 60 秒发送间隔，不随虚拟时钟加速。</p>
    {auto.pending && <p className="notice" role="status">{auto.pending === 'start'
      ? '正在等待本机自动演练回报；尚未收到最终状态。' : '等待服务端确认停止。'}</p>}
    {auto.reading && <p className="notice" role="status">正在读取监听状态。</p>}
    {auto.fault && <p className="notice error" role="alert">{auto.fault}</p>}
    {auto.state && <>
      <p role="status">{phases[auto.state.phase]}</p>
      {auto.state.phase !== 'ready' && <dl className="grid gap-2 sm:grid-cols-2">
        {(Object.keys(labels) as AutoChatCount[]).map(key => <div key={key}>
          <dt className="muted">{labels[key]}</dt><dd>{auto.state?.counts[key]}</dd>
        </div>)}
      </dl>}
      {auto.state.counts.confirmed > 0 && <p className="muted">下方是共享通道最新回执，也可手动读取；它不一定来自本次演练。</p>}
    </>}
    <div className="actions">
      {auto.canStart && <button type="button" className="button" disabled={manualBusy}
        onClick={() => void auto.run('start')}>开始自动模拟监听</button>}
      {auto.canStop && <button type="button" className="button secondary"
        onClick={() => void auto.run('stop')}>停止自动模拟监听</button>}
      <button type="button" className="button secondary" disabled={auto.reading || auto.pending === 'stop'}
        onClick={() => void auto.read()}>读取监听状态</button>
    </div>
  </section>
}
