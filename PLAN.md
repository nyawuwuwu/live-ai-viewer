# `live-ai-viewer` 精确工程施工计划书（Codex 执行版 v3）

## 1. 项目定位、模块化原则与硬约束

- **项目名称**：`live-ai-viewer`（包名 `live_ai_viewer`，开源协议 **MIT License**）
- **核心定位**：一个**平台无关、高度模块化**的开源直播 AI 观众框架与感官/风控中间件。**当前仅实现离线回放（`mock`）与 B 站（`bilibili`）插件**，核心层（事件、感知、记忆、风控、决策、API、MCP、GUI）与具体平台解耦，后续扩展抖音、YouTube 只需在 `platforms/` 下新增插件目录并注册。
- **首轮验证核心目标**：先在离线环境下跑通**“建议与执行分离”的最小闭环**——证明 AI 能基于直播上下文准确判断“何时沉默、何时提出弹幕建议、说什么”，且真实发送次数恒为 `0`；通过后再按阶段依次解锁 B 站只读、视听感知（全模态直通 / ASR+视觉）、MCP 会话绑定、Web GUI 与受控实发。

### Codex 省 Token 施工协议（必须严格遵守）

1. **按 Task 粒度推进**：每次只执行用户指定的 Milestone/Task，只读取当前 Task 涉及的文件，禁止全仓扫盘或重构已通过测试的旧模块。
2. **严禁擅自改名**：严格使用本文档锁定的目录名、文件名、类名、字段名、配置键名与 API 路径。
3. **精准验证**：单 Task 只跑对应单测（如 `pytest tests/test_safety_gate.py`）；仅在 Milestone 结束时跑一次 `ruff check . && pytest`。
4. **不做过度设计**：不为未实现的抖音/YouTube 编写空壳代码，只遵守 `platforms/base.py` 平台无关接口。

### 系统级 7 条硬约束

1. **建议与执行彻底分离（Proposal vs. Execution）**：决策层与外部 Agent 只产出**动作建议（`ActionProposal`）**；是否真正执行由独立的人类权限配置与 `SafetyGate` 决定。**`dry_run`、实发开关、预算上限、礼物白名单只能由人类通过本地配置文件或本地 Web GUI 修改**，MCP 与 Agent 侧禁止提供任何放宽权限的接口（最多允许单向收紧 `request_pause()`）。
2. **不可信输入隔离（防 Prompt Injection）**：直播弹幕、SC、礼物名、ASR 转写、历史记忆全部属于**不可信输入数据（Untrusted Data）**，在 Prompt 中显式标记隔离，绝不允许改变权限、开关或风控参数。
3. **写操作零自动重试（资金安全）**：SQLite 本地扣预算不等于远端只执行一次。所有外部写操作必须走状态机 `PENDING -> CONFIRMED | FAILED | UNKNOWN_TIMEOUT`；一旦网络超时或结果未知进入 `UNKNOWN_TIMEOUT`，**严禁自动重试**（尤其是送礼），预算保守按“已占用（reserved）”计入当日额度，等待人工核对。
4. **开源许可证合规**：严禁将无明确许可证或 GPL 协议的第三方平台库源码复制到本仓库。B 站只读监听默认采用 MIT 协议的 `blivedm`，后续写入模块严格隔离，外部仓库仅允许作为可选插件按环境变量路径动态加载。
5. **零凭据入库与前端脱敏**：`.env`、`session.json`、`cookies.txt`、`data/` 写入 `.gitignore`；配置读取接口返回给前端的所有 API Key / Cookie 必须脱敏掩码。
6. **平台无关数据类型与显式能力声明**：核心模型统一使用 `platform: str`、`room_id: str`、`user_id: str`、`gift_id: str`、`currency: str`；`PlatformCapabilities` 与 `ModelCapabilities` 的所有 `supports_*` 字段默认均为 `False`，必须由具体实现显式声明。
7. **防自回声与运行时省 Token**：过滤 `user_id == adapter.self_user_id` 的消息；冷却期内普通刷屏直接丢弃（零 LLM 调用），但保留最多 1 条未过期的重要触发（SC / 点名 / 导演指令）；`omni_direct` 模式下仅在 VAD 检出人声时切音频，静默期零音视频 Token 消耗。

