# 本机接入 Codex CLI 和 Google Antigravity 桌面端

这里接入的是 **外部 Agent 的本机 MCP 工具**，不是配置项目的 Gemini 原生 API，也不是让浏览器订阅事件。只连接 `mock` 房间，仅记录建议，不发弹幕、不送礼，也不会产生 B 站礼物支出。Codex 和 Antigravity 可以同时保存配置，但本机控制台一次只允许 **一个活跃 Agent 租约**。

**本机连接不等于本机推理。** 外部客户端若使用云端模型，提示和工具结果可能随模型请求传出本机并消耗该客户端的额度或产生费用。未明确授权前，只用合成数据做本机检查，不登录客户端也不发起模型请求。

## 1. 先启动本机控制台

用 PowerShell 7.2 或更新版本，替换 `<PROJECT>` 为实际项目目录。示例假设已用 Python 3.11 或更新版本创建 `.venv`：

```powershell
Set-Location '<PROJECT>'
& '.\.venv\Scripts\python.exe' -m pip install -e '.[server]'
$env:LIVE_AI_VIEWER_API_TOKEN = Read-Host -MaskInput '输入本机操作员令牌'
$env:LIVE_AI_VIEWER_AGENT_TOKEN = Read-Host -MaskInput '输入另一枚本机 Agent 令牌'
& '.\.venv\Scripts\live-ai-viewer.exe' ui --host 127.0.0.1 --port 8765
```

生成两枚不同的本机随机令牌，见[本地控制指南](local-control.md)。`ui` 已提供 API；不使用 UI 时可换成 `serve-api`，不要在同一端口同时启动两者。不要转发端口或使用公网代理。保持控制台运行，从独立、干净的终端启动 Agent 客户端，不要在控制台终端启动它们。

Windows 默认把运行数据写到当前用户的 `%LOCALAPPDATA%\live-ai-viewer\data`，不用把数据库放进项目目录。若使用 `--data-dir`，只选本机固定磁盘上的当前用户私有目录，目录及已有数据文件须通过访问权限检查，只允许当前用户、SYSTEM 和内置管理员组访问。避开共享盘、U 盘、同步或公开目录；就算项目在 E 盘，也不要把共享的 E 盘目录当数据目录。若检查失败，改用合规的私有目录，不要提权或放宽权限。详见[控制台的数据目录说明](operator-ui.md)。

**Agent 进程只需继承这一枚项目凭据：`LIVE_AI_VIEWER_AGENT_TOKEN`。** 不要在其终端中设置或继承 `LIVE_AI_VIEWER_API_TOKEN`、任何 B 站 Open Live 凭据、Gemini API 密钥或项目配置中自定义的模型密钥。

## 2. Codex CLI

控制台的「接入配置」可选 Codex CLI 的 TOML 或 Antigravity 桌面端的 JSON，再复制所选模板。页面不写配置文件，且不会复制任何令牌值、邀请码或自动启用客户端。页面示例的 `command = "live-ai-viewer"` 要求客户端进程能找到程序；否则按以下示例改用已安装的绝对路径，只修改程序路径，不填令牌值。

把配置合并进项目的 `.codex/config.toml`，将 `<PROJECT>` 换成安装该虚拟环境的绝对路径。命令和参数分别传递，不拼接 shell 命令。首次只放行绑定、加入本机房间、两项只读检查和释放自己的租约：

```toml
[mcp_servers.live_ai_viewer]
command = "<PROJECT>/.venv/Scripts/live-ai-viewer.exe"
args = ["serve-mcp", "--api-origin", "http://127.0.0.1:8765"]
env_vars = ["LIVE_AI_VIEWER_AGENT_TOKEN"]
enabled_tools = ["bind_agent_session", "join_room", "get_live_context", "get_safety_status", "unbind_agent_session"]
```

在按上面隔离好的终端设置 `LIVE_AI_VIEWER_AGENT_TOKEN` 后再启动 Codex。`env_vars` 只保存要转发的变量名。`codex mcp list` 查看本机配置，打开 Codex 后可用 `/mcp` 看工具是否已连接。若只从源码运行，可把程序换成本机虚拟环境的 Python 可执行文件，并在参数数组的 `serve-mcp` 前添加 `"-m", "live_ai_viewer.cli"`；该 Python 环境仍须能导入项目。

## 3. Google Antigravity 桌面端（反重力）

打开 **Antigravity App** 的本机项目，不是远程 Agent、IDE 扩展、`agy` 命令行或旧版 Gemini CLI。进入 **Customizations → Installed → MCP Servers**；栏标题的 **Copy Config File Path** 可确认当前版本使用的配置路径。已有全局设置不用改，优先将以下条目合并到已信任的本机工作区 `.agents/mcp_config.json`；受限模式会阻止工作区 MCP。仅信任自己确认过的工作区。

```json
{
  "mcpServers": {
    "live_ai_viewer": {
      "command": "<PROJECT>/.venv/Scripts/live-ai-viewer.exe",
      "args": ["serve-mcp", "--api-origin", "http://127.0.0.1:8765"],
      "enabledTools": ["bind_agent_session", "join_room", "get_live_context", "get_safety_status", "unbind_agent_session"]
    }
  }
}
```

