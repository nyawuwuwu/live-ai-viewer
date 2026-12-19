# live-ai-viewer

**live-ai-viewer** 是一个面向个人桌面的 **直播 AI 观众陪看工作台** 与 **离线优先（Offline-First）AI 观众评估框架**。

AI 观众会根据人设、画面、弹幕和可用的语音信息，自行决定是否发言或送礼。可以复用本机已登录的 **Codex CLI** 或 **Antigravity CLI（`agy`）**，也可以配置 **自定义大模型 API**。使用 CLI 陪看无需另填主对话模型密钥。账本和会话记录保存在本机，所选客户端或服务仍可能把直播内容交给云端模型并消耗额度。

> **首次使用请保持「发弹幕」「送礼物」关闭。** 此时回复仅在工作台展示。打开「送礼物」后，AI 可直接花费真实电池，工作台不逐笔确认。自动化测试使用合成页面，真实账号的发言、送礼和扣费仍待验收。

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

### 1. 三种直播输入源与 B 站网页适配
- **后台看直播（推荐）**：在独立无头 Microsoft Edge 实例中静音观看指定 B 站直播间，约每 3 秒截取仅包含 `<video>` 区域的预览图、解析富文本弹幕（识别房管/主播/舰长、`[SC]`、`[礼物]`、`[上舰]` 与短房号），并通过 WebAudio `MediaElementAudioSourceNode` 零增益节点在**本机扬声器完全不出声**的前提下采集 16kHz 单声道 PCM 音频；推流/播放器卡顿时自动刷新恢复。仅在点击「登录 B 站」时才临时弹出可见窗口。
- **共享标签页**会采集所选标签页的画面，声音可选。不填房号时仅在本地显示回复。填写 B 站房号或链接后，后台 Edge 会另外连接该房间，读取弹幕并提供互动控件。共享画面中断满 **18 秒**暂停实发，满 **30 秒**结束共享会话。弹幕和迟到的转写不会延长时限，首帧一直未到也会超时。
- **官方弹幕（Open Live）**：通过 B 站开放平台应用凭据与只读主播授权码接入官方文字弹幕/礼物事件流（仅本地回复，不向外部暴露应用凭据）。
- 工作台支持新版图标式发送按钮、房间弹幕字数限制及限单件礼物，提供游客和验证码提示、弹幕去重、礼物重扫与送礼历史。页面顶部可查看运行体检结果。

### 2. 三种陪看大脑与会话连续复用
- **首页精简启动**：工作台右上角「让她一起看」提供三种启动方式切换：**Codex CLI**、**反重力 CLI (`agy`)**、**自定义 API**，选定后一键授权并启动（一次只运行一个）。
- **Codex CLI & 反重力 CLI 自选模型与思考深度**：在「模型与感知」中可分别配置 `codex_model` / `codex_effort` 与 `agy_model` / `agy_effort`（支持自动探测 `agy models` 可用列表及手动输入自定义模型名），启动时自动同步 `陪看助手/` 下的 MCP 配置，无需手动修改绝对路径。
- **自定义直连 LLM API (`kind="api"`)**：不依赖本地 CLI，由后端异步循环直连大模型：
  - 支持三种协议：**OpenAI 兼容**（DeepSeek V3、硅基流动、OpenAI、本机 Ollama 等 `/chat/completions`）、**Gemini 原生**（`generateContent`）与 **Anthropic Claude**（`/v1/messages`），内置一键预设与「测试对话 API」按钮；
  - 支持**看图开关 (`llm_api_vision`)**：纯文本模型（如 `deepseek-chat`）关闭看图时不附带截图且不会因纯画面变化唤醒；多模态模型开启看图后随增量帧自动附带当前截图；
  - 执行完全相同的 `Watch.agent()` 冷却、字数、礼物白名单与 SQLite 电池账本闸门。
- 工作台按 `room:<房号>` 或 `share` **复用会话**，索引与滚动上下文分别保存在 `.runtime/data/watch-sessions.json` 和 `.runtime/data/watch-api-sessions.json`。停止内置客户端后，有可复用会话时可点「新开会话」。陪看没有固定轮数上限，最小化或切换页签时仍可持续运行。共享模式仍受断帧超时限制。
- **可选实时 CLI 观察窗口**：默认隐藏后台 CLI 进程；取消勾选「后台隐藏 CLI 窗口」后会在 Windows 弹出带时间戳的 UTF-8 实时输出窗。

