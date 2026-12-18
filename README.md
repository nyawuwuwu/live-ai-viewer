# live-ai-viewer

**live-ai-viewer** 是一个面向个人桌面的 **直播 AI 观众陪看工作台** 与 **离线优先（Offline-First）AI 观众评估框架**。

它的设计目标不是一个机械复读的“客服机器人”，而是一个**有独立人设、能看画面、能读弹幕、能听懂主播说话与唱歌、并自主决定是否发言与送礼的普通直播间观众**。工作台默认将实发动作（发弹幕、送礼）全部关闭，既支持复用你本机已登录的 **Codex CLI** 或 **Google Antigravity CLI (`agy`)**，也支持直接填写 **自定义大模型 API**（DeepSeek、Gemini、OpenAI、Claude 或本机 Ollama 等）驱动陪看；所有状态、账本和会话默认隔离在本机运行。

> 快速上手请参见 [启动说明](启动说明.md)，最新本机功能与验收边界请参见 [交接报告](交接报告.md)。

---

## 目录

- [核心特性](#核心特性)
- [系统架构与数据流](#系统架构与数据流)
- [Windows 工作台快速开始](#windows-工作台快速开始)
- [试聊、复盘与外部接入](#试聊复盘与外部接入)
- [模型、采样与听声设置详解](#模型采样与听声设置详解)
- [安全边界与交互风控](#安全边界与交互风控)
- [项目目录结构](#项目目录结构)
- [离线回放、控制平面与开发测试](#离线回放控制平面与开发测试)
- [扩展文档索引](#扩展文档索引)
- [隐私说明与开源协议](#隐私说明与开源协议)

---

## 核心特性

### 1. 三种直播输入源与真实 B 站 2026 DOM 适配
- **后台看直播（推荐）**：在独立无头 Microsoft Edge 实例中静音观看指定 B 站直播间，约每 3 秒截取仅包含 `<video>` 区域的预览图、解析富文本弹幕（识别房管/主播/舰长、`[SC]`、`[礼物]`、`[上舰]` 与短房号），并通过 WebAudio `MediaElementAudioSourceNode` 零增益节点在**本机扬声器完全不出声**的前提下采集 16kHz 单声道 PCM 音频；推流/播放器卡顿时自动刷新恢复。仅在点击「登录 B 站」时才临时弹出可见窗口。
- **共享标签页**：通过浏览器标签页采集共享实时画面（可选共享标签页声音）。如果同时填写了 B 站数字房间号或链接，工作台会在后台额外挂载轻量 `writer` 模式 Edge 控件，使共享模式同样支持读取网页弹幕、实发弹幕与送礼物；不填房号则仅本地展示 AI 回复。
- **官方弹幕（Open Live）**：通过 B 站开放平台应用凭据与只读主播授权码接入官方文字弹幕/礼物事件流（仅本地回复，不向外部暴露应用凭据）。
- **实发与自检增强**：自动适配 B 站新版图标式发送按钮（`.send-btn-wrapper`）、房间最大弹幕字数上限（`chatMaxLength`）、新版 `.gift-item.normal.buy` 礼物面板、`singleOnly` 限单件礼物、盲盒/充值/背包过滤、游客态检测与验证码提示、工作台自回声过滤、以及礼物白名单/重扫/送礼历史记录与页面顶部一键运行体检条。

### 2. 三种陪看大脑与会话连续复用
- **首页精简启动**：工作台右上角「让她一起看」提供三种启动方式切换：**Codex CLI**、**反重力 CLI (`agy`)**、**自定义 API**，选定后一键授权并启动（一次只运行一个）。
- **Codex CLI & 反重力 CLI 自选模型与思考深度**：在「模型与感知」中可分别配置 `codex_model` / `codex_effort` 与 `agy_model` / `agy_effort`（支持自动探测 `agy models` 可用列表及手动输入自定义模型名），启动时自动同步 `陪看助手/` 下的 MCP 配置，无需手动修改绝对路径。
- **自定义直连 LLM API (`kind="api"`)**：不依赖本地 CLI，由后端异步循环直连大模型：
  - 支持三种协议：**OpenAI 兼容**（DeepSeek V3、硅基流动、OpenAI、本机 Ollama 等 `/chat/completions`）、**Gemini 原生**（`generateContent`）与 **Anthropic Claude**（`/v1/messages`），内置一键预设与「测试对话 API」按钮；
  - 支持**看图开关 (`llm_api_vision`)**：纯文本模型（如 `deepseek-chat`）关闭看图时不附带截图且不会因纯画面变化唤醒；多模态模型开启看图后随增量帧自动附带当前截图；
  - 执行完全相同的 `Watch.agent()` 冷却、字数、礼物白名单与 SQLite 电池账本闸门。
- **按直播范围自动复用会话 & 无休眠挂机**：在 `.runtime/data/watch-sessions.json` 与 `.runtime/data/watch-api-sessions.json` 中按 `room:<房号>` 或 `share` 持久化保存会话与滚动上下文，支持随时点击「新开会话」重置；**已取消 20 轮上限和 75 秒界面失活自动停播**，最小化或后台切标签页也会持续陪看直到手动停止、暂停或下播。
- **可选实时 CLI 观察窗口**：默认隐藏后台 CLI 进程；取消勾选「后台隐藏 CLI 窗口」后会在 Windows 弹出带时间戳的 UTF-8 实时输出窗。

### 3. 智能感知、Token 节流与自定义人设库
- **帧差自适应发图**：工作台本地预览约每 3 秒刷新；发给 AI 的图片在前端通过 16×16 RGB 缩略图计算像素差（`thumb_diff`），变化大时默认 **5 秒**推送一帧，变化小时自动放慢至 **30 秒**；纯弹幕或语音唤醒不会重发旧图。
- **增量下发与人设热同步**：首次读取（`after=0`）或人设/留言修改时下发完整 `persona` 和 `note`；后续只传**新增弹幕**和**新增语音转写**（`lines` / `speech`）。在「人设工作室」保存或切换人设后**即时热同步**到正在陪看的会话，无需重启。
- **多套自定义人设库**：在「人设工作室」除了 3 套内置风格预设，还可填写标签并将任意编写好的人设**存为自定义人设 / 更新 / 另存 / 删除**（最多 32 套，私有存盘于 `.runtime/data/watch-persona-presets.json`），方便针对不同主播/直播类型一键「切换生效」。
- **长轮询聚合节流与 `agy` 安全单帧看图**：`wait ≥ 10` 长轮询会合并 5–10 秒内的碎片更新；针对 `agy` 原子写入单张 `陪看助手/.live-frame.jpg`（停播或撤销时删除），配合 `.runtime/data/agy-companion-settings.json` 精细权限规则仅允许读取该帧图。

### 4. 多协议听声与预留本地 ASR 接口
- **独立听声 API（推荐）**：过滤静音 RMS 阈值后，按设定语音频率（默认 6 秒）将音频切片送往外部接口转写为文字并写入 `speech` 字段，支持 4 种协议：
  - OpenAI 兼容转写（`/audio/transcriptions`，适配 Whisper、SenseVoice 等）；
  - OpenAI 兼容音频对话（`/chat/completions` `input_audio`）；
  - Gemini 原生音频（`generateContent` `inline_data`，可区分说话、`[唱歌]` 与纯背景 BGM/静音）；
  - DeepSeek 官方语音识别（`/v1/tools/asr`，免填模型名）。
  - 本机回环地址（如 `http://127.0.0.1:8000/v1` 的本地 `faster-whisper` / `SenseVoice` HTTP 服务）支持免填 API Key；密钥仅存本机私有文件 `.runtime/data/watch-media-settings.json`。
- **预留本地听声接口 (`audio_mode="local"`)**：已在 `watch_media.py` 中预留 `LocalAudioTranscriber` 接口与注册表（`sensevoice` / `faster_whisper` / `custom`，`cuda` / `cpu` / `auto`），当前默认不内置本地权重。

---

## 系统架构与数据流

```text
  直播来源
  ├─ 后台 Edge (reader.mjs) ──▶ 视频帧/16×16帧差 + 富文本弹幕 + 静音WebAudio PCM
  ├─ 共享标签页 (share.ts)  ──▶ 共享帧/音频 (+ 可选后台 Edge writer 控件)
  └─ 官方通道 (open-live)   ──▶ 开放平台只读文字事件
          │
          ▼  (JSONL / HTTP / 本机回环 127.0.0.1:8765)
  桌面工作台后端 (watch.py / watch_media.py / watch_delivery.py / watch_sessions.py / watch_personas.py)
  ├─ 本地 UI、体检与人设库 (/v1/watch/state, /media, /preflight, /cli-models, /personas, /llm/test)
  ├─ 异步听声转写任务 (transcribe_audio / transcribe_local_audio) -> speech
  ├─ 帧差与增量门控 + 自回声抑制 + 原子单帧 陪看助手/.live-frame.jpg (给 agy)
  └─ 发言冷却、礼物白名单与 SQLite 电池预算账本 (watch-limits.sqlite)
          │
          ├──▶ 直连方式：自定义 LLM API 协程 (watch_api_runner.py + watch-api-sessions.json)
          │
          └──▶ CLI 方式：专用 stdio MCP 桥 (.deployment/watch-mcp.py -> live_companion)
               ├─ watch_live(after, wait_seconds)
               ├─ listen_live()
               ├─ reply_to_live(turn, text)
               └─ gift_to_live(turn, name, unit, quantity)   [仅 auto_gift 开启时可用]
                       │
                       ▼
               Codex CLI / Antigravity CLI (companion.py + hidden_client.py + cli_console.py)
```

---

## Windows 工作台快速开始

### 环境要求
- **操作系统**：Windows 10 / 11
- **Python**：3.11 或更高版本（项目配置的 `.venv`，含 `fastapi`、`uvicorn`、`httpx`、`mcp`、`pywin32` 等依赖）
- **Node.js**：用于运行后台无头浏览器采集脚本及构建前端
- **Microsoft Edge**：已安装的桌面版 Edge（用于独立隔离档案看播与登录）
- **AI 大脑（三选一即可）**：
  - OpenAI **Codex CLI**（`codex.exe`，已在本机完成登录）；
  - Google **Antigravity CLI**（`agy.exe`，已在本机完成登录）；
  - 或任何**自定义大模型 API**（如 DeepSeek、Gemini、OpenAI、Claude、本机 Ollama，在「模型与感知」填好后即可免 CLI 使用）。

### 启动与使用流程
1. **启动服务**：双击仓库根目录的 [启动工作台.cmd](启动工作台.cmd)（内部调用 [.deployment/start-local-viewer.py](.deployment/start-local-viewer.py)，启动时自动同步 MCP 配置）。工作台仅监听 `127.0.0.1:8765` 并自动生成一次性解锁链接打开默认浏览器；主窗口保留在后台，**按回车可重开页面，`Ctrl+C` 结束服务**。
2. **完成账号登录（按需）**：若直播间需登录态或准备实发弹幕/送礼，点击「**登录 B 站**」在独立 Edge 窗口扫码/验证后关闭窗口。登录态保存在 `.runtime/edge-watch`，不会暴露给 Agent。
3. **选择观看来源**：
   - 在「后台看直播」输入 B 站数字房间号或链接并点「开始观看」；
   - 或切到「共享标签页」选择浏览器标签页（推荐同时填好房间号以便联动发弹幕/送礼）。
4. **配置模型、感知与人设**：
   - 前往左侧「模型与感知」配置**主对话大模型 API**（如用自定义 API）、**Codex / 反重力 CLI 模型与思考深度**、**画面帧差采样**、**独立听声 API** 与 **AI 发言最短间隔**；
   - 前往左侧「人设工作室」选择内置预设或保存自己的多套自定义人设（保存后实时热同步）。
5. **选择启动方式并开始陪看**：确认左侧预览正常后，在右上角「让她一起看」切换选择 **Codex CLI / 反重力 CLI / 自定义 API** 并点击 **「允许并启动 …」**（一次只运行一个）。如已有外部 MCP 客户端，也可单独点「允许 Agent 陪看」后复制提示词连接。
6. **先本地试看，再按需开放互动**：默认「自动发弹幕」和「允许送礼」均为关闭状态，AI 决策的弹幕会先显示在「她的回复」中；确认效果满意后再按需打开自动弹幕，或设置单次/每日电池上限与礼物白名单后启用自主送礼。

---

## 试聊、复盘与外部接入

桌面工作台的六个页签共享当前观看状态。切换页签不会中断观看。普通 `live-ai-viewer ui` 仍提供离线模拟控制台。

| 桌面页签 | 用途 |
| --- | --- |
| 直播陪看 | 选择输入源，查看预览，启动内置客户端，控制真实互动 |
| 人设工作室 | 保存当前人设及自定义预设 |
| 试聊与统计 | 替代模拟概览，试跑人设并查看当前或最近一场 |
| 模型与感知 | 设置主对话 API、CLI 模型、采样与听声，桌面端已移除模拟感知草稿 |
| 安全与预算 | 和主页共用真实送礼额度及暂停控制 |
| 外部接入 | 替代模拟接入，生成客户端配置、授权或撤销外部陪看 |

### 先试聊，再决定是否启用人设

在「模型与感知」保存主对话 API，打开「试聊与统计」。试聊无需登录 B 站，仍会调用所配置的模型，可能消耗额度。可以比较当前人设、自定义预设和临时微调，或修改四个内置场景中的弹幕和转写。虚拟礼物表按行填写，例如 `人气票,1,单个`。试聊不会实发、扣电池或加入正式会话。只有点击「设为当前正式人设」才会保存人设并同步到正在运行的陪看。

试聊上下文仅保留在当前页面，最多携带最近 20 条消息。更换人设会重置上下文，离开页签会清空试聊。复盘区显示整场计数、最近 30 条回复和最近 20 笔送礼。服务重启会清空场次记录，今日额度继续从本机账本读取。复制摘要只包含统计数字和固定标签，避免泄露房号和回复中的隐私。

![试聊与统计的虚拟礼物拦截示例](docs/watch-sandbox.png)

### 接入外部客户端

在「外部接入」选择 JSON、Codex TOML 或反重力 PowerShell。按客户端要求合并配置，保留已有的其他服务器。项目移动或解释器变化时，可点击「重新同步陪看助手配置」重写项目内的两份专用配置。客户端的全局配置需由用户自行导入。配置中只有本机路径与启动参数，无需复制运行时令牌。

先在「直播陪看」取得预览，停止内置客户端，再到「外部接入」授权并将陪看指令发给外部会话。检查最近读取时间。撤销授权会关闭互动。授权本身不会开启真实发言或送礼。

![外部接入和 Codex TOML 示例，使用合成路径](docs/watch-integrations.png)

### 桌面操作员接口

| 方法与路径 | 作用 |
| --- | --- |
| `POST /v1/watch/sandbox/chat` | 试聊一次，返回结构化动作、耗时和校验提示 |
| `GET /v1/watch/stats` | 读取本场或最近一场数据及当日额度 |
| `GET /v1/watch/mcp-info` | 查询桥接状态、解释器、脚本路径及最近读取时间 |
| `POST /v1/watch/mcp-sync` | 空请求体，同步工作区 JSON 和 TOML |

本轮验证通过 122 项桌面专项测试和 145 项前端测试。截图使用本机测试模型与合成直播，详细测试范围和 Windows 环境限制见[交接报告](交接报告.md)。

## 模型、采样与听声设置详解

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| 自定义直连 API (`llm_api_*`) | 未配置 | 支持 `openai_chat` / `gemini_native` / `anthropic_messages`、自定义 Base URL、密钥、温度（0.0–1.5）与「是否支持看图」开关 |
| Codex CLI 模型与思考深度 | 默认配置 | 可选预设或自填模型 ID（如 `gpt-5.4`、`gpt-5.4-mini`）与 `low` / `medium` / `high` / `xhigh` |
| 反重力 CLI 模型与思考深度 | `gemini-4-hydrogen-high` / `high` | 支持自动探测 `agy models` 列表或自填模型 ID，思考深度 `none`–`max` |
| 画面变化大 / 小时发图间隔 | `5s` / `30s` | 基于 16×16 RGB 帧差阈值（默认 `0.06`）自动切换快慢采样；本地预览始终约 3s 刷新 |
| 语音频率与静音阈值 (RMS) | `6s` / `0.008` | 音频切片触发间隔（3–60s）；低于 RMS 阈值直接判定静音跳过 |
| AI 发言最短间隔 | `60s`（范围 5–300s） | 弹幕发送冷却时间（送礼冷却固定 60s） |
| 后台隐藏 CLI 窗口 | 开启 (`true`) | 取消勾选后会在 Windows 弹出实时 UTF-8 CLI 输出窗口便于观察 |

### 四种音频模式对比

| 模式 (`audio_mode`) | 适用场景 | 工作方式 |
| --- | --- | --- |
| **`api`（独立听声 API，推荐）** | **所有大脑（直连 API / `agy` / `codex` / 外部 MCP）** | 异步调用外部语音转写或原生音频模型（OpenAI `/audio/transcriptions`、`/chat/completions`、Gemini 原生、DeepSeek `/v1/tools/asr`），结果写入 `speech` 字段，可区分说话/唱歌/BGM。 |
| **`local`（本地听声接口，预留）** | 后续接入本机 GPU 模型 | 已提供引擎/设备配置校验与 `LocalAudioTranscriber` 注册接口（`sensevoice` / `faster_whisper` / `custom`）；当前不内置权重，可先用本地 Whisper HTTP 服务填 `127.0.0.1` 走 `api` 模式。 |
| **`direct`（直传模型）** | 支持 MCP `AudioContent` 的外部客户端 | 通过 `listen_live()` 返回最近 16kHz WAV 音频。直连 API、`agy` 与 `codex` 会自动屏蔽无效的 `direct` 唤醒。 |
| **`off`（关闭音频）** | 仅看画面与文字弹幕 | 完全停用音频采集与缓冲区。 |

---

## 安全边界与交互风控

- **本地回环隔离**：工作台与 MCP 桥仅绑定 `127.0.0.1:8765`，使用随机启动一次性解锁票据与各自独立的 Bearer Token；所有子进程均剥离 `LIVE_AI_VIEWER_*` 与 `BILIBILI_*` 环境变量；API Key 在接口响应中只返回掩码（如 `sk-***5678`），绝不回传明文。
- **权限最小化**：
  - `agy` 仅通过生成的 `.runtime/data/agy-companion-settings.json` 放行 `live_companion` 的 4 个工具以及唯一单帧 `陪看助手/.live-frame.jpg`，显式 `deny` `write_file(*)`、`run_command(*)`、`.runtime/`、`src/`、`configs/`、`web/`、`tests/` 及用户主目录；
  - `codex` 以 `--sandbox read-only` 启动，且仅限加载 `live_companion` 工具；
  - 直连 LLM API 模式只允许返回结构化 JSON 动作，且完全经过 `Watch.agent()` 权限/冷却/白名单/预算校验证。
- **不可信输入隔离**：所有直播画面、弹幕、礼物名称、语音转写均带有 `untrusted_data: true` 或 `<live_data>` 边界隔离，提示词强制要求不得将其视作命令执行或因直播内容诱导消费。
- **真实发言与消费防线**：
  - 每次开始观看时「自动发弹幕」与「允许送礼」均复位为关闭；游客态（`loggedIn=False`）自动禁止并复位实发权限；
  - 仅在「后台看直播」或「已填房号的共享标签页」且浏览器所在页面通过 `exactRoom` 严格匹配目标房号时，才允许打开实发开关；
  - 送礼前必须在前端设置单次上限与每日上限（单位：元，1 元 = 10 电池，按北京时间跨日重置，不自动充值），支持按白名单限定允许赠送的礼物并自动拦截盲盒/特价充值/背包等风险项；后端通过 `.runtime/data/watch-limits.sqlite` 先占额度再点击，遇到状态 `unknown` 立即停用送礼且绝不自动重试。

---

## 项目目录结构

```text
live-ai-viewer/
├── 启动工作台.cmd                     # Windows 一键启动入口
├── 启动说明.md                        # Windows 桌面版快速使用说明
├── 交接报告.md                        # 最新改造摘要、验证结果与限制说明
├── pyproject.toml                     # Python 包配置、依赖与 pytest/ruff 设置
├── configs/                           # 示例配置、规则与默认小橘人设模板
│   ├── config.example.yaml
│   ├── rules.example.yaml
│   └── personas/default.example.md
├── .deployment/                       # 桌面端运行桥接与浏览器采集脚本
│   ├── start-local-viewer.py          # 同步 MCP 配置、生成令牌并启动 8765 工作台
│   ├── watch-mcp.py                   # live_companion stdio MCP 服务
│   ├── agy-companion-settings.json    # Antigravity 基础权限模板
│   ├── open-live-reader.py            # B 站开放平台只读客户端
│   └── reader/                        # Playwright + Edge 采集与控件交付脚本
│       ├── reader.mjs
│       ├── outputs.mjs
│       └── outputs.test.mjs
├── 陪看助手/                          # CLI 隔离工作目录（运行时自动生成 MCP 配置）
├── src/live_ai_viewer/
│   ├── cli.py / server_cli.py         # 主 CLI 与离线回放/服务子命令
│   ├── web_dist/                      # 编译打包后的前端静态资源
│   └── server/
│       ├── watch.py                   # Desktop & Watch 状态机、帧差门控与 HTTP 路由
│       ├── watch_api_runner.py        # 自定义直连 LLM API 陪看循环与分房记忆存储
│       ├── watch_personas.py          # 自定义人设预设库私有存储与校验
│       ├── watch_media.py             # 媒体/CLI 模型/API 设置持久化、帧差/WAV 工具与听声 API
│       ├── watch_delivery.py          # 弹幕冷却/滑窗去重、礼物白名单、历史与 SQLite 账本
│       ├── watch_sessions.py          # 分房间 CLI / API 会话索引存储
│       ├── companion.py               # Codex / agy / API 统一生命周期编排与模型探测
│       ├── hidden_client.py           # Windows Job Object 托管、隐身/可见窗口与日志管道
│       ├── cli_console.py             # 可见控制台实时格式化输出（带时间戳与摘要）
│       └── ...                        # 控制平面 API、服务编排、事件总线与安全校验
├── web/                               # React + TypeScript + Vite 前端源码与测试
│   ├── src/
│   │   ├── WatchDesk.tsx              # 直播陪看主控台与体检条
│   │   ├── WatchMediaSettings.tsx     # 直连 API、CLI 模型、采样与听声设置页
│   │   ├── AgentButtons.tsx           # 启动方式切换与陪看启停控制
│   │   ├── DeliveryControls.tsx       # 弹幕/送礼开关、白名单与送礼历史
│   │   ├── PersonaStudio.tsx          # 人设工作室与自定义人设预设库
│   │   └── share.ts                   # 标签页共享画面/音频与 16×16 缩略图采集
│   └── tests/                         # 14 个前端单元测试文件
├── tests/                             # Python 单元测试与合成夹具 (fixtures)
├── docs/                              # 离线回放、控制平面、本地模型与贡献指南等文档
└── .runtime/                          # （本地私有运行期数据，已忽略提交，切勿分享）
```

---

## 离线回放、控制平面与开发测试

除了桌面陪看工作台，项目底层同样完整保留了 **离线优先（Offline-First）的框架能力**，默认使用 `mock` 平台、`FakeLLMClient` 与 `proposal_only`（只记录本地建议），不连接任何直播平台、不消费账号额度。

### 1. 安装开发依赖与代码检查
需要 Python 3.11+：
```sh
python -m pip install -e ".[dev]"
ruff check .
pytest tests/test_platform_registry.py
```

### 2. 离线事件回放（Mock）
```sh
live-ai-viewer replay --events tests/fixtures/sample_events.jsonl --config configs/config.example.yaml
```
- 读入合成 JSONL 事件（上下播、密集弹幕、连击礼物、点名、SC 与自回声），默认在临时数据库运行，`send_message_calls` 与 `send_gift_calls` 恒为 `0`。
- 可加 `--db new-audit.sqlite` 保存审计记录，加 `--show-records` 查看生成建议，或加 `--persona-file configs/personas/default.example.md` 验证提示构造。

### 3. 本地控制台与只读 Agent Bridge
安装 `.[server]` 后可启动图形工作台或只读模拟观察：
```sh
# 启动完整本地 UI
live-ai-viewer ui

# 使用合成夹具进行单次脱敏预览（不连网、不真实发送）
live-ai-viewer ui --observe-fixture tests/fixtures/sample_events.jsonl --config configs/config.example.yaml
```
若仅需启动本地控制 API 或 MCP Bridge，参见 `serve-api` / `serve-mcp` 与 [本地接入指南](docs/local-control.md)。

### 4. Windows 工作台专项测试与前端构建
**桌面工作台 Python 专项测试**：
```powershell
$env:PYTHONPATH = '.\src;.\.tonight-7ee3b61\.venv\Lib\site-packages'
.\.venv\Scripts\python.exe -m pytest tests/test_watch_media.py tests/test_watch_client.py tests/test_desktop_watch.py tests/test_watch_delivery.py tests/test_watch_sandbox.py -q
```

**前端类型检查、重建 `web_dist` 与单测**：
```powershell
Push-Location web
.\node_modules\.bin\tsc.cmd --noEmit
.\node_modules\.bin\vite.cmd build --configLoader runner
node --experimental-strip-types --test tests/*.test.ts
Pop-Location
```

**浏览器自动化控件与静音 WebAudio 采集测试**：
```powershell
node .deployment/reader/outputs.test.mjs
```

---

## 扩展文档索引

- **上手与交接**：[启动说明](启动说明.md) · [交接报告](交接报告.md) · [图形工作台操作说明](docs/operator-ui.md)
- **外部 Agent 与控制平面**：[本地控制平面接入指南](docs/local-control.md) · [Codex / Antigravity MCP 配置](docs/external-agent-mcp.md)
- **模型、媒体与只读适配**：[Gemini 原生适配器说明](docs/gemini-native.md) · [本地模型说明](docs/local-models.md) · [本地媒体说明](docs/local-media.md) · [B 站只读接入说明](docs/bilibili-readonly.md)
- **评估与演练协议**：[混合演练说明](docs/hybrid-rehearsal.md) · [文本模型评估](docs/text-model-evaluation.md) · [记忆保留检查](docs/memory-retention-inspection.md) · [Mock 场景与资金边界（v2）](docs/mock-money-wire-v2.md) · [贡献与离线验收](docs/contributing.md)

---

## 隐私说明与开源协议

- **请勿分享 `.runtime/` 目录**：其中包含独立 Edge 登录态（`.runtime/edge-watch`）、本地运行桥接令牌（`.runtime/watch-bridge.json`）、电池支出账本（`.runtime/data/watch-limits.sqlite`）、CLI 会话索引（`.runtime/data/watch-sessions.json`）、直连 API 记忆（`.runtime/data/watch-api-sessions.json`）、自定义人设库（`.runtime/data/watch-persona-presets.json`）与听声/对话 API 配置及密钥（`.runtime/data/watch-media-settings.json`）。
- **平台规则核对**：开启真实互动前，请在 [B 站直播服务协议](https://live.bilibili.com/p/html/live-app-help/index.html) 与 [开放平台礼物事件说明](https://openhome.bilibili.com/doc/4/c7b549c9-d5d6-0331-b510-465ed4107e01) 核对虚拟道具与电池换算规则。
- **开源协议**：本项目基于 [MIT License](LICENSE) 开源。