## 2. 技术栈与可选依赖组（`pyproject.toml`）

| 分层 | 技术选型 | 所属依赖组 |
| :--- | :--- | :--- |
| 运行时与包管理 | Python 3.11+、`uv`、`pyproject.toml` | core |
| 配置、校验与日志 | `pydantic>=2.8`、`pydantic-settings>=2.4`、`pyyaml`、`structlog` | core |
| 网络与持久化 | `httpx>=0.27`、`aiosqlite>=0.20` | core |
| 通用大模型客户端 | `openai>=1.40`（兼容 DeepSeek/Qwen/OpenAI/OpenRouter/Ollama） | core |
| Gemini 原生全模态 | `google-genai>=1.0` | optional: `gemini` |
| B 站平台插件 | `blivedm`（MIT） | optional: `bilibili` |
| 视听感知管线 | `sherpa-onnx`、`numpy`、`pillow`（系统依赖 `ffmpeg`） | optional: `media` |
| 服务端与 Agent 接入 | `fastapi>=0.115`、`uvicorn>=0.32`、`mcp>=1.2`（FastMCP） | optional: `server` |
| 内置 Web GUI | React 18 + TypeScript + Vite + Tailwind CSS | `web/package.json` |
| 开发与 CI | `pytest`、`pytest-asyncio`、`ruff`、`mypy` | dev |

## 3. 模块化仓库目录结构

```text
live-ai-viewer/
├── pyproject.toml
├── .gitignore
├── .env.example
├── README.md
├── configs/
│   ├── config.example.yaml
│   ├── rules.example.yaml
│   └── personas/
│       └── default.example.md
├── skills/
│   └── live-ai-viewer/
│       └── SKILL.md
├── web/
│   ├── package.json
│   └── src/
│       ├── api/client.ts
│       └── pages/
│           ├── Dashboard.tsx
│           ├── ModelPerception.tsx
│           ├── PersonaStudio.tsx
│           ├── SafetyBudget.tsx
│           └── Integrations.tsx
├── src/live_ai_viewer/
│   ├── __init__.py
│   ├── cli.py                      # replay | run | ui | serve-api | serve-mcp
│   ├── config.py                   # AppConfig / RulesConfig 加载、脱敏与热重载
│   ├── core/
│   │   ├── events.py               # 平台无关感知事件模型
│   │   ├── actions.py              # ActionProposal（建议）与 ActionExecutionRecord（执行记录）
│   │   ├── bus.py                  # asyncio EventBus
│   │   ├── context_window.py       # 滑动窗、连击礼物合并、自回声过滤、增量摘要
│   │   └── watchdog.py             # 上下播守护（轮询、自动进房、下播归档待机）
│   ├── platforms/                  # 【平台插件层】未来扩展 douyin/youtube 只在此新增子目录
│   │   ├── base.py                 # LivePlatformAdapter / PlatformCapabilities / GiftSpec / SendResult
│   │   ├── registry.py             # PlatformRegistry
│   │   ├── mock/
│   │   │   ├── __init__.py
│   │   │   └── adapter.py          # MockPlatformAdapter（JSONL 回放，支持严格可复现模式）
│   │   └── bilibili/
│   │       ├── __init__.py
│   │       ├── adapter.py          # BilibiliPlatformAdapter（M2 先实现授权只读监听）
│   │       ├── rest_client.py      # 房间状态/播放流/礼物表只读接口；写接口在 M6 显式启用
│   │       └── external_bridge.py  # 可选：按 BILIBILI_APIS_PATH 动态加载外部写插件
│   ├── perception/                 # 【视听感知层】平台无关，仅消费 stream_url
│   │   ├── base.py                 # PerceptionPayload / AudioChunk / ImageChunk
│   │   ├── media_pipeline.py       # 单条常驻 ffmpeg（16kHz PCM 环缓冲 + 定时内存 JPEG）
│   │   ├── audio_slicer.py         # Silero VAD 人声检测与 WAV 切片（时长完全由配置控制）
│   │   ├── asr_sensevoice.py       # SenseVoiceSmall int8 本地转写
│   │   └── vision_sampler.py       # 帧缩放（<=640px）与像素帧差过滤
│   ├── decision/                   # 【决策建议层】只产出 ActionProposal，无写权限
│   │   ├── capabilities.py         # ModelCapabilities（显式声明音频/视觉/结构化输出能力）
│   │   ├── persona.py              # 人设加载与不可信输入隔离 Prompt 组装
│   │   ├── llm_client.py           # FakeLLMClient + OpenAI 兼容 + Gemini 原生 + 能力校验与降级
│   │   ├── trigger.py              # 混合触发器（去抖 + 冷却 + 保留 1 条带 TTL 重要触发）
│   │   └── engine.py               # Standalone 自主决策引擎
│   ├── safety/                     # 【硬风控与审计层】
│   │   ├── ledger.py               # SQLite 账本（proposals / executions / daily_counters）
│   │   └── gate.py                 # SafetyGate（Proposal-Only / DRY_RUN / 冷却 / 去重 / 白名单 / 零重试）
│   ├── memory/
│   │   └── store.py                # SQLite 单场与跨场次记忆（按 platform+room_id 隔离）
│   ├── server/                     # 【开放服务与 Agent 绑定层】
│   │   ├── service.py              # ViewerService（唯一协调入口）
│   │   ├── session_binding.py      # 外部 Agent 会话绑定、排他锁、租约续期、导演指令队列
│   │   ├── http_api.py             # FastAPI REST + WebSocket/SSE + 托管 web_dist
│   │   ├── webhook_pusher.py       # Webhook 主动推送
│   │   └── mcp_server.py           # FastMCP Server（只读 + 提交建议/受控执行，无权改风控）
│   └── web_dist/
└── tests/
    ├── fixtures/sample_events.jsonl
    ├── test_platform_registry.py
    ├── test_context_window.py
    ├── test_safety_gate.py
    ├── test_watchdog.py
    ├── test_trigger.py
    ├── test_decision_engine.py
    ├── test_replay_determinism.py
    ├── test_media_perception.py
    ├── test_http_api.py
    └── test_mcp_server.py
```