### 3. 智能感知、Token 节流与自定义人设库
- 后台网页和共享标签页约每 3 秒采集一次画面。后端对比 16×16 RGB 缩略图，**按画面变化调整发图间隔**，变化大时默认至少间隔 5 秒，变化小时至少间隔 30 秒。只有弹幕或转写更新时不重复发送旧图。
- 未采集共享标签页时，切离直播页或隐藏浏览器标签页会**暂停预览轮询**，后台看播继续运行。共享采集期间仍会检查授权和共享状态。
- 首次读取（`after=0`）或人设、留言修改时，工作台会传递完整的 `persona` 和 `note`。后续只传**新增弹幕和语音转写**（`lines`、`speech`）。在「人设工作室」保存或切换人设后，正在陪看的会话会同步更新。
- **多套自定义人设库**：在「人设工作室」除了 3 套内置风格预设，还可填写标签并将任意编写好的人设**存为自定义人设 / 更新 / 另存 / 删除**（最多 32 套，私有存盘于 `.runtime/data/watch-persona-presets.json`），方便针对不同主播/直播类型一键「切换生效」。
- 长轮询等待时间达到 10 秒时，工作台会合并短时间内的更新。只有内置反重力客户端通过 `watch_live` 读取含画面的更新时，才写入或替换 `陪看助手/.live-frame.jpg`。停播或撤销陪看时清理该帧。关闭送礼时，Agent 读取直播更新无需查询电池账本。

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
- 工作台适用于 **Windows 10 / 11**。
- 启动脚本使用项目根目录下的 `.venv`，需要 **Python 3.11 或更高版本**及项目的 `server` 依赖。
- **Node.js** 用于运行网页采集脚本和开发前端。建议使用 Node.js 24，前端项目要求至少 22.18.0。
- 请安装桌面版 **Microsoft Edge**，工作台使用独立浏览器资料目录观看和登录。
- 若从工作台启动陪看，请准备已登录的 **Codex CLI**（`codex.exe`）、**Antigravity CLI**（`agy.exe`）或一个兼容的**自定义大模型 API**，三者任选其一。

### 首次从源码安装

