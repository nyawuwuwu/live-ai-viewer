# live-ai-viewer 文档中心

本目录汇集 **live-ai-viewer** 桌面 AI 观众工作台的上手指南、本地语音模型校验参考、开发验收规范，以及历史阶段归档报告。

- 项目总览与快速开始：[README.md（简体中文）](../README.md) · [README.en.md（English）](../README.en.md)
- 演进待办与技术方案（CLI + API 双主力，零额外 API 账单优先）：[ROADMAP.md](../ROADMAP.md)

---

## 桌面工作台与模型参考

| 文档 | 内容说明 |
| --- | --- |
| [Windows 桌面工作台快速上手](quickstart-windows.md) | 从源码安装、一键启动、登录看播、CLI/API/听声/人设配置与安全开关核对 |
| [本地语音模型与校验说明](local-models.md) | SenseVoiceSmall / Silero VAD 权重来源、协议与 SHA-256 校验值（Roadmap T1 基础） |
| [开发与离线验收指南](contributing.md) | 代码规范、本地回归测试命令与离线/真号验收边界 |

## 阶段报告与历史归档

| 文档 | 内容说明 |
| --- | --- |
| [桌面工作台交接报告（2026-12-19）](reports/handover-2026-12-19.md) | 方案 B 与加固改造摘要、排查入口与真号验收清单 |
| [源码审查与回归记录（2026-12-19）](reports/review-2026-12-19.md) | 安全加固与复查修复记录 |
| [桌面工作台升级方案归档（方案 B）](reports/plan-option-b.md) | 「试聊与统计」「外部接入」历史升级设计归档 |

## 界面截图资源

- [试聊与统计（虚拟礼物拦截示例）](assets/watch-sandbox.png)
- [外部接入（Codex TOML 与工作区同步）](assets/watch-integrations.png)
