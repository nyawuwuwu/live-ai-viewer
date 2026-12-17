import { useRef, useState } from 'react'
import { copyText } from './clipboard'
import { integrationConfig } from './integrationConfig'

export default function Integrations({ enabled }: { enabled?: boolean }) {
  const template = integrationConfig(window.location.origin)
  const block = useRef<HTMLTextAreaElement>(null)
  const [feedback, setFeedback] = useState('')

  function copyConfiguration() {
    void copyText(template, block.current).then(copied => {
      setFeedback(copied ? 'MCP 配置已复制，里面只有代理令牌占位符。' : '未能自动复制，配置已选中，请手动复制。')
    })
  }

  return (
    <div>
      <header className="page-heading">
        <p className="eyebrow">05 / INTEGRATIONS</p>
        <h1>接入配置</h1>
        <p className="muted">为 Antigravity 或其他 MCP 客户端配置本地 stdio 代理。代理只能访问当前获准的模拟房间。</p>
      </header>
      {enabled === false && <p className="notice integration-warning">
        本地服务尚未启用代理接入。下方可以复制配置草稿；设置独立代理令牌并重启服务后才能绑定。
      </p>}
      <div className="integration-grid">
        <section className="card dashboard-section">
          <div className="section-header">
            <div><p className="eyebrow">STDIO / LOCAL ONLY</p><h2>MCP 配置</h2></div>
            <button type="button" className="button" onClick={copyConfiguration}>复制 MCP 配置</button>
          </div>
          <p className="muted">配置里的代理令牌是占位符，不包含本页操作员令牌或任何邀请码。</p>
          <textarea aria-label="MCP 配置 JSON" className="config-code" readOnly ref={block} value={template} rows={15} spellCheck={false} />
          {feedback && <p className="notice" role="status">{feedback}</p>}
        </section>
        <section className="card dashboard-section guide-card">
          <p className="eyebrow">CONNECT IN THREE STEPS</p>
          <h2>安全接入</h2>
          <ol className="steps">
            <li><strong>启动本地服务</strong><span>保持本机控制台运行；不使用公开地址。</span></li>
            <li><strong>在客户端填入代理令牌</strong><span>复制配置并在本地替换占位符。代理令牌与操作员令牌不同。</span></li>
            <li><strong>在概览生成一次性邀请</strong><span>把邀请码交给对应代理完成绑定。代理不能改设置、发消息或送礼。</span></li>
          </ol>
          <p className="notice">不需要把操作员令牌放进 MCP 配置，也不要把邀请码写进配置文件。</p>
        </section>
      </div>
    </div>
  )
}