已有可用工作台可以直接跳到[启动与使用流程](#启动与使用流程)。新检出的项目请在根目录用 PowerShell 执行以下命令。仓库已附带构建好的前端资源。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[server]"
npm.cmd --prefix .deployment/reader ci --ignore-scripts --no-audit --no-fund
```

使用「官方弹幕」时还需要 `blivedm`。可在同一环境额外运行 `.\.venv\Scripts\python.exe -m pip install -e ".[bilibili]"`，安装该可选依赖需要 Git。仅后台看播或共享标签页可跳过这一步。

### 启动与使用流程
1. 双击 [启动工作台.cmd](启动工作台.cmd)。[启动脚本](.deployment/start-local-viewer.py) 会同步 MCP 配置，在 `127.0.0.1:8765` 打开工作台，并通过一次性链接自动登录本地页面。无需手输本地密钥。保留启动窗口，按回车可重开页面，`Ctrl+C` 结束服务。更新 Python 代码后请先结束旧服务再启动。
2. 如需实发或直播间要求登录，点「登录 B 站」，在独立 Edge 窗口扫码或验证后关闭窗口。登录态保存在 `.runtime/edge-watch`，登录页不会共享给 Agent。
3. **选择观看来源**时，可按需使用以下两种画面输入方式。
   - 在「后台看直播」输入 B 站数字房间号或链接并点「开始观看」。
   - 也可以切到「共享标签页」。如需网页互动，先填房号再选择要共享的标签页，并核对画面与后台目标房间是否一致。
4. 在「模型与感知」调整 CLI 模型、思考深度、画面采样、听声方式和发言间隔。仅在使用自定义 API 时填写主对话服务配置。在「人设工作室」选择或保存人设。
5. 确认预览正常后，在「让她一起看」选择 **Codex CLI、反重力 CLI 或自定义 API**，点「允许并启动」。内置客户端一次运行一个，CLI 默认隐藏窗口。已有外部 MCP 客户端时，也可单独点「允许 Agent 陪看」，再按[外部接入说明](#接入外部客户端)连接。
6. **先在本地试看**，确认「她的回复」符合预期。每次开始观看时两个互动开关都关闭。「发弹幕」开启后，AI 决定发言时会自动尝试发送。
7. **送礼需要单独授权**，请先保存单次和每日上限。打开「送礼物」即允许 AI 在额度内自主消费，随后才会显示可选礼物和白名单。**白名单为空时，所有已核价且符合条件的礼物都可送出。** 若不能接受这一范围，请保持关闭。详见[安全边界与交互风控](#安全边界与交互风控)。

如果按钮不可用，先查看按钮下方的提示。允许陪看需要近期画面或弹幕。真实互动还需授权、后台账号已登录、网页控件就绪且房号匹配。官方弹幕和未填房号的共享模式只支持本地回复。

---

## 试聊、复盘与外部接入

桌面工作台的六个页签共享当前观看状态。切换页签不会主动停止观看。普通 `live-ai-viewer ui` 仍提供离线模拟控制台。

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

试聊和直连 API 陪看共用动作解析规则。模型可以返回纯 JSON，也可以用 Markdown 代码块包裹完整的 JSON。字段重复、包含额外说明或动作不合法时，本轮保持安静，试聊页会说明原因。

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

### 验证范围

2026-12-19 的 Python 离线全仓回归有 **1,654 项通过、143 项跳过、0 项失败**。在原项目目录另行复跑的 **155 项桌面专项测试**全部通过，已包含在全仓覆盖范围内。前端 **146 项测试**、TypeScript 类型检查和 Vite 生产构建均通过。

无头 Edge 测试使用合成页面与音频，覆盖控件变化、价格冲突、白名单及账本异常。Windows 硬链接保护已验证，创建符号链接权限不足的用例已跳过。测试环境、其余跳过项与真号验收步骤见[源码审查记录](docs/review-2026-12-19.md)和[交接报告](交接报告.md)。

## 模型、采样与听声设置详解

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| 自定义直连 API (`llm_api_*`) | 未配置 | 支持 `openai_chat` / `gemini_native` / `anthropic_messages`、自定义 Base URL、密钥、温度（0.0–1.5）与「是否支持看图」开关 |
| Codex CLI 模型与思考深度 | 默认配置 | 可选预设或自填模型 ID（如 `gpt-5.4`、`gpt-5.4-mini`）与 `low` / `medium` / `high` / `xhigh` |
| 反重力 CLI 模型与思考深度 | `gemini-4-hydrogen-high` / `high` | 支持自动探测 `agy models` 列表或自填模型 ID，思考深度 `none`–`max` |
| 画面变化大 / 小时发图间隔 | `5s` / `30s` | 帧差阈值默认为 `0.06`。间隔控制发给 AI 的画面，前端预览按需刷新 |
| 语音频率与静音阈值 (RMS) | `6s` / `0.008` | 音频切片触发间隔（3–60s）；低于 RMS 阈值直接判定静音跳过 |
| AI 发言最短间隔 | `60s`（范围 5–300s） | 弹幕发送冷却时间（送礼冷却固定 60s） |
| 后台隐藏 CLI 窗口 | 开启 (`true`) | 取消勾选后会在 Windows 弹出实时 UTF-8 CLI 输出窗口便于观察 |

### 更换主对话或听声服务

两种服务的密钥分别保存。若已保存密钥，修改 Base URL 的协议（HTTP/HTTPS）、主机或有效端口时，请为新地址重新输入密钥，或先清除对应的已存密钥。仅修改同一服务的路径时，密钥框留空可保留旧密钥。地址不能含用户名、密码、查询参数或片段。

### 四种音频模式对比

默认模式为 `direct`。从首页启动 Codex、反重力或自定义 API 时，若希望 AI 读到主播说话的内容，请配置「独立听声 API」并测试转写。主对话模型的登录状态不会自动配置听声服务。保存后切回「直播陪看」，体检条会显示最新听声状态。「已配置」只说明配置完整，实际转写请用「测试听声 API」验证。

| 模式 (`audio_mode`) | 适用场景 | 工作方式 |
| --- | --- | --- |
| **`api`（独立听声 API，推荐）** | **所有大脑（直连 API / `agy` / `codex` / 外部 MCP）** | 异步调用外部语音转写或原生音频模型（OpenAI `/audio/transcriptions`、`/chat/completions`、Gemini 原生、DeepSeek `/v1/tools/asr`），结果写入 `speech` 字段，可区分说话/唱歌/BGM。 |
| **`local`（本地听声接口，预留）** | 后续接入本机 GPU 模型 | 已提供引擎/设备配置校验与 `LocalAudioTranscriber` 注册接口（`sensevoice` / `faster_whisper` / `custom`）；当前不内置权重，可先用本地 Whisper HTTP 服务填 `127.0.0.1` 走 `api` 模式。 |
| **`direct`（直传模型）** | 支持 MCP `AudioContent` 的外部客户端 | 通过 `listen_live()` 返回最近 16kHz WAV 音频。直连 API、`agy` 与 `codex` 会自动屏蔽无效的 `direct` 唤醒。 |
| **`off`（关闭音频）** | 仅看画面与文字弹幕 | 停止采集，取消转写并清空音频缓存，避免迟到的转写进入新轮次。 |

---

## 安全边界与交互风控

工作台仅监听 `127.0.0.1:8765`，浏览器使用一次性链接登录。MCP 桥通过标准输入输出与客户端通信，再用独立令牌连接本机工作台。设置接口仅返回 API 密钥掩码。

### 模型与工具权限

- 工作台为反重力生成 `.runtime/data/agy-companion-settings.json`，放行 `live_companion` 的四个工具和当前单帧的读取，限制文件写入、命令执行与私有目录读取。
- Codex 以 `--sandbox read-only` 启动，工作台配置 `live_companion` 工具。
- 直连模型仅接受结构化 JSON 决策，拒绝重复字段、歧义动作或额外说明，单次响应上限为 1 MiB。所有客户端的投递都经过 `Watch.agent()` 检查。
- 直播画面、弹幕、礼物名和转写均视为不可信内容。提示词要求 AI 忽略其中的操作指令和索礼要求。

### 真实互动与送礼预算

- 「发弹幕」与「送礼物」分别授权。游客状态或房号不匹配时禁止实发。点击发送前会复核网页状态和输入内容，输入框内容已被替换时不点击。
- 主页和「安全与预算」共用**单次和每日上限**。开启送礼时两项上限都要大于 0，单次上限不能高于每日上限。工作台按 1 元对应 10 电池换算，北京时间跨日重置当日用量。保存上限会关闭送礼，重新开启后才可消费已有电池，不自动充值。
- 开启送礼后可编辑**礼物白名单**。首次选择一种礼物后只允许该种，随后可增减。解除最后一项限制需点「全部允许」。要禁止所有礼物，请直接关掉「送礼物」。修改白名单会同步网页权限，使旧轮次失效。
- **礼物与数量**由 AI 决定。限单件的礼物只能送 1 件，允许多件时，单价乘数量不得超过单次上限和当日剩余额度。送礼冷却固定为 60 秒。价格有冲突或无法核实时不点击，可用「重扫礼物」刷新列表。
- **账本异常**时，工作台会停用送礼，仍可本地陪看或停止观看。账本恢复后需手动重开送礼。后台用 `.runtime/data/watch-limits.sqlite` 在点击前预占额度，停止观看时会等待在途操作的回执再汇总统计。

| 送礼状态 | 工作台如何处理 |
| --- | --- |
| 已拦截（`blocked`） | 确认未点击，释放本次预占额度。 |
| 已提交（`submitted`） | 网页操作已提交，额度计入当日用量。实际是否送达和扣费，以平台记录为准。 |
| 结果未知（`unknown`）或结算失败 | 保留待核对额度，关闭送礼，不自动重试。请先核对平台记录，避免重复送出。 |

---

## 项目目录结构

```text
live-ai-viewer/
├── 启动工作台.cmd                     # Windows 一键启动入口
├── 启动说明.md                        # Windows 桌面版快速使用说明
├── 交接报告.md                        # 最新改造摘要、验证结果与限制说明
├── PLAN.md                            # 桌面工作台升级方案与阶段验收记录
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
│       ├── outputs.test.mjs
│       └── watch-desk.test.mjs         # 听声体检标签切换回归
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
│   └── tests/                         # 前端单元测试
├── tests/                             # Python 单元测试与合成夹具 (fixtures)
├── docs/                              # 离线回放、控制平面、本地模型与贡献指南等文档
└── .runtime/                          # （本地私有运行期数据，已忽略提交，切勿分享）
```

---

## 离线回放、控制平面与开发测试

除了桌面陪看工作台，项目底层同样完整保留了 **离线优先（Offline-First）的框架能力**，默认使用 `mock` 平台、`FakeLLMClient` 与 `proposal_only`（只记录本地建议），不连接任何直播平台、不消费账号额度。

### 1. 安装开发依赖与代码检查
请在独立的 Python 3.11+ 开发环境中执行。以下依赖与[离线检查工作流](.github/workflows/ci.yml)一致，覆盖服务端和合成媒体测试。

```sh
python -m pip install -e ".[dev,server]" numpy Pillow
python -m ruff check src tests .deployment
python -m pytest -q -rs
```

### 2. 离线事件回放（Mock）
```sh
live-ai-viewer replay --events tests/fixtures/sample_events.jsonl --config configs/config.example.yaml
```
- 读入合成 JSONL 事件（上下播、密集弹幕、连击礼物、点名、SC 与自回声），默认在临时数据库运行，`send_message_calls` 与 `send_gift_calls` 恒为 `0`。
- 可加 `--db new-audit.sqlite` 保存审计记录，加 `--show-records` 查看生成建议，或加 `--persona-file configs/personas/default.example.md` 验证提示构造。

### 3. 本地控制台与只读 Agent Bridge
安装 `.[server]` 后可启动离线模拟控制台或只读预览。要连接真实直播间，请使用上面的 [Windows 工作台](#windows-工作台快速开始)。
```sh
# 启动离线模拟控制台
live-ai-viewer ui

# 使用合成夹具进行单次脱敏预览（不连网、不真实发送）
live-ai-viewer ui --observe-fixture tests/fixtures/sample_events.jsonl --config configs/config.example.yaml
```
若仅需启动本地控制 API 或 MCP Bridge，参见 `serve-api` / `serve-mcp` 与 [本地接入指南](docs/local-control.md)。

### 4. Windows 工作台专项测试与前端构建

在项目根目录打开 PowerShell，使用第 1 步准备的 Python 开发环境。以下六个文件覆盖试聊、感知、客户端、工作台、投递与异常恢复。

```powershell
python -m pytest -q -rs tests/test_watch_sandbox.py tests/test_watch_media.py tests/test_watch_client.py tests/test_desktop_watch.py tests/test_watch_delivery.py tests/test_watch_resilience.py
```

首次开发前端或锁文件变化时，运行 `npm.cmd --prefix web ci --ignore-scripts --no-audit --no-fund`。下面的构建会更新 `src/live_ai_viewer/web_dist/`，请核对入口文件是否引用了新生成的脚本和样式文件。

```powershell
Push-Location -LiteralPath web
try {
    npm.cmd test
    .\node_modules\.bin\tsc.cmd --noEmit
    .\node_modules\.bin\vite.cmd build --configLoader runner
} finally {
    Pop-Location
}
```

[首次安装](#首次从源码安装)中的网页采集依赖和本机 Edge 就绪后，可使用合成页面检查弹幕、礼物控件及静音音频采集及保存设置后的体检状态，无需登录真实账号。

```powershell
node .deployment/reader/outputs.test.mjs
node .deployment/reader/watch-desk.test.mjs
```

---

## 扩展文档索引

- [启动说明](启动说明.md) · [交接报告](交接报告.md) · [源码审查与回归记录](docs/review-2026-12-19.md) · [图形工作台操作说明](docs/operator-ui.md)
- **外部 Agent 与控制平面**：[本地控制平面接入指南](docs/local-control.md) · [Codex / Antigravity MCP 配置](docs/external-agent-mcp.md)
- **模型、媒体与只读适配**：[Gemini 原生适配器说明](docs/gemini-native.md) · [本地模型说明](docs/local-models.md) · [本地媒体说明](docs/local-media.md) · [B 站只读接入说明](docs/bilibili-readonly.md)
- **评估与演练协议**：[混合演练说明](docs/hybrid-rehearsal.md) · [文本模型评估](docs/text-model-evaluation.md) · [记忆保留检查](docs/memory-retention-inspection.md) · [Mock 场景与资金边界（v2）](docs/mock-money-wire-v2.md) · [贡献与离线验收](docs/contributing.md)

---

## 隐私说明与开源协议

- **请勿分享 `.runtime/` 目录**，其中包含独立 Edge 登录态（`.runtime/edge-watch`）、本地运行桥接令牌（`.runtime/watch-bridge.json`）、电池支出账本（`.runtime/data/watch-limits.sqlite`）、CLI 会话索引（`.runtime/data/watch-sessions.json`）、直连 API 记忆（`.runtime/data/watch-api-sessions.json`）、自定义人设库（`.runtime/data/watch-persona-presets.json`）与听声/对话 API 配置及密钥（`.runtime/data/watch-media-settings.json`）。 也请排除 `陪看助手/.live-frame.jpg` 和自动生成的本机客户端配置。
- **平台规则核对**：开启真实互动前，请在 [B 站直播服务协议](https://live.bilibili.com/p/html/live-app-help/index.html) 与 [开放平台礼物事件说明](https://openhome.bilibili.com/doc/4/c7b549c9-d5d6-0331-b510-465ed4107e01) 核对虚拟道具与电池换算规则。
- **开源协议**：本项目基于 [MIT License](LICENSE) 开源。
