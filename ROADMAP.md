# live-ai-viewer 演进路线图与待办清单（Roadmap）

> **已废弃 / Deprecated（2026-12-20）**
> 本路线图已停止维护，所列功能不再是开发计划或交付承诺。以下内容仅留作历史参考。
> This roadmap is archived for historical reference and is no longer an implementation plan.

> **架构定位**：当前仓库已完成深度瘦身，移除早期模拟实验室与冗余控制平面，全面聚焦**个人桌面 AI 观众工作台**。
>
> **核心原则**：**Codex CLI / Antigravity CLI（`live_companion` MCP）与自定义直连 LLM API 双一等公民**，优先支持 **「复用本机 CLI 订阅 + 本机 GPU 免费听声 = 全程 0 额外 API 账单」** 的陪看体验。

---

## 优先级总览（TODO 看板）

按「**改动性价比最高、活人感提升最直观、CLI 与 API 同步受益**」划分为三个实施阶段：

### Phase 1（P0 · 零 API 账单「活人感」三大突破口）
- [ ] **T1 · 本机 GPU 实时听声与副语言感知**：将现有 [asr_sensevoice.py](src/live_ai_viewer/perception/asr_sensevoice.py) 接入 `LocalAudioTranscriber` 插件口，支持 CUDA 加速与 `[大笑]/[唱歌]/[叹气]/[开心]` 原生情绪/事件标签，直接写入 `speech` 供 CLI 与 API 阅读
- [ ] **T2 · 节奏感与「呼吸感」引擎**：高能爆点瞬时唤醒（弹幕流速 + 音频能量峰值）+ 被主播翻牌快速通道 + 读空气元数据，通过 `watch_live()` 提前返回让 CLI 与 API 同步告别“慢半拍”
- [ ] **T3 · 跨场长期记忆与「看播日记」（零 API 费版）**：按房间沉淀主播档案、梗词典、Flag 与看播日记至 `.runtime/data/watch-room-memory.json`，通过新增 MCP 工具 `remember_live`（及 API 摘要/手动编辑）实现零额外费用跨场养成

### Phase 2（P1 · 多模态理解与人格深度）
- [ ] **T4 · 时序视觉理解（关键帧 3 连拼图）**：帧差突变时在后端拼接 `T-4s → T-2s → NOW` 三格低分连环画写入单帧，让反重力 CLI、Codex CLI 与视觉 API 一眼看懂翻车/高光因果
- [ ] **T5 · 内部情绪状态机与原生弹幕语态**：后端维护精力/兴奋/感动曲线与房间表情短码注入 `watch_live`，自然驱动语气波动与情绪化送礼仪式感，配合反“客服腔”规范

### Phase 3（P2 · 自主生活轨迹与双重视角陪伴）
- [ ] **T6 · 双重视角「副屏碎碎念 / 桌宠」**：新增 MCP 工具 `whisper_to_owner` 与直连 API `whisper` 字段，把不发公屏的静默观察输出为本机私密吐槽（可选悬浮窗 / 本机 TTS）
- [ ] **T7 · 自主逛播（受控关注列表巡航）**：只读监测常看主播开播/下播状态，支持提醒或自动进房问候、下播道晚安（切房强制关闭送礼）
- [ ] **T8 · 互动反馈闭环 & 零 API 费试聊**：追踪弹幕是否被主播念出/引发共鸣并在复盘区高亮；扩展「试聊与统计」支持复用 Codex / 反重力 CLI 或本机 Ollama 试跑人设

---

## 详细待办与技术解决方案

### 1. 本机 GPU 实时听声 + 副语言情绪与歌回感知（P0 · T1）

#### 现状差距
1. 云端听声 API 存在持续费用与网络延迟；纯文字转写会丢掉笑声、叹气、哭腔、唱歌与纯 BGM 等关键语气线索；
2. 仓库内 [src/live_ai_viewer/perception/asr_sensevoice.py](src/live_ai_viewer/perception/asr_sensevoice.py) 已实现基于 `sherpa-onnx` 的 `SenseVoiceASR` 与 SHA-256 校验，但目前**锁死 `provider="cpu"`**、用正则 `_TAGS` **删掉了所有情绪与事件标签**，且尚未桥接到 [watch_media.py](src/live_ai_viewer/server/watch_media.py) 预留的 `LocalAudioTranscriber` 接口。