## 4. 锁定核心接口契约（已修正全部隐患）

### 4.1 平台能力与插件契约（`platforms/base.py`）

所有 `supports_*` **默认全部为 `False`**，由具体插件显式声明：

```python
class PlatformCapabilities(BaseModel):
    platform: str
    supports_read_events: bool = False
    supports_message_send: bool = False
    supports_gift_send: bool = False
    supports_super_chat: bool = False
    supports_stream_url: bool = False
    max_message_length: int = 20
    currency: str = "CNY"

class LivePlatformAdapter(Protocol):
    capabilities: PlatformCapabilities
    self_user_id: str | None
    async def connect(self, room_id: str) -> None: ...
    async def disconnect(self) -> None: ...
    def events(self) -> AsyncIterator[LiveEvent]: ...
    async def get_room_status(self, room_id: str) -> RoomStatusEvent: ...
    async def get_stream_url(self, room_id: str) -> str | None: ...
    async def get_room_gifts(self, room_id: str) -> list[GiftSpec]: ...
    async def send_message(self, room_id: str, text: str) -> SendResult: ...
    async def send_gift(self, room_id: str, gift_id: str, count: int) -> SendResult: ...
```

### 4.2 模型能力显式声明（`decision/capabilities.py`）

不假定任意 `openai_compat` 端点支持图片、音频或 Structured Outputs：

```python
class ModelCapabilities(BaseModel):
    supports_vision: bool = False
    supports_audio: bool = False
    supports_structured_output: bool = False
```

- 当 `supports_structured_output=False` 时，自动使用 JSON 格式指令 + 严格提取器 + Pydantic 校验，解析失败降级为 `SilenceProposal`。
- 当 `perception.mode == "omni_direct"` 且 `supports_audio=False` 时，启动阶段直接报清晰配置错误（或按 `fallback_to_asr: true` 显式降级）。

### 4.3 建议与执行分离模型（`core/actions.py`）

- **建议模型（`ActionProposal`，决策层与外部 Agent 唯一可产出对象）**：
  - `SilenceProposal(proposal_type="silence", reason: str)`
  - `MessageProposal(proposal_type="send_message", text: str, reason: str)`
  - `GiftProposal(proposal_type="send_gift", gift_id: str, count: int, reason: str)`
