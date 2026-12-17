# 本地控制与 Agent 接入

控制服务只使用 `mock` 房间。人类和 Agent 共享同一服务进程、租约、记录和暂停状态，但不能互换凭证。以下步骤不连接直播间，不会发送弹幕或送礼。不要把端口转发到局域网或公网，不要配置反向代理。

1. 安装 `python -m pip install -e ".[server]"`。在本机用密码管理器或标准库 `secrets.token_urlsafe(32)` 生成两个不同的随机令牌。不要把它们贴进聊天、命令行参数、截图或仓库。在启动服务的进程环境配置 `LIVE_AI_VIEWER_API_TOKEN`（操作者）与 `LIVE_AI_VIEWER_AGENT_TOKEN`（仅 Agent RPC）。服务不自动读取仓库里的 `.env.example`；它只是变量名示例。若不需要 Agent，则不配置第二个变量。
2. 运行 `live-ai-viewer serve-api --host 127.0.0.1 --port 8765 --data-dir data`。默认只记录建议。API 的规则修改是当前进程内的修改；持久配置用受控本地 YAML。审计、记忆使用本机 SQLite；不要共享数据库文件。
3. 操作者向 `http://127.0.0.1:8765/v1/status` 发送带 `Authorization: Bearer <操作者令牌>` 的 GET，用同一来源和令牌访问其余管理端点。不要在 URL 中传令牌。使用能设置请求头的本地客户端；浏览器的原生 EventSource 不支持传这个请求头。事件接口每次发送一条有界的状态快照，随后关闭。
4. 在 MCP 客户端中创建 stdio 服务：程序 `live-ai-viewer`，参数 `serve-mcp --api-origin http://127.0.0.1:8765`。只提供 Agent RPC 令牌，**不要让 MCP/模型进程继承操作者令牌**。传入程序名和参数数组，而不是拼接 shell 字符串。Agent 只有固定的 15 个工具，没有执行命令、添加主机、更改预算、解除暂停或实发的工具。
5. 操作者向 `POST /v1/agent/invite`（空请求体）索取一次性邀请，并通过本地可信交接给选定 Agent。Agent 先 `bind_agent_session(invite_token, session_id)`，再用返回的租约令牌 `join_room(session_token, "demo_room")`。邀请、租约都不是操作者令牌，不应写进日志、模型记忆或公开的聊天记录。等待事件的调用最多 40 秒；空结果表示本轮无新事件，不应补写“刚刚看见了什么”。
6. 操作者可用 `POST /v1/agent/steer` 提交 JSON `{"text":"请关注刚刚的问题"}`。Agent 等待会被唤醒。撤销使用 `DELETE /v1/agent/binding`，会使旧的邀请或租约失效，包括正在等待的请求。需要新 Agent 时重新签发邀请。临时暂停用 `POST /v1/safety/pause`；仅操作者能 `POST /v1/safety/resume`。
7. 通过 `GET /v1/safety/unknown` 查看最近未确认的审计记录。这不是补发入口；**不因 UNKNOWN_TIMEOUT 自动重试**。选用本地通知监听器时，只允许配置为字面回环地址的固定 HTTP 路径，如 `http://127.0.0.1:7654/change`。推送只包括变更类别；不含房间文字、账号、令牌、礼物详情或私密笔记。

完整 Agent 用法见 [项目 Skill](../skills/live-ai-viewer/SKILL.md)。这里的服务尚不接真房间；授权 B 站事件验证与真模型质量验收是独立工作。

可选：启动时加 `--events path/to/synthetic.jsonl`，仅一次性加载该 mock 房间的本地有界 JSONL，让服务启动后可查最后状态和最近的合成事件。该选项不模拟实时到达时间，也不连接直播间。夹具文件限 8 MiB、每行 256 KiB（包括 JSON/base64）、最多 10,000 行；服务内部支持的较大媒体不一定能从单行夹具预载。文件若以“下播”结束，显示为下播且清空历史媒体，属于预期。
