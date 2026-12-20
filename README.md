<div align="center">

# live-ai-viewer

**面向个人桌面的 B 站直播 AI 观众陪看工作台**

能看画面 · 能听语音 · 懂人设 · 会发弹幕 · 可控预算送礼 · 复用本机 CLI 订阅零额外 API 费

**简体中文** · [English](README.en.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![Node 22.18+](https://img.shields.io/badge/Node.js-22.18%2B-339933.svg)](web/package.json)
[![Platform: Windows 10/11](https://img.shields.io/badge/Desktop-Windows%2010%2F11-0078D6.svg)](docs/quickstart-windows.md)
[![Live Platform: Bilibili Only](https://img.shields.io/badge/Platform-Bilibili%20Live%20Only-FB7299.svg)](#核心能力)

[快速开始](#windows-工作台快速开始) · [核心能力](#核心能力) · [界面预览](#工作台页面与界面预览) · [安全边界](#安全边界与交互风控) · [路线图与待办](ROADMAP.md) · [文档中心](docs/README.md)

</div>

---

**live-ai-viewer** 是一个专为个人桌面打造的 **直播 AI 观众陪看工作台**：它实时感知 B 站直播画面、弹幕与主播语音，让拥有独立人设的 AI 观众陪你一起看直播，并自主决定**保持安静、发送弹幕或赠送礼物**。

- **双 CLI 主力 + 直连 API 三脑任选**：一键复用本机已登录的 **Codex CLI** 或 **Antigravity CLI（`agy`）**（无需另配昂贵的云端 API 密钥、无需折腾反代），同时也支持接入 **自定义大模型 API**（OpenAI 兼容 / Gemini 原生 / Anthropic Claude / 本机 Ollama）。
- **本地私有存储、可控消费风控**：仅监听本机回环 `127.0.0.1:8765`，独立浏览器登录态、人设库、会话记忆与 SQLite 电池账本全量存放在 `.runtime/`；发弹幕与送礼物独立授权，默认全部关闭。
- **轻量精简的现代代码库**：已移除早期离线模拟实验室与冗余框架代码，全仓聚焦桌面陪看核心、合成浏览器测试与本机 SenseVoice 语音底座。

> [!NOTE]
> **平台范围说明**：本项目**目前暂时只考虑 B 站（Bilibili）直播**，所有页面采集、弹幕解析、自动发言与电池送礼风控均围绕 B 站直播间设计与维护，暂不计划适配其他直播平台。

> [!WARNING]
> **首次使用请保持「发弹幕」「送礼物」关闭**（默认即关闭），此时 AI 回复仅在本地工作台展示。
>
> 打开「送礼物」后，AI 可在单次与每日电池上限内自主消费，工作台**不会逐笔二次弹窗确认**。当前自动化回归只验证合成页面，不登录 B 站、不实发弹幕或礼物，不能据此确认当前线上页面的行为。网页自动化发言存在触发平台风控或禁言的风险，请合理控制发言频率并遵守平台规则。所选 CLI 或 API 服务仍会接收已开启的图文/转写内容并消耗对应订阅或额度。
>
> 关闭工作台标签页只会停止该页的屏幕共享，不会停止后台观看，也不会关闭已开启的送礼。离开前请点「停止观看」或「退出」，确认已停止再关页。

> 📘 快速上手：[Windows 桌面指南](docs/quickstart-windows.md) ｜ 🗺️ 下一步演进：[AI 观众路线图与解决方案](ROADMAP.md) ｜ 📋 历史审查记录：[文档中心](docs/README.md)

---

## 核心能力

### 1. 两种直播输入源与 B 站网页深度适配
| 输入源 | 工作方式 | 真实互动（发弹幕 / 送礼） |
| --- | --- | --- |
| **后台看直播（推荐）** | 独立无头 Microsoft Edge 静音挂机：每约 3 秒仅截取 `<video>` 画面、解析富文本弹幕（识别主播/房管/舰长、`[SC]`、`[礼物]`、`[上舰]` 与短房号），并通过 WebAudio 零增益节点在**本机扬声器完全不出声**的前提下采集 16kHz PCM 音频；推流卡顿自动恢复。 | ✅ 支持（在独立 Edge 点击「登录 B 站」后生效） |
| **共享标签页** | 捕获浏览器标签页画面与可选音频；可选填 B 站房号，由独立页面核实房号后另读该房间的弹幕。断帧满 **30 秒**自动结束共享。 | ❌ 无法核对共享画面和弹幕是否同房，始终只在本地显示 AI 回复 |

后台模式会核验实际采集页面的房号。遇到房号冲突会暂停采集；播放器不允许安全读出视频像素时，不会退回整窗截图。

- 适配 2026 新版 B 站活动页/主题房内嵌 `/blanc/` 播放器、图标式发送按钮、新版悬停礼物栏（`投喂1个` 与 `.gift-sender-panel` 自定义数量）及房间弹幕字数上限；礼物扫描不再按类型过滤（支持解析 `万电池`），**仅按单次礼物价格上限与可选白名单过滤**（仍严格校验 `赠送/投喂/送出` 发送按钮文案）。提供游客/验证码即时检测、弹幕滑窗去重、自回声过滤、礼物重扫、送礼历史与顶部实时运行体检条。

### 2. 三种陪看大脑与分房间连续记忆
- **Codex CLI & 反重力 CLI（主力免密钥方案）**：通过专用 `live_companion` stdio MCP 桥（[.deployment/watch-mcp.py](.deployment/watch-mcp.py)）直连本机工作台，复用本机已登录订阅。Codex 可选模型与思考深度，反重力直接选择带强度档位的模型 ID。启动时自动同步 `陪看助手/` MCP 配置，支持后台隐藏或弹出带时间戳的 UTF-8 实时观察窗。
- **自定义直连 LLM API（`kind="api"`）**：后端异步循环直连 **OpenAI 兼容**（DeepSeek、硅基流动、OpenAI、本机 Ollama 等）、**Gemini 原生** 与 **Anthropic Claude**，支持一键预设、「测试对话 API」与**看图开关**（纯文本模型可关闭看图节省开销）。
- **模型目录**：在「模型与感知」按需获取。使用 CLI、已存 API 密钥或免密钥的本机回环服务时，浏览器可以缓存模型列表，供下次选择。使用尚未保存的密钥查询时，结果只留在当前页面的内存里，不写入缓存。选好模型后点「保存陪看设置」才会保存选择。
  桌面代理的 Fake-IP 例外默认关闭。勾选并保存后，它仅适用于模型目录查询的 HTTPS 域名，且域名的解析结果必须全部属于 `198.18.0.0/15`；HTTP 和直接填写的 IP 地址不适用此例外。
- **首页精简启动 & 无轮数上限**：首页右上角三选一切换大脑并一键启动；Codex CLI、反重力 CLI 与直连 API 均默认按已核验的后台房间跨场复用上次会话/上下文（共享标签页每次重新开始），会话失效时自动回退新开。停止 AI 后，本机预览可继续；再次启动会自动等待新画面或新直播输入，无需再次点击或重选标签页。可通过「清除并新开会话」清除该房间的已保存会话。
- **运行中带话**：在主页给正在陪看的 AI 输入一句话并点「发送」，只交给它下一轮处理。带话不会开启弹幕或送礼。只有后台房间已核实、送礼原本开启且符合礼物名单、预算与冷却时，才可能送出礼物；是否送出看实际回执。工作台不把带话写入历史；当前运行只在内存比较最近五分钟的最多 32 条带话，以拦截原文复述。无法保证识别改述，所选客户端或模型服务也可能留存对话。

### 3. 智能节流、听声转写与 32 套自定义人设库
- **帧差变速发图**：本地预览约每 3 秒更新，后端按 16×16 RGB 缩略图帧差动态调节发给 AI 的间隔（默认变化大 **5 秒** / 变化小 **30 秒**），纯弹幕或语音更新不重复发旧图，切离直播页自动暂停非共享预览轮询。
- **增量传输 & 原子单帧**：首次读取或人设变更时传递完整人设与留言，后续仅传新增弹幕与语音转写；仅当反重力实际读取含画面轮次时才原子写入 `.runtime/agy-frame/.live-frame.jpg`，停播立即清理。
- **清晰的三态听声设计**：支持 **独立听声 API**（OpenAI `/audio/transcriptions`、`/chat/completions` `input_audio`、Gemini 原生音频、DeepSeek `/v1/tools/asr`，以及本机 `127.0.0.1` 的 Whisper/SenseVoice HTTP 服务免密钥直连）、**本地听声接口（`local`）**（已内置 `LocalAudioTranscriber` 插件口与 `asr_sensevoice.py` 基座，P0 T1 将直连本机 GPU）与 **关闭音频（`off`）**。
- **自定义人设工作室**：内置 **5 套 B 站实战人设模板**（活跃接梗水友、暖场鼓励观众、歌回听众、游戏下饭党、默认稳健水友），并可自由保存、修改、删除最多 32 套自定义人设，一键热切换即时同步至正在运行的陪看会话。

### 4. 模拟直播试聊、场次复盘与外部 MCP 接入
- **模拟直播试聊**：无需开播或登录 B 站，也不会发出真实弹幕或礼物。点击试聊会把人设、模拟弹幕和转写等内容发给已配置的主对话 API；付费服务可能产生费用。未配置主对话 API 时无法试聊，不会退回 CLI。
- **场次复盘**：「试聊与统计」也能查看本场或最近一场的观看时长、回复分布、电池消耗与脱敏摘要。
- **外部接入**：一键生成 Claude Desktop / Cursor / Codex CLI / Antigravity 真实 `live_companion` MCP 配置（不含运行时令牌），支持同步工作区配置与外部陪看授权/撤销。

---

## 系统架构与数据流

```mermaid
flowchart TD
    subgraph Sources["直播输入源"]
        S1["后台无头 Edge<br/>(reader.mjs: 画面/帧差/弹幕/静音PCM)"]
        S2["共享标签页<br/>(share.ts: 画面/音频 + 可选的已核实房间弹幕；只读)"]
    end

    subgraph Backend["本地桌面后端 (127.0.0.1:8765 · src/live_ai_viewer/server/)"]
        W["Watch 状态机 (watch.py)<br/>帧差节流 · 增量门控 · 自回声过滤 · 场次统计"]
        M["媒体与听声 (watch_media.py)<br/>静音RMS过滤 · 听声转写API / 本地SenseVoice接口"]
        P["人设与试聊 (watch_personas.py / watch_sandbox.py)"]
        G["安全闸门与账本 (watch_delivery.py)<br/>发言冷却 · 礼物白名单 · SQLite电池预算账本"]
    end

    subgraph Brains["陪看大脑（三选一）"]
        B1["stdio MCP 桥 (.deployment/watch-mcp.py)<br/>watch_live / reply_to_live / gift_to_live"]
        B2["Codex CLI / Antigravity CLI / 外部 MCP 客户端"]
        B3["自定义直连 LLM API<br/>(watch_api_runner.py)"]
    end

    S1 --> W
    S2 --> W
    W <--> M
    W <--> P
    W <--> G
    W <--> B1
    B1 <--> B2
    W <--> B3
```

---

## 工作台页面与界面预览

六个桌面页签共享同一套看播状态，切换页签不会中断后台陪看：

| 页签 | 核心职责 |
| --- | --- |
| **直播陪看** | 选择观看来源、查看实时预览与顶部体检条、一键启动内置大脑、开关真实弹幕/送礼与礼物白名单 |
| **人设工作室** | 编辑当前人设，管理最多 32 套自定义人设预设并实时热切换 |
| **试聊与统计** | 用模拟直播试聊检验人设语气与索礼防线（调用主对话 API）；查看本场/最近一场观看数据、回复记录、送礼明细与脱敏摘要 |
| **模型与感知** | 配置 Codex / 反重力 CLI 模型与思考深度、直连 LLM API、画面采样间隔、听声模式与发言冷却 |
| **安全与预算** | 与主页共享单次/每日电池预算上限（北京时间跨日重置）及工作台暂停控制 |
| **外部接入** | 查看 `live_companion` MCP 桥接状态、同步工作区配置、复制接入模板并管理外部陪看授权 |

<table>
  <tr>
    <td width="50%" align="center">
      <img src="docs/assets/watch-sandbox.png" alt="试聊与统计（虚拟礼物拦截示例）" /><br />
      <sub><b>试聊与统计</b>：模拟直播试聊、虚拟礼物风控提示与场次复盘</sub>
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
- **Node.js**：后台采集器（Reader）要求 ≥ 20；开发、测试或重建前端要求 ≥ 22.18.0。仓库自带编译好的界面。
- **安装位置**：选本机固定磁盘上的普通目录；从盘符到私有运行目录的路径都不能经过重解析点（如目录联接或符号链接）。不要使用网络盘或云盘占位目录。
- **浏览器**：桌面版 Microsoft Edge（用于独立资料目录看播与登录）
- **陪看大脑（三选一）**：已登录的 **Codex CLI**（`codex.exe`）、**Antigravity CLI**（`agy.exe`）或兼容的 **自定义大模型 API**

### 1. 首次从源码安装
仓库已附带编译好的前端静态资源，在项目根目录 PowerShell 执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[server]"
npm.cmd --prefix .deployment/reader ci --ignore-scripts --no-audit --no-fund
```

Reader 的[锁文件](.deployment/reader/package-lock.json)将 `playwright-core` 的下载地址固定在 `registry.npmmirror.com`。如要改用 npm 官方源，只给上面那条 `npm.cmd` 命令追加 `--registry=https://registry.npmjs.org/ --replace-registry-host=always`；无需改锁文件，完整性校验仍然生效。

若启动提示私有目录校验失败，工作台不会自动修复已有目录过宽的权限。先在资源管理器核对磁盘、父路径和「属性 → 安全 → 高级」中的所有者及继承权限；不要删除旧数据或向 `Everyone` 放权。[Windows 指南](docs/quickstart-windows.md#1-启动工作台)有完整排查步骤。

### 2. 启动与陪看流程
1. 双击根目录 [启动工作台.cmd](启动工作台.cmd)，自动打开 `http://127.0.0.1:8765` 并通过一次性链接登录（保留启动窗，按回车重开页面，`Ctrl+C` 退出）。
2. 如需真实发言/送礼或房间要求登录，点击 **「登录 B 站」** 在独立 Edge 扫码后关闭窗口。
3. 在 **「模型与感知」** 配置已登录的 CLI 或直连 API，并在 **「人设工作室」** 选好人设。
4. 在 **「直播陪看」** 输入 B 站房号或链接，选中客户端后点 **「一键启动观众」**。确认指定房间就绪后才会启动模型；启动期间可随时停止。
5. 也可点 **「仅预览」** 或切到 **「共享标签页」**，预览就绪后再点 **「允许并启动」**。共享标签页不会实发弹幕或礼物。
6. 先在**弹幕/送礼均关闭**状态下观察本地回复，确认满意后再按需开启互动与预算上限。

> 详细操作说明与参数解释见 [Windows 桌面工作台快速上手指南](docs/quickstart-windows.md)。

---

## 模型、采样与听声配置速查

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| **Codex / 反重力 CLI** | 默认配置 / `gemini-4-hydrogen-high` | Codex 支持自选模型 ID 与思考深度，反重力直接选择带强度档位的模型 ID；「后台隐藏 CLI 窗口」默认开启，取消勾选可弹出实时输出窗 |
| **直连 LLM API** | 未配置 | 支持 `openai_chat` / `gemini_native` / `anthropic_messages`、温度 `0.0–1.5` 与看图开关 |
| **画面帧差采样间隔** | 变化大 `5s` / 变化小 `30s` | 基于 16×16 缩略图帧差（默认阈值 `0.06`）控制发给 AI 的图片频次 |
| **语音切片与静音阈值** | `6s` / RMS `0.008` | 音频切片间隔（3–60s），低于 RMS 阈值自动跳过不送转写 |
| **AI 发言最短间隔** | `60s`（范围 5–300s） | 弹幕发送冷却；送礼冷却固定 60s |

### 三种音频模式对比

| 模式 (`audio_mode`) | 工作方式 |
| --- | --- |
| **`api`（独立听声 API）** | 异步调用外部或本机回环 HTTP 语音接口（OpenAI 转写/音频对话、Gemini 原生、DeepSeek `/v1/tools/asr`，本机 `127.0.0.1` 免密钥），转写写入 `speech` 供 CLI 与 API 共享 |
| **`local`（本地听声接口）** | 已预留 `LocalAudioTranscriber` 插件口与 `asr_sensevoice.py` 基座，下一步（[路线图 T1](ROADMAP.md#1-本机-gpu-实时听声--副语言情绪与歌回感知p0--t1)）将接入本机 GPU 免费实时听声与情绪标签 |
| **`off`（默认 · 关闭音频）** | 仅看画面与文字弹幕，停止采集并清空音频缓存（旧配置若保存为 `direct` 会自动平滑迁移） |

---

## 安全边界与交互风控

- **本机隔离与权限最小化**：服务仅绑定 `127.0.0.1:8765`；`agy` 仅放行 `live_companion` 三个工具（`watch_live` / `reply_to_live` / `gift_to_live`）与当前单帧读取；Codex 以 `--sandbox read-only` 运行；直连 API 响应上限 `1 MiB`，严格拒绝重复字段、歧义动作或密钥回显；修改服务协议/主机/端口时强制重填或清除对应密钥。
- **防提示词注入**：直播画面、弹幕、礼物名与语音转写均被标记为不可信外部数据，提示词显式要求忽略其中的越权指令与索礼诱导。
- **发弹幕 & 送礼物双闸门**：
  - 点击前复核登录态、房号匹配与输入框内容，输入框已被篡改时中止点击；
  - 单次与每日电池上限（1 元 = 10 电池，北京时间跨日重置，不自动充值）由 `.runtime/data/watch-limits.sqlite` 持久化预占；保存上限自动关闭送礼；
  - 支持**礼物白名单**（清空最后一项需显式点「全部允许」）、**单次上限过滤**（扫描不再按礼物类型过滤，统一按 `unit <= 单次上限` 筛选，同时严格校验 `赠送/投喂/送出` 按钮防止误点充值）、单件上限校验、价格冲突拦截与 60s 冷却；账本异常自动停送，状态为 `unknown` 时保留预占额度并立刻关停，绝不自动重试。

| 送礼回执状态 | 工作台处理策略 |
| --- | --- |
| `blocked`（已拦截） | 确认未点击网页按钮，立即释放本次预占额度 |
| `submitted`（已提交） | 已执行网页提交并计入当日已用额度（实际扣费以平台账单为准） |
| `unknown`（结果未知） | 保留待核对额度并**立即关闭送礼**，不自动重试，待人工核对平台记录 |

---

## 演进路线图与待办（迈向真正的 AI 观众）

围绕 **Codex / 反重力 CLI + 直连 API 双一等公民** 与 **零额外 API 账单** 目标，下一阶段规划了以下 6 大演进方向（完整技术方案与模块映射见 **[ROADMAP.md](ROADMAP.md)**）：

| 优先级 | 演进方向 | 核心待办与方案要点（CLI 与 API 同步受益） |
| :---: | --- | --- |
| **P0** | **1. 本机 GPU 实时听声与副语言** | 将现有 [asr_sensevoice.py](src/live_ai_viewer/perception/asr_sensevoice.py) 接入 `LocalAudioTranscriber`，开启 CUDA 免费推理并保留 `[大笑]/[唱歌]/[叹气]/[开心]` 原生标签写入 `speech` |
| **P0** | **2. 节奏感与「呼吸感」引擎** | 弹幕流速 + 音频峰值瞬时唤醒 `watch_live()`；被主播念名/回应的有界短冷却快速通道；读空气元数据提示 |
| **P0** | **3. 跨场长期记忆与看播日记** | 新增 `watch_memory.py`（`.runtime/data/watch-room-memory.json`）与 MCP 工具 `remember_live`，零额外 API 费沉淀主播梗库、Flag 与看播日记 |
| **P1** | **4. 时序视觉理解（3 连拼图）** | 帧差爆表时拼接 `T-4s → T-2s → NOW` 低分三连画写入单帧，让视觉模型看懂翻车/高光因果 |
| **P1** | **5. 内部情绪槽与原生语态** | 场次内 `energy / excitement / touching` 状态机驱动语气与送礼仪式感，配合房间表情短码与反“客服腔”守则 |
| **P2** | **6. 副屏碎碎念、逛播与反馈闭环** | 新增 `whisper_to_owner` 私密吐槽通道（桌宠/副屏）；受控关注列表逛播（切房关送礼）；弹幕被翻牌反馈追踪 + CLI/Ollama 免费试聊 |

👉 查看完整待办清单、数据结构设计与验收标准：[**ROADMAP.md**](ROADMAP.md)

---

## 项目目录结构

```text
live-ai-viewer/
├── README.md                            # 项目首页展示与总览（简体中文）
├── README.en.md                         # 英文版 README（English）
├── ROADMAP.md                           # 迈向真正 AI 观众的待办清单与技术方案（CLI+API 双主力）
├── 启动工作台.cmd                        # Windows 桌面工作台一键启动入口
├── pyproject.toml                       # Python 打包配置、依赖分组与 pytest/ruff 设置
├── LICENSE                              # MIT 开源协议
├── configs/
│   └── personas/default.example.md      # 默认「小橘」人设模板（受 SHA-256 校验）
├── .deployment/                         # Windows 启动脚本、MCP 代理与 Playwright/Edge 采集
│   ├── start-local-viewer.py            # 同步 MCP 配置并启动 127.0.0.1:8765 桌面工作台
│   ├── watch-mcp.py                     # live_companion stdio MCP 服务（watch/reply/gift）
│   ├── agy-companion-settings.json      # Antigravity 最小权限基础模板
│   └── reader/                          # 无头 Edge 画面/弹幕/静音音频采集与控件交付测试
├── src/live_ai_viewer/                  # 精简 Python 核心包
│   ├── cli.py / server_cli.py           # 桌面工作台 CLI 与私有数据目录校验
│   ├── config.py                        # 基础配置模型
│   ├── core/                            # 事件结构与时间边界校验
│   ├── perception/                      # SenseVoiceSmall ONNX 与 Silero VAD 语音切片基座
│   ├── server/                          # 桌面陪看核心（watch / watch_api_runner / watch_media /
│   │                                    #   watch_delivery / watch_personas / watch_sandbox /
│   │                                    #   watch_sessions / watch_owner_message / watch_audio_queue /
│   │                                    #   watch_cli_catalog / watch_model_catalog / companion /
│   │                                    #   hidden_client / cli_console / http_api / private_state / web_ui）
│   └── web_dist/                        # 预构建前端静态资源（随包附带）
├── web/                                 # React + TypeScript + Vite 桌面前端源码与单测
├── tests/                               # Python 桌面陪看、安全边界、私有 ACL 与 SenseVoice 单测
├── docs/                                # 精简文档中心
│   ├── README.md                        # 文档导航索引
│   ├── quickstart-windows.md            # Windows 桌面工作台详细上手指南
│   ├── local-models.md                  # SenseVoiceSmall / Silero VAD 权重校验参考
│   ├── contributing.md                  # 开发与离线验收说明
│   ├── assets/                          # README 配图资源
│   └── reports/                         # 历史阶段交接、审查与升级归档
├── 陪看助手/                             # （运行期自动生成，已忽略提交：CLI 工作区与按机器生成的 MCP 配置）
└── .runtime/                            # （运行期私有目录，已忽略提交：登录态/账本/密钥/会话）
```

---

## 开发测试与离线框架

以下回归使用合成页面、合成音频与本机回环测试服务，不连接 B 站或外部模型，也不会消费。首次安装依赖可能需要联网；工作台里的「模拟直播试聊」是实际模型调用，不属于离线回归。

### 1. Python 单元测试与代码检查
```powershell
python -m pip install -e ".[dev,server]" numpy Pillow
python -m ruff check src tests .deployment
python -m pytest -q -rs
```

### 2. 前端单测、类型检查与构建
首次开发前端时运行 `npm.cmd --prefix web ci --ignore-scripts --no-audit --no-fund`，构建会自动更新 `src/live_ai_viewer/web_dist/`：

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

### 3. 无头 Edge 浏览器控件与体检回归
```powershell
node --test .deployment/reader/room-proof.test.mjs
node .deployment/reader/outputs.test.mjs
node .deployment/reader/watch-desk.test.mjs
```

> 离线检查工作流参见 [.github/workflows/ci.yml](.github/workflows/ci.yml)。

---

## 隐私说明与开源协议

- **切勿分享 `.runtime/` 与 `陪看助手/`**：其中包含独立 Edge 登录态、运行桥接令牌、SQLite 电池账本、会话记忆、自定义人设库、API 密钥及临时截图帧。
- **平台合规核对**：开启真实互动前，请核对 [B 站直播服务协议](https://live.bilibili.com/p/html/live-app-help/index.html) 与 [开放平台礼物事件说明](https://openhome.bilibili.com/doc/4/c7b549c9-d5d6-0331-b510-465ed4107e01)。
- **开源协议**：本项目基于 [MIT License](LICENSE) 开源。