- **执行审计记录（`ActionExecutionRecord`，由 `SafetyGate` 写入 SQLite）**：
  - `execution_id: str`（幂等键）、`platform: str`、`room_id: str`、`proposal: ActionProposal`
  - `status`: `"PROPOSAL_ONLY" | "DRY_RUN" | "BLOCKED" | "PENDING" | "CONFIRMED" | "FAILED" | "UNKNOWN_TIMEOUT"`
  - `block_reason: str | None`、`reserved_amount: float`、`created_at: float`、`updated_at: float`
  - **零重试规则**：当 Adapter 调用发生网络超时或返回不确定结果时，状态置为 `UNKNOWN_TIMEOUT`，`reserved_amount` 保持计入当日已用预算，**严禁自动重试**，并写入告警日志供人工核对。

### 4.4 冷却期高优触发保留机制（`decision/trigger.py`）

- 触发分级：
  - **普通事件**：一般弹幕、免费小礼物连击 -> 冷却期内直接丢弃，不唤起模型。
  - **高优事件**：SC（`SuperChatEvent`）、被点名/提及 AI 昵称（`mention_keywords`）、人工导演指令（`human_steer`）、主播刚问完问题（ASR 句尾） -> **冷却期内不丢弃**，而是合并保存在单个槽位 `pending_priority_trigger` 中，附带 `priority_ttl_sec`（默认 `30s`）。
- 冷却倒计时归零瞬间，若 `pending_priority_trigger` 存在且未过期，立即触发一次决策并清空槽位；过期则自动清理。

### 4.5 配置文件关键字段锁定

- **`configs/config.example.yaml`**：
  - `runtime.mode`: `"standalone" | "agent_bridge" | "hybrid"`
  - `target.platform`: `"mock"`（默认安全）或 `"bilibili"`，`target.room_id`: `"demo_room"`，`target.persona`: `"default"`
  - `trigger.mention_keywords`: `list[str]`（AI 昵称列表）、`trigger.debounce_sec`: `2.5`、`trigger.heartbeat_sec`: `60.0`、`trigger.priority_ttl_sec`: `30.0`
  - `perception.mode`: `"text_only" | "asr_plus_vision" | "omni_direct"`
  - `perception.vision_enabled`: `false`、`perception.frame_interval_sec`: `4.0`、`perception.frame_diff_threshold`: `0.06`
  - `perception.vad_min_clip_sec`: `2.0`、`perception.vad_max_clip_sec`: `12.0`、`perception.vad_silence_ms`: `700`（所有文档与代码统一读这两个字段，严禁硬编码时长）
  - `llm.provider`: `"fake" | "openai_compat" | "gemini_native"`、`llm.base_url`、`llm.model`、`llm.api_key_env`、`llm.capabilities`（`ModelCapabilities`）
  - `server.host`: `"127.0.0.1"`、`server.port`: `8765`、`server.api_token_env`、`server.agent_webhook_url`
- **`configs/rules.example.yaml`**（仅人类可改，Agent 只读）：
  - `execution_mode`: `"proposal_only" | "dry_run" | "live"`（首版默认 `"proposal_only"`，彻底阻断任何真实调用）
  - `enable_message`: `false`、`enable_gift`: `false`
  - `min_message_interval_sec`: `60`、`max_daily_messages`: `60`、`dedup_window_size`: `10`、`dedup_similarity_threshold`: `0.8`
  - `blocked_patterns`: `list[str]`
  - `allowed_gift_ids`: `dict[str, list[str]]`
  - `max_single_gift_amount`: `1.0`、`max_daily_gift_amount`: `5.0`、`min_gift_interval_sec`: `300`、`circuit_breaker_sec`: `600`

### 4.6 对外接口权限边界（MCP vs. 人类 Web GUI）

