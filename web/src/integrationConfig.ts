export const AGENT_PLACEHOLDER = '<在本地替换为你的代理令牌>'
const DEFAULT_ORIGIN = 'http://127.0.0.1:8765'

export function integrationConfig(origin: string): string {
  let localOrigin = DEFAULT_ORIGIN
  try {
    const candidate = new URL(origin)
    if (candidate.protocol === 'http:' && ['127.0.0.1', '[::1]'].includes(candidate.hostname)
        && !candidate.username && !candidate.password && !candidate.search && !candidate.hash
        && candidate.pathname === '/') {
      localOrigin = `http://${candidate.hostname}:${candidate.port || "80"}`
    }
  } catch { /* keep the explicit local default */ }

  return JSON.stringify({
    mcpServers: {
      'live-ai-viewer': {
        command: 'live-ai-viewer',
        args: ['serve-mcp', '--api-origin', localOrigin],
        env: {
          LIVE_AI_VIEWER_AGENT_TOKEN: AGENT_PLACEHOLDER,
        },
      },
    },
  }, null, 2)
}