这个配置不含 `env` 字段，也没有令牌值或变量展开语法。完全退出已运行的桌面 App，再在仅持有 **Agent 令牌** 的干净 PowerShell 中启动新进程。[`Start-Process`](https://learn.microsoft.com/powershell/module/microsoft.powershell.management/start-process) 默认把当前进程的环境传给新进程；这是传给桌面 App 的步骤，桌面到 MCP 子进程还须另验：

```powershell
# 仅从本 PowerShell 进程清除常用凭据，不修改系统或用户环境设置。
$excluded = @(
  'LIVE_AI_VIEWER_API_TOKEN', 'LIVE_AI_VIEWER_LLM_API_KEY',
  'BILIBILI_ACCESS_KEY_ID', 'BILIBILI_ACCESS_KEY_SECRET',
  'BILIBILI_APP_ID', 'BILIBILI_ROOM_OWNER_AUTH_CODE',
  'GEMINI_API_KEY', 'GOOGLE_API_KEY'
)
foreach ($name in $excluded) {
  Remove-Item "Env:$name" -ErrorAction SilentlyContinue
}
$env:LIVE_AI_VIEWER_AGENT_TOKEN = Read-Host -MaskInput '输入本机 Agent 令牌'
Start-Process -FilePath '<ANTIGRAVITY_APP_EXE>'
Remove-Item Env:LIVE_AI_VIEWER_AGENT_TOKEN
```

如果另有自定义模型密钥变量，也须先从这个进程移除。将 `<ANTIGRAVITY_APP_EXE>` 换成实际安装的桌面程序路径。回到 MCP Servers 检查状态及工具，必要时重启当前 MCP 条目。**目前尚未在 Windows 桌面端实测令牌是否继续传给 stdio 子进程。** 如果桌面未传递变量，先保留断开状态；不要把令牌填成 JSON 明文，也不要假定普通桌面配置会展开 `${VAR}`。需要显式配置时，Google 另有[本地插件凭证变量](https://antigravity.google/docs/build-plugins/#mcp-servers)方式；那是独立的桌面配置，不是这个工作区 JSON 的功能。

## 4. 验证接入和权限

- 首先只确认工具发现，**不使用真实直播数据或发出模型提示**。MCP 客户端接本机 `serve-mcp` 的标准输入输出；浏览器设置页同源、带操作员授权的 `/v1/events` SSE 是另一条线路，不能填作 Agent 的 MCP URL。
- 如需验收租约，仅用 `mock` 数据和临时凭据；通过可信本机工具交接一次性邀请，绑定后只加入操作员授权的房间。先查 `get_safety_status` 查看 `proposal_only`。切换客户端前释放旧租约或由操作员解除绑定，再签发新邀请。不要把操作员令牌、Agent 令牌、邀请码或租约贴进云端聊天、命令行参数、截图、日志或仓库。
- **已验证**：Codex CLI `0.172.0-alpha.2` 在隔离 Linux 环境用 `mcp add/list` 注册，真实 App Server 经 stdio 发现 15 个工具；启用上述 `enabled_tools` 后恰好显示 5 个。未执行模型请求；实际 Codex 工具调用被该环境的线程沙箱启动条件挡住。单独用 MCP Python SDK `1.29.0` 对真实本机 stdio 与 mock API 验证了邀请、绑定和进房，跨房及撤销后访问均被拒绝。**未验证**：Antigravity App 原生连接、Windows 桌面继承和现场真实 Agent 推理。

### 如果工具出现但无法使用

- `codex mcp list` 只检查配置是否被读取：已用面板导出的原样 TOML 验证受信的临时项目可读取该条目。另在一个空的临时 Codex 配置目录中，实际 App Server 的 stdio 工具发现恰好返回上述五项；不传 Agent 环境变量时，条目仍能列出，但握手失败，一个工具也未发现。这个无会话检查不验证项目层的实际工具调用；本次没有启动模型或运行 Codex 工具。Antigravity 桌面端仍未现场验证。
- 工具已发现，但调用显示 `agent_auth_rejected`：配置的本机地址拒绝了 Agent 的认证。先核对端口，再确认服务和客户端启动进程设置的是同一枚独立 Agent 令牌，而不是操作员令牌。不要把令牌贴进配置、聊天或日志。
- 调用显示 `agent_rpc_not_found`：配置的本机地址没有提供代理 RPC 入口。核对端口和预期服务是否启用代理接入；这不证明回应该端口的是本项目。
- `lease_invalid` 仍指当前会话租约不可用，不是上述 HTTP 认证失败。其他连接或响应故障仍可能只显示 `operation_failed`。客户端工具发现、本机服务的 Agent 认证、有效房间租约是三件事。

参考：[Codex MCP](https://developers.openai.com/codex/mcp)、[Codex App Server](https://developers.openai.com/codex/app-server/)、[Antigravity App MCP](https://antigravity.google/docs/mcp/)、[Antigravity 工作区信任](https://antigravity.google/docs/workspace-trust/)。