- **MCP Tools（`server/mcp_server.py`，Agent 侧，严禁放宽风控权限）**：
  - 会话绑定与自治：`bind_agent_session`、`unbind_agent_session`、`wait_for_live_event`（默认 `timeout_sec=40`，自动续租并支持 `human_steer` 唤醒）
  - 感知读取：`join_room`、`leave_room`、`get_live_context`、`get_latest_frame`、`get_latest_audio_clip`、`list_allowed_gifts`
  - 提交建议（由 `SafetyGate` 决定仅记录还是受控执行）：`submit_message_proposal`、`submit_gift_proposal`
  - 状态与记忆：`get_safety_status`、`request_pause`（仅允许单向暂停，不可解除暂停或关闭 `dry_run`）、`get_memory_summary`、`save_memory_note`
- **人类专属控制面（本地 Web GUI / 受 Token 保护的本地 HTTP API）**：
  - 只有通过本地配置文件或 Web GUI 才能修改 `execution_mode`、`enable_message`、`enable_gift`、预算上限、礼物白名单、暂停恢复、以及强制解绑外部 Agent（`DELETE /v1/agent/binding`）和发送导演指令（`POST /v1/agent/steer`）。

## 5. 分阶段精确任务单（按审核后的务实顺序重排）

### Phase 1（Milestone 0 + Milestone 1）：离线建议闭环与首轮硬验收（立即开工）

本阶段**不联网、不接 B 站、不发真实消息、不送礼**，先用最低成本验证核心决策、触发器与审计闭环。

- **T0.1 脚手架与配置模型**：`pyproject.toml`、`.gitignore`、`.env.example`、`configs/*.example.*`、`config.py`。
- **T0.2 平台无关模型与注册表**：`core/events.py`、`core/actions.py`、`core/bus.py`、`platforms/base.py`（所有 `supports_*` 默认 `False`）、`platforms/registry.py`。
- **T0.3 滑动窗、连击聚合与上下播守护**：`core/context_window.py`（60s 滑动窗、5s 连击合并、自回声过滤、`build_delta_summary`）、`core/watchdog.py`。
- **T0.4 SQLite 审计账本与硬风控闸门**：`safety/ledger.py`、`safety/gate.py`（实现 `proposal_only`、`dry_run`、状态机含 `UNKNOWN_TIMEOUT` 零重试、冷却、去重、禁用词、动态读取 `max_message_length`）、`memory/store.py`。
- **T1.1 Mock 回放适配器与夹具**：`platforms/mock/adapter.py`、`tests/fixtures/sample_events.jsonl`（包含普通刷屏弹幕、连击礼物、SC、点名 AI 昵称、自回声弹幕、上下播事件）。
- **T1.2 模型能力声明、人设隔离与触发器**：`decision/capabilities.py`、`decision/persona.py`（不可信输入隔离标记）、`decision/llm_client.py`（含确定性 `FakeLLMClient`）、`decision/trigger.py`（普通刷屏冷却丢弃 + 高优触发单槽保留防吞掉）、`decision/engine.py`、`cli.py`（`live-ai-viewer replay`）。

#### Phase 1 四条硬验收标准（必须全部通过才能进入 Milestone 2）

1. **离线可跑**：断网环境下 `ruff check . && pytest tests/test_platform_registry.py tests/test_context_window.py tests/test_watchdog.py tests/test_safety_gate.py tests/test_trigger.py tests/test_decision_engine.py tests/test_replay_determinism.py` 全绿。
2. **防刷屏省 Token**：回放密集普通弹幕时，`FakeLLMClient` 调用次数严格受冷却与去抖约束，不随弹幕条数线性暴涨。
3. **不漏重要点名**：在冷却期内注入被点名弹幕或 SC，验证不会直接丢弃，冷却结束后立即触发一次决策。
4. **可复现且零实发**：对同一份 `sample_events.jsonl` 连续跑两次 `replay`，产出的提案序列与 SQLite 审计记录完全一致，且 `MockPlatformAdapter` 真实发送计数恒为 `0`。

### Milestone 2：B 站授权只读接入（只读验证，暂不接写入）

- **T2.1 B 站只读适配器**：`platforms/bilibili/adapter.py`、`platforms/bilibili/rest_client.py`（仅实现只读接口：房间状态、播放流、礼物表，显式声明 `supports_read_events=True, supports_super_chat=True, supports_stream_url=True, supports_message_send=False, supports_gift_send=False`）。
- **T2.2 事件映射单测与实房只读运行**：完整解析 `DANMU_MSG`、`SEND_GIFT`、`COMBO_SEND`、`SUPER_CHAT_MESSAGE`、`GUARD_BUY`，扩展 `cli.py run`。
- **验收**：单测覆盖所有 B 站事件字段映射；公开直播间 `--execution-mode proposal_only` 连续运行 30 分钟稳定产出弹幕建议/沉默日志，真实发送次数为 `0`。

