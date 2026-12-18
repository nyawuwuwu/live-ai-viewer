export type IntegrationClient = 'codex' | 'antigravity'

const DEFAULT_ORIGIN = 'http://127.0.0.1:8765'
const LOOPBACK = /^http:\/\/(127\.0\.0\.1|\[::1\])(?::([1-9][0-9]{0,4}))?\/?$/
const COMMAND = 'live-ai-viewer'
const ENTRY = 'live_ai_viewer'
const INITIAL_TOOLS = [
  'bind_agent_session',
  'join_room',
  'get_live_context',
  'get_safety_status',
  'unbind_agent_session',
]

function numericLoopbackOrigin(origin: string): string {
  const match = LOOPBACK.exec(origin)
  if (match?.[0] !== origin) return DEFAULT_ORIGIN
  const [, host, port = '80'] = match
  return Number(port) <= 65535 ? `http://${host}:${port}` : DEFAULT_ORIGIN
}

export function integrationConfig(client: IntegrationClient, origin: string): string {
  const args = ['serve-mcp', '--api-origin', numericLoopbackOrigin(origin)]
  if (client === 'antigravity') {
    return JSON.stringify({
      mcpServers: {
        [ENTRY]: { command: COMMAND, args, enabledTools: INITIAL_TOOLS },
      },
    }, null, 2)
  }
  return [
    `[mcp_servers.${ENTRY}]`,
    `command = ${JSON.stringify(COMMAND)}`,
    `args = ${JSON.stringify(args)}`,
    'env_vars = ["LIVE_AI_VIEWER_AGENT_TOKEN"]',
    `enabled_tools = ${JSON.stringify(INITIAL_TOOLS)}`,
    '',
  ].join('\n')
}