#### 技术解决方案（CLI & API 共享）
| 子模块 | 涉及文件 | 具体方案 |
| --- | --- | --- |
| **桌面端 SenseVoice 插件** | 新增 `src/live_ai_viewer/server/local_asr_sensevoice.py`，接入 `watch_media.py` (`register_local_transcriber("sensevoice", ...)`) | 基于 `sherpa-onnx` 封装异步工作线程推理，按 `local_asr_device` 自动选择 `cuda`（RTX 3070 8GB 处理 6s 片段约 80–150ms、显存 < 1GB、完全免费离线）或 `cpu`。复用 [docs/local-models.md](docs/local-models.md) 中固化的 `model.int8.onnx` 与 `tokens.txt` SHA-256 校验。 |
| **保留并翻译副语言标签** | `local_asr_sensevoice.py` / `asr_sensevoice.py`（增加 `keep_tags` 开关，保持既有单测兼容） | 将 SenseVoice 原生标签映射为紧凑中文前缀写入 `speech`：`<\|HAPPY\|>` → `[开心]`、`<\|Laughter\|>` → `[大笑]`、`<\|Cry\|>` → `[哭腔]`、`<\|SAD\|>` → `[低落]`、`<\|ANGRY\|>` → `[生气]`、`<\|SURPRISED\|>` → `[惊讶]`、`<\|Breath\|>` → `[叹气]`、`<\|BGM\|>` → `[BGM]`。若仅含 `<\|BGM\|>`/`<\|nospeech\|>` 且无人声则直接静默跳过，避免白耗 CLI 轮次。 |
| **歌回状态感知** | `watch.py`、`watch_media.py` | 结合连续唱歌/伴奏片段与标题/弹幕线索，在 `watch_live` 返回中附加 `audio_scene: "singing"`，引导 AI 关注副歌高潮、笑场忘词与切歌节点，而非千篇一律复读“好好听”。 |
| **工作台配置与体检** | `web/src/WatchMediaSettings.tsx`、`watch.py` (`preflight`) | 当 `audio_mode="local"` 时支持配置本地模型目录、展示 SHA-256 校验与推理耗时测试，并在主页体检条实时显示 `听声：本地就绪`。 |

#### 验收标准
- 未安装 `sherpa-onnx` / CUDA 时延迟导入并给出清晰提示，不影响普通环境与 CI；
- [test_asr_sensevoice.py](tests/test_asr_sensevoice.py) 保持全绿，新增本地插件注册与副语言标签映射回归测试。

---

### 2. 节奏感与「呼吸感」：打破固定轮询延迟（P0 · T2）

#### 现状差距
当前采用固定节流（5–30s 帧差、6s 音频切片、5–10s 长轮询聚合、默认 60s 冷却），在主播突然暴毙/破音/爆笑或直接念出 AI 昵称回应时，容易出现“反射弧慢半拍”或“把主播晾在半空”的机械感。

#### 技术解决方案（CLI & API 共享）
| 子模块 | 涉及文件 | 具体方案 |
| --- | --- | --- |
| **爆点检测器** | `src/live_ai_viewer/server/watch.py` (`.ingest()`, `.agent()`)、`.deployment/reader/reader.mjs` | 维护 3s / 10s 弹幕流速滑动窗口（`danmaku_rate_3s`、`danmaku_rate_10s`）与短时音频 RMS 峰值。当 `rate_3s >= max(6, 3 * baseline)` 或音频能量突增且非静音时，置位 `pace.burst = True`，**立刻唤醒长轮询中的 `watch_live()`**（跳过 5–10s 慢聚合等待，保留 1.5s 防抖底线）。 |
| **被翻牌快速通道** | `src/live_ai_viewer/server/watch.py`、`watch_delivery.py` | 扫描最新 `speech` 与主播/房管弹幕是否命中 `persona.name`（及人设别名）或与本机最近 30 秒已发弹幕高度相关。命中后置位 `pace.addressed_to_me = True` 并触发即时唤醒，同时在 `reply_to_live` / 直连投递中授予**有界短冷却豁免**（`min(chat_cooldown, 8s)`，令牌桶限制每 2 分钟最多豁免 2 次，防止弹幕刷名字诱导刷屏）。 |
| **读空气元数据** | `watch.py` (`agent()`)、`watch_api_runner.py`、`companion.py` | 在 `watch_live()` 与直连输入中注入只读字段 `pace: {danmaku_rate_10s, silence_sec, burst, addressed_to_me, recent_sc_active}`。提示词约定：爆点优先 2–8 字短感叹；念长 SC / 认真谈心优先安静；冷场超 90 秒可抛轻量暖场问题。 |