### Milestone 3：统一视听感知管线（本地 ASR + 视觉抽帧 + 全模态直通）

- **T3.1 常驻 `ffmpeg` 与配置驱动的 VAD 切片**：`perception/base.py`、`perception/media_pipeline.py`、`perception/audio_slicer.py`（切片上下限严格读 `vad_min_clip_sec` / `vad_max_clip_sec`）。
- **T3.2 本地 ASR、帧差过滤与多模态路由**：`perception/asr_sensevoice.py`、`perception/vision_sampler.py`；在 `llm_client.py` 中接通 `openai_compat` 与 `gemini_native` 并按 `ModelCapabilities` 校验能力。
- **验收**：`pytest tests/test_media_perception.py` 全绿（用本地音视频样本验证 VAD 切片、转写、帧差过滤、全模态与 ASR 双路径切换）。

### Milestone 4：开放服务层、MCP 会话绑定与 Agent Skill

- **T4.1 统一服务层与会话绑定**：`server/service.py`、`server/session_binding.py`（排他绑定、心跳续租、超时自动解绑、GUI 导演指令队列）、`server/webhook_pusher.py`。
- **T4.2 FastAPI 与 FastMCP Server**：`server/http_api.py`、`server/mcp_server.py`（仅暴露只读、提交建议与 `request_pause`，无权改 `dry_run`/预算）、`skills/live-ai-viewer/SKILL.md`、扩展 `cli.py serve-api | serve-mcp`。
- **验收**：`pytest tests/test_http_api.py tests/test_mcp_server.py` 全绿（覆盖排他绑定、超时解绑、导演指令即时唤醒、以及 Agent 无法越权修改 `execution_mode` 或预算）。

### Milestone 5：内置 Web 图形化控制台（人类配置与权限面）

- **T5.1 前端工程与 5 大页面**：`web/`（Dashboard 含绑定状态条与导演指令框、ModelPerception、PersonaStudio、SafetyBudget 含按平台勾选礼物白名单与 `UNKNOWN_TIMEOUT` 人工核对入口、Integrations 含一键复制 Antigravity MCP 配置）构建到 `src/live_ai_viewer/web_dist/`；扩展 `cli.py ui`。
- **验收**：`cd web && npm install && npm run build` 零报错；浏览器在 `mock` 模式下完整走通全部 5 页功能。

### Milestone 6：受控实发模块、开源文档与 CI

- **T6.1 B 站受控写入与可选外部桥接**：在 `platforms/bilibili/rest_client.py` 与 `external_bridge.py` 中按显式人工授权开放 `send_message` 与 `send_gift`，完整验证 `PENDING -> CONFIRMED | FAILED | UNKNOWN_TIMEOUT` 零重试逻辑。
- **T6.2 文档与 CI**：完善 `README.md`（安全合规声明、快速上手、Antigravity MCP 接入、新增平台插件指南）与 `.github/workflows/ci.yml`（Python `ruff` + `pytest` + 前端 `vite build`）；人工完成小号低流量实盘灰度。

## 6. 给 Codex 的 Phase 1 开工指令

保存本文件为仓库根目录 `PLAN.md` 后，直接对 Codex 发送：

> 已按你的三点审阅意见更新 `PLAN.md` 至 v3：拆开了 `ActionProposal` 与 `ActionExecutionRecord` 并移除 Agent 放宽权限的入口，账本加入 `UNKNOWN_TIMEOUT` 零重试保护，修正了 `supports_*` 默认值、配置驱动音频时长、冷却期保留 1 条高优触发和 `ModelCapabilities` 显式声明。
> 请严格遵守“Codex 省 Token 施工协议”，本次**仅执行 Phase 1（T0.1–T1.2）**，跑通 Phase 1 的 4 条硬验收标准，完成后只汇报新增文件列表与测试结果摘要，等我确认后再进入 Milestone 2。
