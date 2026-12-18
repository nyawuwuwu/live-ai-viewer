import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { copyText } from './clipboard'
import { integrationCopyPending, startIntegrationCopy, subscribeIntegrationCopy } from './integrationClipboard'
import { integrationConfig, type IntegrationClient } from './integrationConfig'
import { agentConnectionFacts } from './operatorEvidence'

const rpcLabels = { enabled: '已启用', disabled: '未启用', unavailable: '无法确认' } as const
const leaseLabels = { bound: '已绑定', unbound: '无绑定', unavailable: '无法确认' } as const
const roomLabels = { joined: '已加入模拟房间', not_joined: '未加入模拟房间', unavailable: '无法确认' } as const

export default function Integrations({ status, healthy }: { status: unknown; healthy: boolean }) {
  const facts = agentConnectionFacts(status, healthy)
  const [client, setClient] = useState<IntegrationClient>('codex')
  const template = integrationConfig(client, window.location.origin)
  const format = client === 'codex' ? 'TOML' : 'JSON'
  const block = useRef<HTMLTextAreaElement>(null)
  const [feedback, setFeedback] = useState('')
  const copyAttempt = useRef(0)
  const copying = useSyncExternalStore(subscribeIntegrationCopy, integrationCopyPending)
  useEffect(() => () => { copyAttempt.current++ }, [])

  function selectClient(value: string) {
    copyAttempt.current++
    setFeedback('')
    setClient(value === 'antigravity' ? 'antigravity' : 'codex')
  }

  function copyConfiguration() {
    let attempt = 0
    let fallbackSelected = false
    const pending = startIntegrationCopy(() => {
      attempt = ++copyAttempt.current
      const target = block.current
      return copyText(template, target, () => {
        fallbackSelected = attempt === copyAttempt.current
          && target !== null && block.current === target && target.isConnected && target.value === template
        return fallbackSelected
      })
    })
    if (!pending) return
    setFeedback('')
    const manual = '未能自动复制，请选中配置后手动复制。'
    void pending.then(copied => {
      if (attempt !== copyAttempt.current) return
      setFeedback(copied
        ? `${format} 模板已复制到剪贴板，未写入任何客户端。`
        : fallbackSelected ? '未能自动复制，配置已选中，请手动复制。' : manual)
    }, () => {
      if (attempt === copyAttempt.current) setFeedback(manual)
    })
  }

  return (
    <div>
      <header className="page-heading">
        <p className="eyebrow">05 / INTEGRATIONS</p>
        <h1>接入配置</h1>
        <p className="muted">为 Codex CLI 或 Antigravity 桌面端准备本地 stdio 接入模板。代理只能访问本机获准的模拟房间。绑定是本机会话授权，不是 B站官方授权。</p>
      </header>
      {facts.rpc === 'disabled' && <p className="notice integration-warning">
        本地服务尚未启用代理接入。下方可以复制模板。先为本地服务设置独立的代理令牌并重启服务，之后才能绑定。
      </p>}
      <div className="integration-grid">
        <section className="card dashboard-section">
          <div className="section-header">
            <div><p className="eyebrow">STDIO / LOCAL ONLY</p><h2>MCP 配置</h2></div>
            <button type="button" className="button" disabled={copying} onClick={copyConfiguration}>复制 MCP 配置</button>
          </div>
          <p className="muted">复制只会把所选模板放到剪贴板，不会写入客户端。模板不包含任何令牌值或邀请码。</p>
          <dl className="grid gap-2 my-4" aria-label="本地服务状态" aria-live="polite">
            <div><dt className="inline muted">本地代理 RPC：</dt><dd className="inline">{rpcLabels[facts.rpc]}</dd></div>
            <div><dt className="inline muted">本机会话授权：</dt><dd className="inline">{leaseLabels[facts.lease]}</dd></div>
            <div><dt className="inline muted">模拟房间：</dt><dd className="inline">{roomLabels[facts.room]}</dd></div>
          </dl>
          <p className="muted">以上只反映本地服务记录的授权和加入状态，不能确认 Codex、Antigravity 或其他客户端是否在线、是否已配置成功。</p>
          <label className="field">
            <span>客户端模板</span>
            <select value={client} onChange={event => selectClient(event.currentTarget.value)}>
              <option value="codex">Codex CLI · TOML</option>
              <option value="antigravity">Antigravity 桌面端 · JSON</option>
            </select>
          </label>
          <p className="muted">
            {client === 'codex'
              ? '将 TOML 合并到受信项目的 .codex/config.toml。env_vars 只列本机变量名，不写变量值。'
              : '将 JSON 条目合并到受信工作区的 .agents/mcp_config.json。桌面端是否把令牌传给 stdio 子进程仍需实测；若未传递，请保持断开。'}
          </p>
          <p className="muted">如果客户端找不到 live-ai-viewer，请把 command 换成本机已安装的可执行文件绝对路径。</p>
          <textarea aria-label={`MCP 配置 ${format}`} className="config-code" readOnly ref={block} value={template} rows={15} spellCheck={false} />
          {copying
            ? <p className="notice" role="status">有一次模板复制尚未结束。请等待，或手动选中所需配置复制。</p>
            : feedback && <p className="notice" role="status">{feedback}</p>}
        </section>
        <section className="card dashboard-section guide-card">
          <p className="eyebrow">CONNECT IN THREE STEPS</p>
          <h2>安全接入</h2>
          <ol className="steps">
            <li><strong>启动本地服务</strong><span>保持本机控制台运行；不使用公开地址。</span></li>
            <li><strong>单独启动本机客户端</strong><span>只在独立、干净的本机启动进程中设置 LIVE_AI_VIEWER_AGENT_TOKEN，再启动客户端。不要从控制台终端启动，也不要让客户端继承操作员或模型密钥。</span></li>
            <li><strong>在概览生成一次性邀请</strong><span>把邀请码交给对应代理完成绑定。代理不能改设置、发消息或送礼。</span></li>
          </ol>
          <p className="notice">不要把任何令牌或邀请码写进配置文件。本机接入不代表本机推理。</p>
        </section>
      </div>
    </div>
  )
}