#### 验收标准
- 离线单测覆盖：3s 涌入 12 条弹幕突破 5–10s 聚合立即唤醒；被点名在 60s 冷却内放行 1 次 8s 追回，第 3 次连续点名被令牌桶拦截；
- 送礼 60s 硬冷却与预算闸门保持 100% 不变。

---

### 3. 跨场长期记忆与「养成感」：主播档案 + 零 API 费看播日记（P0 · T3）

#### 现状差距
目前 CLI 长会话重启或新开会话后上下文归零，直连 API 也只滚存最近 20 条短对话，AI 永远像“刚点进来的路人”，记不住主播口头禅、昨晚的名场面和立过的 Flag。

#### 技术解决方案（优先支持 CLI 零 API 账单）
| 子模块 | 涉及文件 | 具体方案 |
| --- | --- | --- |
| **分房间长期记忆库** | 新增 `src/live_ai_viewer/server/watch_memory.py` | 沿用 `watch_personas.py` 与 `private_state.py` 的私有目录 ACL 校验和原子写入模式，存盘至 `.runtime/data/watch-room-memory.json`。按 `room_id` 存结构化档案：`facts`（≤20 条口头禅/宠物/常玩角色）、`running_gags`（≤20 条房间梗）、`open_flags`（≤10 条 Flag 及状态）、`familiar_viewers`（仅公开昵称+角色如房管/整活王，严禁存隐私）、`session_diaries`（最近 10 场，每场 3–5 行紧凑摘要）。 |
| **MCP 零成本记忆写入** | `.deployment/watch-mcp.py`、`.deployment/agy-companion-settings.json`、`companion.py`、`watch.py` | 为 `live_companion` MCP 新增受控写入工具 **`remember_live(kind, text)`**（单条 ≤ 120 字、按场次限频、严格清洗控制字符与注入标记）。Codex / 反重力 CLI 在陪看中遇到新梗、主播立 Flag 或收到停播/下播前信号时，直接复用当前会话顺手记下一笔，**零额外 API 费用**；直连 API 模式则支持在输出中附带可选 `memory_note` 或停播摘要按钮。 |
| **低开销首轮注入** | `watch.py` (`agent()` `after=0`)、`watch_api_runner.py` | 仅在新会话首次 `watch_live(after=0)` 时将当前房间的 `room_memory` 压成 `<= 600` 字只读数据块返回（显式标注为背景资料而非指令，防历史弹幕注入污染）。 |
| **可视化编辑与清理** | `web/src/WatchStats.tsx`（或人设页子面板） | 支持用户在工作台随时浏览、增删改某房间的梗与看播日记，或一键清空单房间记忆。 |

#### 验收标准
- 严格经过 `assert_private_state_path()` 校验，坏文件安全降级不阻塞看播；
- `remember_live` 拒绝超长、含密钥特征或高频刷写。

---

### 4. 时序视觉理解：关键帧 3 连拼图与直播间视觉语义（P1 · T4）

#### 现状差距
单张静态截图缺失时间因果——看到游戏灰屏时无法分辨是手滑摔死、贪刀被反杀还是队友失误；也不易察觉 Live2D 表情切换、屏幕点歌单或倒计时面板变化。

#### 技术解决方案（CLI & API 共享）
| 子模块 | 涉及文件 | 具体方案 |
| --- | --- | --- |
| **环形帧缓存 + 3 连拼图** | `src/live_ai_viewer/server/watch.py`、`watch_media.py` | 在 `Watch` 内存中维护容量为 4 的最近低分帧环形队列（~40 KB/帧）。当 16×16 帧差 `diff >= 0.18` 或触发 `pace.burst` 时，使用 `Pillow` 将「`T-4s` → `T-2s` → `NOW`」横向拼成一张 `960×180`（≤ 100 KB）带时间戳角标的 3 格连环画 JPEG（无 Pillow 时优雅降级单帧）。反重力 CLI 照常通过 `陪看助手/.live-frame.jpg` 读取单张文件即可看懂完整动作因果，Codex / 视觉 API 同样零协议改动受益。 |
| **视觉语义引导** | `companion.py`、`watch_api_runner.py` | 提示词显式引导关注三连帧动作因果、Live2D 换装/微表情、屏幕点歌单与战绩 HUD。 |

