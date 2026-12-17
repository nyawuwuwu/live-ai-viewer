# 贡献与离线验收

本版本面向本地模拟和审阅。默认使用 `mock`、确定性 FakeLLM 和 `proposal_only`。**生产聊天发送器 0、生产礼物发送器 0、实际平台支出 0**。测试中的金额、会话令牌和结果都是合成数据。CI 不读取任何平台或模型密钥，不接直播间，不请求计费模型；手动运行 GitHub Actions 仍会计入托管运行用量。

## 平台扩展的边界

- 从 [平台协议](../src/live_ai_viewer/platforms/base.py) 实现受信的 `LivePlatformAdapter`，将平台数据转换为类型化事件。先做接收，验证来源、绑定的房间和字段取值；用合成测试覆盖异房间、重复、掉线和解析失败。
- 适配器工厂只能由审阅过的应用代码显式传给 `PlatformRegistry.register(name, factory)`。平台名只是已注册工厂的键，不是模块名、文件路径或命令。没有自动扫描、动态导入不可信插件、外部命令桥接或把平台消息交给 Shell 的入口。注册是信任决定，不是沙箱。
- 声明能力不等于授权。保留发送能力关闭及拒绝发送的实现，不要把凭据、签名、礼物发送器、写入 URL 或外部命令挂到适配器、Web、MCP 或模型建议上。房间文本、模型输出和第三方事件都不是操作者指令。读取已授权房间仍必须走官方接口和单房间校验。
- `PENDING → CONFIRMED / FAILED / UNKNOWN_TIMEOUT` 的发送结果只用假发送器模拟。`UNKNOWN_TIMEOUT` 表示不能判断结果；不自动重试，不因查看而释放保守预留，也不等于远端失败、成功或扣款。不要为“验证”而发真实消息或礼物。

## 跑检查

在仓库根目录创建并激活 Python 3.12 虚拟环境；前端推荐 Node 24（`web/package.json` 允许 Node ≥22.18）：

```sh
python -m pip install -e '.[dev,server]' numpy Pillow
python -m ruff check .
python -m pytest -q -ra
cd web
npm ci --ignore-scripts --no-audit --no-fund
npm test
npm run build
```

首次安装/工具设置需要访问公开软件包托管源。Web 当前按 `package-lock.json` 安装并禁止安装脚本；测试使用固定样例与本地回环，不需要平台账号、权重或外部模型。兼容的 FFmpeg/ffprobe（含 `fd` 输入协议）是合成音视频集成测试的可选前提；未安装时查看 pytest 的跳过报告。`.[bilibili]` 未在 CI 安装；只使用该 SDK 的可选测试也会跳过。前端构建通过不等同于真实浏览器验收。

[Offline checks](../.github/workflows/ci.yml) 只能手动触发，只在仓库默认分支运行。它不发布软件包，不包含部署环境、应用密钥、自动推送或写权限。

## 证据范围

- **M2**：本地测试覆盖官方 Open Live 接入的事件映射、授权检查和重连模拟；尚未完成经授权的真实房间 30 分钟接收及重连验收。实房需操作者、直播间所有者与官方应用授权，并在单独环境按[只读运行说明](bilibili-readonly.md)进行。公开页面的观察不是官方通道测试。
- **M3**：本地 FFmpeg 与真实 Silero 已通过合成语音/静音小样；SenseVoice 文件校验和注入式转写测试不构成真实识别，仍缺匹配的本地模型权重验证。也没有用有授权的标注语料和真实模型取得误回率、漏答率或准确率。[本地媒体](local-media.md)和[文本评估](text-model-evaluation.md)须分开记证据。
- **M6**：验收的是离线检查与安全边界，不包含真实写入、实盘灰度、资金安全实证或生产发布。仅有本地验证时不要写“GitHub Actions 绿了”。

请在变更描述中注明提交、环境、命令、真实/模拟边界和跳过项。不要提交账号信息、原始直播数据、私有提示或模型文件。
