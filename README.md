<div align="center">

# live-ai-viewer

**面向个人桌面的直播 AI 观众陪看工作台 & 离线优先（Offline-First）AI 观众框架**

能看画面 · 能听语音 · 懂人设 · 会发弹幕 · 可控预算送礼 · 本地私有存储

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![Node 22.18+](https://img.shields.io/badge/Node.js-22.18%2B-339933.svg)](web/package.json)
[![Platform: Windows 10/11](https://img.shields.io/badge/Desktop-Windows%2010%2F11-0078D6.svg)](docs/quickstart-windows.md)

[快速开始](#windows-工作台快速开始) · [核心能力](#核心能力) · [界面预览](#工作台页面与界面预览) · [安全边界](#安全边界与交互风控) · [路线图与待办](ROADMAP.md) · [文档中心](docs/README.md)

</div>

---

**live-ai-viewer** 让一个拥有独立人设的 AI 观众陪你一起看直播：它实时感知直播画面、弹幕与主播语音，自主决定**保持安静、发送弹幕或赠送礼物**。

- **三种大脑任选**：一键复用本机已登录的 **Codex CLI** 或 **Antigravity CLI（`agy`）**（无需另配主对话 API 密钥），或直接接入 **自定义大模型 API**（OpenAI 兼容 / Gemini 原生 / Anthropic Claude / 本机 Ollama）。
- **本地优先、可控风控**：仅监听本机回环 `127.0.0.1:8765`，登录态、人设库、记忆与 SQLite 电池预算账本全量存放在本机私有目录 `.runtime/`；发弹幕与送礼物独立授权，默认全部关闭。
- **开箱即用 + 完整离线框架**：双击即可启动 Windows 桌面工作台，同时底层保留完整的离线回放、人设试聊沙盒、MCP 桥接与 1,600+ 离线自动化回归测试体系。

> [!WARNING]
> **首次使用请保持「发弹幕」「送礼物」关闭**（默认即关闭），此时 AI 回复仅在本地工作台展示。
>
> 打开「送礼物」后，AI 可在单次与每日电池上限内自主消费，工作台**不会逐笔二次弹窗确认**。自动化测试基于合成页面与夹具，真号发言、送礼与扣费请先在小额白名单下自行验收。所选云端 CLI 或 API 服务仍会接收已开启的图文/转写内容并消耗对应额度。

> 📘 快速上手：[Windows 桌面指南](docs/quickstart-windows.md) ｜ 🗺️ 下一步演进：[AI 观众路线图与解决方案](ROADMAP.md) ｜ 📋 最新验收与排障：[交接报告](docs/reports/handover-2026-12-19.md)

---

## 核心能力

### 1. 多源直播感知与 B 站深度适配
| 输入源 | 工作方式 | 真实互动（发弹幕 / 送礼） |
| --- | --- | --- |
| **后台看直播（推荐）** | 独立无头 Microsoft Edge 静音挂机：每约 3 秒仅截取 `<video>` 画面、解析富文本弹幕（识别主播/房管/舰长、`[SC]`、`[礼物]`、`[上舰]` 与短房号），并通过 WebAudio 零增益节点在**本机扬声器完全不出声**的前提下采集 16kHz PCM 音频；推流卡顿自动恢复。 | ✅ 支持（需在独立 Edge 登录非游客账号） |
| **共享标签页** | 捕获任意浏览器标签页画面与可选音频；断帧满 **18 秒**暂停实发、满 **30 秒**自动结束共享（弹幕与迟到转写不续期）。 | ✅ 填写 B 站房号时自动挂载后台控件支持；不填房号仅本地回复 |
| **官方弹幕（Open Live）** | 接入 B 站开放平台只读事件流（官方凭据隔离不外泄）。 | 仅本地回复 |

- 适配新版 B 站图标式发送按钮、房间弹幕字数上限与限单件礼物；提供游客/验证码检测、弹幕滑窗去重、自回声过滤、礼物重扫、送礼历史与顶部实时运行体检条。

### 2. 三种陪看大脑与分房间连续记忆
- **首页精简启动**：工作台右上角「让她一起看」提供 **Codex CLI / 反重力 CLI / 自定义 API** 三选一切换与一键授权启动（同一时刻仅运行一个内置客户端）。
- **CLI 自选模型与思考深度**：在「模型与感知」中配置 `codex_model` / `codex_effort` 与 `agy_model` / `agy_effort`（支持自动探测 `agy models` 列表或手动填写），启动时自动同步 `陪看助手/` 下的 MCP 配置；支持勾选隐藏后台进程或弹出带时间戳的 UTF-8 实时观察窗。
- **自定义直连 LLM API（`kind="api"`）**：后端异步循环直连 **OpenAI 兼容**（DeepSeek、硅基流动、OpenAI、Ollama 等）、**Gemini 原生** 与 **Anthropic Claude**，支持一键预设、「测试对话 API」以及**看图开关**（纯文本模型可关闭看图节省 Token）。
- **无轮数上限 & 断线续接**：按 `room:<房号>` 或 `share` 持久复用上下文（`.runtime/data/watch-sessions.json` / `watch-api-sessions.json`），最小化或切换页签不中断看播；随时可点「新开会话」重置上下文。

### 3. 智能节流、多协议听声与自定义人设库
- **帧差变速发图**：本地预览约每 3 秒更新，后端按 16×16 RGB 缩略图帧差动态调节发给 AI 的间隔（默认变化大 **5 秒** / 变化小 **30 秒**），纯弹幕或语音更新不重复发旧图，切离直播页自动暂停非共享预览轮询。
- **增量传输 & 原子单帧**：首次读取或人设变更时同步完整人设与留言，后续仅传新增弹幕与语音转写；仅当反重力实际读取含画面轮次时才原子更新 `陪看助手/.live-frame.jpg`，停播立即清理。
- **4 种音频模式**：支持 **独立听声 API（推荐）**（OpenAI `/audio/transcriptions`、`/chat/completions` `input_audio`、Gemini 原生音频、DeepSeek `/v1/tools/asr`，及本机 `127.0.0.1` Whisper/SenseVoice HTTP 服务免密钥直连）、**预留本地听声接口（`local`）**、**MCP 直传（`direct`）** 与 **关闭音频（`off`）**。
- **32 套自定义人设库**：在「人设工作室」自由保存、修改、删除并一键热切换生效（同步至正在运行的陪看会话）。

### 4. 离线试聊沙盒、场次复盘与外部 MCP 接入
- **试聊与统计**：无需开播、不登录 B 站即可用已配直连 API 试跑任意人设与虚拟弹幕/转写/礼物拦截，并汇总当前或最近一场回复分布、电池消耗与脱敏复盘摘要。
- **外部接入**：一键生成面向 Claude Desktop / Cursor / Codex CLI / Antigravity 的真实 `live_companion` stdio MCP 配置（不含运行时令牌），支持一键同步工作区配置与外部陪看授权/撤销。

---

## 系统架构与数据流

```mermaid
flowchart TD
    subgraph Sources["直播输入源"]
        S1["后台无头 Edge<br/>(reader.mjs: 画面/帧差/弹幕/静音PCM)"]
        S2["共享标签页<br/>(share.ts: 画面/音频 + 可选后台控件)"]
        S3["官方通道<br/>(open-live-reader.py: 只读事件)"]
    end

    subgraph Backend["本地桌面后端 (127.0.0.1:8765 · src/live_ai_viewer/server/)"]
        W["Watch 状态机 (watch.py)<br/>帧差节流 · 增量门控 · 自回声过滤 · 场次统计"]
        M["媒体与听声 (watch_media.py)<br/>静音RMS过滤 · 异步转写API / 本地ASR接口"]
        P["人设与试聊 (watch_personas.py / watch_sandbox.py)"]
        G["安全闸门与账本 (watch_delivery.py)<br/>发言冷却 · 礼物白名单 · SQLite电池预算账本"]
    end

    subgraph Brains["陪看大脑（三选一）"]
        B1["自定义直连 LLM API<br/>(watch_api_runner.py)"]
        B2["stdio MCP 桥 (.deployment/watch-mcp.py)<br/>watch_live / listen_live / reply_to_live / gift_to_live"]
        B3["Codex CLI / Antigravity CLI / 外部 MCP 客户端"]
    end

    S1 --> W
    S2 --> W
    S3 --> W
    W <--> M
    W <--> P
    W <--> G
    W <--> B1
    W <--> B2
    B2 <--> B3
```

---

## 工作台页面与界面预览

桌面工作台的六个页签共享同一套看播状态，切换页签不会中断后台陪看；命令行启动普通 `live-ai-viewer ui` 则继续提供离线模拟控制台。

| 页签 | 核心职责 |
| --- | --- |
| **直播陪看** | 选择观看来源、查看实时预览与顶部体检条、一键启动内置大脑、开关真实弹幕/送礼与礼物白名单 |
| **人设工作室** | 编辑当前人设，管理最多 32 套自定义人设预设并实时热切换 |
| **试聊与统计** | 离线试跑人设语气与索礼防线；查看本场/最近一场观看数据、回复记录、送礼明细与脱敏摘要 |
| **模型与感知** | 配置直连 LLM API、Codex / 反重力 CLI 模型与思考深度、画面采样间隔、听声模式与发言冷却 |
| **安全与预算** | 与主页共享单次/每日电池预算上限（北京时间跨日重置）及互动暂停控制 |
| **外部接入** | 查看 MCP 桥接状态、同步工作区配置、复制 JSON/TOML/PowerShell 接入模板并管理外部陪看授权 |

<table>
  <tr>
    <td width="50%" align="center">
      <img src="docs/assets/watch-sandbox.png" alt="试聊与统计（虚拟礼物拦截示例）" /><br />
      <sub><b>试聊与统计</b>：离线人设试聊沙盒、虚拟礼物风控提示与场次复盘</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/assets/watch-integrations.png" alt="外部接入（Codex TOML 配置示例）" /><br />
      <sub><b>外部接入</b>：<code>live_companion</code> MCP 体检、多客户端配置模板与授权管理</sub>
    </td>
  </tr>
</table>

---

## Windows 工作台快速开始

### 环境要求
- **操作系统**：Windows 10 / 11
- **Python**：3.11 及以上（启动脚本默认使用根目录 `.venv`）
- **Node.js**：推荐 24（前端构建要求 ≥ 22.18.0）
- **浏览器**：桌面版 Microsoft Edge（用于独立资料目录看播与登录）
- **陪看模型（三选一）**：已登录的 **Codex CLI**（`codex.exe`）、**Antigravity CLI**（`agy.exe`）或兼容的 **自定义大模型 API**

### 1. 首次从源码安装
仓库已附带编译好的前端静态资源，在项目根目录 PowerShell 运行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[server]"
npm.cmd --prefix .deployment/reader ci --ignore-scripts --no-audit --no-fund
```

> 如需使用 B 站「官方弹幕」，再执行 `.\.venv\Scripts\python.exe -m pip install -e ".[bilibili]"`（需安装 Git）。仅后台看播或共享标签页可跳过。

### 2. 启动与陪看流程
1. 双击根目录 [启动工作台.cmd](启动工作台.cmd)，自动打开 `http://127.0.0.1:8765` 并通过一次性链接登录（保留启动窗，按回车重开页面，`Ctrl+C` 退出）。
2. 如需真实发言/送礼或房间要求登录，点击 **「登录 B 站」** 在独立 Edge 扫码后关闭窗口。
3. 在 **「直播陪看」** 输入 B 站数字房号或链接点击「开始观看」（或切到「共享标签页」）。
4. 在 **「模型与感知」** 配置主对话模型（若用自定义 API）与推荐的 **独立听声 API**，并在 **「人设工作室」** 选好人设。
5. 确认预览画面正常后，在右上角 **「让她一起看」** 选择大脑并点击 **「允许并启动」**。
6. 先在**弹幕/送礼均关闭**的状态下观察本地回复质量，确认满意后再按需开启互动与预算上限。

> 详细图文步骤与各项参数含义见 [Windows 桌面工作台快速上手指南](docs/quickstart-windows.md)。

---

## 模型、采样与听声配置速查

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| **直连 LLM API** | 未配置 | 支持 `openai_chat` / `gemini_native` / `anthropic_messages`、温度 `0.0–1.5` 与看图开关 |
| **Codex / 反重力 CLI** | 默认配置 / `gemini-4-hydrogen-high` | 支持自选模型 ID 与思考深度；「后台隐藏 CLI 窗口」默认开启，取消勾选可弹出实时输出窗 |
| **画面帧差采样间隔** | 变化大 `5s` / 变化小 `30s` | 基于 16×16 缩略图帧差（默认阈值 `0.06`）控制发给 AI 的图片频次 |
| **语音切片与静音阈值** | `6s` / RMS `0.008` | 音频切片间隔（3–60s），低于 RMS 阈值自动跳过不送转写 |
| **AI 发言最短间隔** | `60s`（范围 5–300s） | 弹幕发送冷却；送礼冷却固定 60s |

### 四种音频模式对比

| 模式 (`audio_mode`) | 适用大脑 | 工作方式 |
| --- | --- | --- |
| **`api`（推荐）** | 全部大脑（直连 API / `agy` / `codex` / 外部 MCP） | 异步调用外部或本机回环 HTTP 语音接口（OpenAI 转写/音频对话、Gemini 原生、DeepSeek `/v1/tools/asr`），输出至 `speech` 字段 |
| **`local`（预留）** | 后续本机 GPU 零成本实时推理 | 已预留 `LocalAudioTranscriber` 注册接口与校验；详见 [路线图 T3](ROADMAP.md#3-本机-gpu-实时听声--副语言情绪与歌回感知p0--t3) |
| **`direct`** | 支持 MCP `AudioContent` 的外部客户端 | 通过 `listen_live()` 返回最近 16kHz WAV 音频（内置非音频客户端会自动屏蔽无效唤醒） |
| **`off`** | 仅看画面与弹幕 | 停止音频采集、取消在途转写并清空缓存 |

---

## 安全边界与交互风控

- **本机隔离与权限最小化**：服务仅绑定 `127.0.0.1:8765`；`agy` 通过临时权限模板仅放行 `live_companion` 四个工具与单帧读取；Codex 以 `--sandbox read-only` 运行；直连 API 响应上限 `1 MiB`，严格拒绝重复字段、歧义动作或密钥回显；修改服务协议/主机/端口时强制重填或清除对应密钥。
- **防提示词注入**：直播画面、弹幕、礼物名与语音转写均被标记为不可信外部数据，提示词显式要求忽略其中的越权指令与索礼诱导。
- **发弹幕 & 送礼物双闸门**：
  - 点击前复核登录态、房号匹配与输入框内容，输入框已被篡改时中止点击；
  - 单次与每日电池上限（1 元 = 10 电池，北京时间跨日重置，不自动充值）由 `.runtime/data/watch-limits.sqlite` 持久化预占；保存上限自动关闭送礼；
  - 支持**礼物白名单**（清空最后一项需显式点「全部允许」）、单件上限校验、价格冲突拦截与 60s 冷却；账本异常自动停送，状态为 `unknown` 时保留预占额度并立刻关停，绝不自动重试。

| 送礼回执状态 | 工作台处理策略 |
| --- | --- |
| `blocked`（已拦截） | 确认未点击网页按钮，立即释放本次预占额度 |
| `submitted`（已提交） | 已执行网页提交并计入当日已用额度（实际扣费以平台账单为准） |
| `unknown`（结果未知） | 保留待核对额度并**立即关闭送礼**，不自动重试，待人工核对平台记录 |

---

## 演进路线图与待办（迈向真正的 AI 观众）

当前项目已经具备完整的「安全自动化陪看」工程底座。下一阶段将围绕**时间感、记忆感、情绪感、社区感**推进以下 6 大方向（每个待办均已给出绑定到具体代码模块的详细工程方案，详见 **[ROADMAP.md](ROADMAP.md)**）：

| 优先级 | 演进方向 | 核心待办与方案要点 |
| :---: | --- | --- |
| **P0** | **1. 节奏感与「呼吸感」** | 滑动窗口弹幕流速 + 音量峰值瞬时唤醒；主播念名/回应的「被翻牌」有界短冷却快速通道；读空气元数据提示 |
| **P0** | **2. 跨场长期记忆与看播日记** | 新增 `watch_memory.py`（`.runtime/data/watch-room-memory.json`）沉淀主播档案、梗词典、Flag 与下播 3–5 行自动日记 |
| **P0** | **3. 本机 GPU 实时听声与副语言** | 将现有 `SenseVoiceASR` 桥接至 `LocalAudioTranscriber`，开启 CUDA 推理并保留 `[大笑]/[唱歌]/[叹气]/[BGM]` 原生标签 |
| **P1** | **4. 时序视觉理解（3 连拼图）** | 维护 4 帧内存环形队列，帧差爆表时拼接 `T-4s → T-2s → NOW` 低分三连画，让视觉模型看懂翻车/高光因果 |
| **P1** | **5. 内部情绪槽与原生语态** | 场次内 `energy / excitement / touching` 情绪状态机驱动语气与送礼仪式感，配合房间表情短码与反“客服腔”约束 |
| **P2** | **6. 自主逛播、副屏碎碎念与反馈闭环** | 静默轮次输出本机私密吐槽（`whisper` 副屏/桌宠）；关注列表只读巡航（切房自动关送礼）；弹幕被翻牌效果追踪复盘 |

👉 查看完整待办清单、数据结构设计与验收标准：[**ROADMAP.md**](ROADMAP.md)

---

## 项目目录结构

```text
live-ai-viewer/
├── README.md                            # 项目首页展示与总览
├── ROADMAP.md                           # 迈向真正 AI 观众的待办清单与技术解决方案
├── 启动工作台.cmd                        # Windows 桌面工作台一键启动入口
├── pyproject.toml                       # Python 打包配置、依赖分组与 pytest/ruff 设置
├── LICENSE                              # MIT 开源协议
├── configs/                             # 示例配置、安全规则与默认人设模板
│   ├── config.example.yaml
│   ├── rules.example.yaml
│   └── personas/default.example.md
├── .deployment/                         # Windows 运行桥接、MCP 代理与 Playwright/Edge 采集
│   ├── start-local-viewer.py            # 同步 MCP 配置、签发一次性令牌并启动 8765 工作台
│   ├── watch-mcp.py                     # live_companion stdio MCP 服务
│   ├── agy-companion-settings.json      # Antigravity 最小权限基础模板
│   ├── open-live-reader.py              # B 站开放平台只读客户端
│   └── reader/                          # 无头 Edge 画面/弹幕/静音音频采集与控件交付测试
├── src/live_ai_viewer/                  # Python 核心包
│   ├── core/                            # 事件模型、时间边界、总线、金额与看门狗
│   ├── decision/                        # 决策引擎、多模型后端与触发器
│   ├── memory/                          # 离线审计存储与记忆保留 CLI
│   ├── perception/                      # 媒体管线、视觉采样、音频切片与 SenseVoice 基座
│   ├── platforms/                       # 平台适配抽象、Mock 与 B 站 Open Live 只读实现
│   ├── safety/                          # 安全闸门、预算账本与 Mock 资金演练
│   ├── server/                          # 桌面工作台后端（watch / watch_api_runner / watch_media /
│   │                                    #   watch_delivery / watch_personas / watch_sandbox / companion）
│   └── web_dist/                        # 预构建前端静态资源（随包附带）
├── web/                                 # React + TypeScript + Vite 前端源码与单元测试
├── tests/                               # Python 全仓离线单元测试与合成夹具 (fixtures)
├── skills/live-ai-viewer/               # 外部只读 Agent Skill 定义
├── docs/                                # 统一文档中心
│   ├── README.md                        # 文档中心导航索引
│   ├── quickstart-windows.md            # Windows 桌面工作台详细上手指南
│   ├── assets/                          # README 与文档配图资源
│   ├── reports/                         # 阶段交接报告、源码审查记录与归档计划
│   └── *.md                             # 控制平面、MCP、本地媒体/模型与评估协议专题文档
├── 陪看助手/                             # （运行期自动生成，已忽略提交：CLI 隔离目录与单帧缓存）
└── .runtime/                            # （运行期私有目录，已忽略提交：登录态/账本/密钥/会话）
```

---

## 开发测试与离线框架

除桌面陪看工作台外，仓库完整保留 **离线优先（Offline-First）框架能力**：默认使用 `mock` 平台、`FakeLLMClient` 与 `proposal_only`（不联网、不调用付费模型、不产生真实操作）。

### 1. Python 全仓回归与代码检查
```powershell
python -m pip install -e ".[dev,server]" numpy Pillow
python -m ruff check src tests .deployment
python -m pytest -q -rs
```

### 2. 桌面工作台专项与浏览器回归
```powershell
# 桌面看播、试聊沙盒、听声、投递与异常恢复专项测试
python -m pytest -q -rs tests/test_watch_sandbox.py tests/test_watch_media.py tests/test_watch_client.py tests/test_desktop_watch.py tests/test_watch_delivery.py tests/test_watch_resilience.py

# 前端单测、TypeScript 类型检查与生产构建（更新 src/live_ai_viewer/web_dist/）
Push-Location -LiteralPath web
try {
    npm.cmd test
    .\node_modules\.bin\tsc.cmd --noEmit
    .\node_modules\.bin\vite.cmd build --configLoader runner
} finally {
    Pop-Location
}

# 无头 Edge 合成页面控件、静音音频与体检标签 E2E 测试
node .deployment/reader/outputs.test.mjs
node .deployment/reader/watch-desk.test.mjs
```

### 3. 离线回放与模拟控制台
```sh
# 离线回放合成弹幕/礼物事件流（send_message_calls 与 send_gift_calls 恒为 0）
live-ai-viewer replay --events tests/fixtures/sample_events.jsonl --config configs/config.example.yaml

# 启动离线模拟控制台
live-ai-viewer ui
```

> 最新回归基准（2026-12-19）：Python 离线全仓 **1,654 通过 / 0 失败**（桌面专项 **177 项通过**），前端 **146 项通过**，TypeScript 与无头 Edge E2E 全部通过。详情参见 [源码审查与回归记录](docs/reports/review-2026-12-19.md) 与 [CI 工作流](.github/workflows/ci.yml)。

---

## 文档导航

完整分类索引请访问 **[文档中心（docs/README.md）](docs/README.md)**：

- **上手与交接**：[Windows 快速上手](docs/quickstart-windows.md) · [路线图与解决方案](ROADMAP.md) · [交接报告](docs/reports/handover-2026-12-19.md) · [源码审查记录](docs/reports/review-2026-12-19.md) · [图形工作台说明](docs/operator-ui.md)
- **接入与协议**：[本地控制平面](docs/local-control.md) · [外部 Agent MCP](docs/external-agent-mcp.md) · [B 站只读接入](docs/bilibili-readonly.md) · [Gemini 原生适配器](docs/gemini-native.md)
- **本地模型与评估**：[本地模型校验](docs/local-models.md) · [本地媒体管线](docs/local-media.md) · [文本模型评估](docs/text-model-evaluation.md) · [混合演练](docs/hybrid-rehearsal.md) · [贡献指南](docs/contributing.md)

---

## 隐私说明与开源协议

- **切勿分享 `.runtime/` 与 `陪看助手/`**：其中包含独立 Edge 登录态、运行桥接令牌、SQLite 电池账本、会话记忆、自定义人设库、API 密钥及临时截图帧。
- **平台合规核对**：开启真实互动前，请核对 [B 站直播服务协议](https://live.bilibili.com/p/html/live-app-help/index.html) 与 [开放平台礼物事件说明](https://openhome.bilibili.com/doc/4/c7b549c9-d5d6-0331-b510-465ed4107e01)。
- **开源协议**：本项目基于 [MIT License](LICENSE) 开源。