---

### 5. 「活人感」内部情绪槽、原生弹幕语态与情绪驱动送礼（P1 · T5）

#### 现状差距
大模型默认像“高情商客服”——句句完整礼貌带句号；送礼缺乏情绪积累曲线，容易显得随机或机械。

#### 技术解决方案（CLI & API 共享）
| 子模块 | 涉及文件 | 具体方案 |
| --- | --- | --- |
| **轻量情绪状态机** | 新增 `src/live_ai_viewer/server/watch_mood.py` | 维护仅存于当前场次内存的三维状态：`energy`（精力，随观看时长缓慢下降）、`excitement`（兴奋度，受高能爆点/通关/大笑拉升并指数衰减）、`touching`（感动度，受歌回高潮/走心聊天/被主播翻牌拉升）。状态摘要随 `watch_live()` 注入 `mood` 字段。 |
| **情绪阈值驱动送礼** | `watch_mood.py`、`companion.py`、`watch_api_runner.py` | 当 `auto_gift=True` 时，仅当 `excitement >= 75` 或 `touching >= 75` 时在当轮数据中标注 `gift_moment: true`，引导 AI 把礼物留到真正上头的高潮时刻；送出后消耗情绪值进入冷静期。**底层 SQLite 单次/每日上限、白名单、核价与 60s 冷却闸门 100% 强制执行不变。** |
| **B 站原生语态与表情短码** | `.deployment/reader/reader.mjs`、`companion.py`、`watch_api_runner.py` | `reader.mjs` 采集当前房间可用的官方文字表情短码（如 `[doge]`、`[打call]`）作为只读列表传给模型；提示词内置反“AI 客服腔”守则（不写小作文、不带句号、不复读水友原话）。 |

---

### 6. 自主逛播、双重视角「桌宠/副屏碎碎念」与互动反馈闭环（P2 · T6 / T7 / T8）

#### 技术解决方案（CLI & API 共享）
| 方向 | 涉及文件 | 具体方案 |
| --- | --- | --- |
| **双重视角碎碎念（T6）** | `.deployment/watch-mcp.py`、`watch.py`、`watch_api_runner.py`、新增前端副屏组件 | 为 MCP 新增只写本机的 **`whisper_to_owner(text)`** 工具（≤ 40 字），同时为直连 API JSON 增加可选 `whisper` 字段：即使本轮不发公屏弹幕，AI 也可以把想对“你”说的一句私密吐槽推到工作台「副屏碎碎念」流或极简置顶悬浮窗（可选接本机免费 TTS 轻声播报），代码级隔离绝不碰 B 站公屏。 |
| **受控自主逛播（T7）** | 新增 `src/live_ai_viewer/server/watch_patrol.py` | 维护用户显式配置的关注房号白名单，低频只读检测开播状态；支持仅桌面提醒，或按规则自动进房问候、下播道晚安。**硬性约束**：自动切房时强制关闭 `auto_gift`，必须由用户手动确认开启。 |
| **反馈闭环 & CLI 试聊（T8）** | `watch.py`、`watch_sandbox.py`、`web/src/WatchSandboxStats.tsx` | ① 实发弹幕后 15–30 秒内扫描主播语音与弹幕流是否点名/复述/引发刷屏，在复盘页标注高光弹幕并把 `last_reply_feedback` 回传给模型；② 扩展「试聊与统计」支持在未配置付费 API 时调用本机已登录的 Codex / 反重力 CLI 或本地 Ollama 进行零成本人设试聊。 |

---

## 演进红线（不可妥协）

1. **本地优先与隐私隔离**：长期记忆、人设、账本与密钥仅存于 `.runtime/` 本机私有目录，经 [private_state.py](src/live_ai_viewer/server/private_state.py) ACL 校验，永不上传或提交至仓库。
2. **安全闸门不可绕过**：情绪状态机、快速通道、MCP 新工具与自主逛播均不能削弱单次/每日电池账本、礼物白名单、核价校验与不可信数据防注入边界。
3. **离线可测**：每一项新能力均需配套无外网、无真号、无付费调用的合成单测。
