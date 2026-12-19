# live-ai-viewer 文档中心

本目录汇集 **live-ai-viewer** 的桌面工作台指南、控制平面与 MCP 接入规范、离线评估协议，以及历史里程碑报告。

- 项目总览与快速开始：[README.md](../README.md)
- 演进待办与工程方案（迈向真正的 AI 观众）：[ROADMAP.md](../ROADMAP.md)

---

## 桌面工作台指南

| 文档 | 内容说明 |
| --- | --- |
| [Windows 桌面工作台快速上手](quickstart-windows.md) | 从源码安装、一键启动、登录看播、模型/听声/人设配置与安全开关核对 |
| [图形工作台操作说明](operator-ui.md) | 桌面与离线模拟控制台界面交互、数据目录权限说明与操作边界 |

## 架构、外部 Agent 与平台接入

| 文档 | 内容说明 |
| --- | --- |
| [外部 Agent MCP 接入指南](external-agent-mcp.md) | Codex CLI、Antigravity 与其他 stdio MCP 客户端的安全接入与环境变量隔离 |
| [本地控制平面指南](local-control.md) | `serve-api` / `serve-mcp`、邀请码会话绑定与只读 Agent Bridge 架构 |
| [B 站 Open Live 只读接入](bilibili-readonly.md) | 官方开放平台只读授权校验流程与实房验收边界 |
| [Agent Skill 定义](../skills/live-ai-viewer/SKILL.md) | 外部 Agent 连接只读模拟控制平面的标准行为规范 |

## 模型、媒体与离线评估协议

| 文档 | 内容说明 |
| --- | --- |
| [Gemini 原生适配器说明](gemini-native.md) | Gemini `v1beta` `generateContent` 原生协议接入与区域/隐私约束 |
| [本地媒体管线说明](local-media.md) | FFmpeg、Silero VAD、本机回环模型预检与合成媒体测试边界 |
| [本地模型与校验说明](local-models.md) | Silero VAD / SenseVoiceSmall 权重来源、协议与 SHA-256 校验值 |
| [文本模型评估协议](text-model-evaluation.md) | 离线决策评分 CLI、数据集边界与双分母口径定义 |
| [混合演练协议](hybrid-rehearsal.md) | 离线混合回放与仲裁演练说明 |
| [记忆保留检查说明](memory-retention-inspection.md) | 会话归档、记忆保留策略与校验方法 |
| [Mock 资金实验与线协议 v2](mock-money-wire-v2.md) | [Mock MAO 实验室](mock-mao-lab.md) · [Mock 记忆见证](mock-mao-memory-witness.md) |
| [贡献指南与离线验收](contributing.md) | 扩展平台适配器规范、CI 边界与里程碑验收标准 |

## 阶段报告与历史归档

| 文档 | 内容说明 |
| --- | --- |
| [桌面工作台交接报告（2026-12-19）](reports/handover-2026-12-19.md) | 最新改造摘要、排查入口、真号验收清单与复测命令 |
| [源码审查与回归记录（2026-12-19）](reports/review-2026-12-19.md) | 1,654 项离线全仓回归、安全加固与复查修复记录 |
| [桌面工作台升级方案归档（方案 B）](reports/plan-option-b.md) | 「试聊与统计」「外部接入」改造计划与完成勾选归档 |

## 界面截图资源

- [试聊与统计（虚拟礼物拦截示例）](assets/watch-sandbox.png)
- [外部接入（Codex TOML 与工作区同步）](assets/watch-integrations.png)
