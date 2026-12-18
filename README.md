# live-ai-viewer

一个离线优先的直播 AI 观众框架。默认使用 `mock` 平台、文本输入、确定性假模型和
`proposal_only`（只记录建议），不需要平台账号或 API Key。平台声明某项能力并不是用户授权。

## 开发

需要 Python 3.11 或更高版本。从仓库根目录在虚拟环境中安装开发依赖：

```sh
python -m pip install -e ".[dev]"
ruff check .
pytest tests/test_platform_registry.py
```

首次安装依赖可能需要网络；安装后上述检查不需要直播流、平台账号或模型密钥。
可选依赖按需安装，不是离线测试的前提。

## 配置

`configs/config.example.yaml` 描述平台、房间、触发器和模型选择；
`configs/rules.example.yaml` 是独立的操作者规则。配置引用环境变量**名称**，不存放密钥。
示例中没有实发权限。回放只测试触发与建议流水线，不评估真实模型质量。
真实模型的误回率和漏答率需另用标注集评估，勿用 FakeLLM 结果替代。
[Gemini 原生 API 配置与离线验证](docs/gemini-native.md)只说明适配器，不启用远程模型。

决策冷却默认 15 秒，高优先级事件保留 30 秒；真实消息发送最小间隔 60 秒，
属于另一个独立规则。配置中的金额均为整数最小货币单位（例如 CNY 的分），禁止使用浮点数。

## 离线回放

安装后，从仓库根目录运行以下命令。输入是合成的 JSONL 事件，包含房间上下播、密集弹幕、连击礼物、点名、SC 和自回声；不会连接任何直播平台。

```sh
live-ai-viewer replay --events tests/fixtures/sample_events.jsonl --config configs/config.example.yaml
```

结果为 JSON：`events_read` 是该房间实际读入的事件数，`model_calls` 是确定性 FakeLLM 调用数；`send_message_calls`、`send_gift_calls` 均须为 0。默认在新临时数据库中回放，不覆盖以往记录。可加 `--db new-audit.sqlite` 保存到不存在的文件；加 `--show-records` 才打印本地建议内容。重复运行用固定虚拟时钟及从头开始的 ID 序列，比较的是数据库中有序的记录，不是 SQLite 文件的字节。相同时间戳时，已到期的定时器先于同一时刻新到的事件执行。

提供 `--persona-file configs/personas/default.example.md` 可以检查受信人设与不可信事件的提示构造；FakeLLM 的固定回答不是人设表现测试。授权实房接收与掉线恢复、真文本模型效果是不同的后续验收，不能用此回放的通过结果替代。

## 本地控制与 Agent（无实发）

安装 `.[server]` 后，`serve-api` 提供只供本机操作者使用的管理接口，`serve-mcp` 为 stdio Agent 接入同一进程的数据与租约。两种令牌必须不同。参见[本地接入指南](docs/local-control.md)。

需要配置 [Codex CLI 或 Google Antigravity 桌面端](docs/external-agent-mcp.md) 时，使用本机 stdio 接入，而不是浏览器事件流。

需要五页图形工作台时，使用 `live-ai-viewer ui` 替代 `serve-api`，再打开终端显示的本机地址。[操作说明](docs/operator-ui.md)。

使用同一工作台观察一份自己准备的**本地合成** JSONL（禁用 Agent 令牌与 webhook，只接收模拟文本/房状态；FakeLLM 生成的建议只进本地审计，不发消息、不送礼）：

```sh
live-ai-viewer ui --observe-fixture tests/fixtures/sample_events.jsonl --config configs/config.example.yaml
```

它只读取这份文件一遍，结束后保留脱敏预览，不会把文件尾当作主播下线，也不会重播被取消的处理。暂停会结束本次观察，已经写入的建议不撤销；要再跑一次须重启命令。`--events` 仍只预览，不调用模型、不生成审计。此模式不连接真实直播间，也不验证真实模型效果。

## 开发与验收

[贡献与离线验收](docs/contributing.md)说明支付结果的假传输测试、默认关闭的人工 CI，以及哪些指标仍须真实输入。仓库没有生产发送器、外部命令桥接或实盘灰度；请勿提交账号凭据、私有语料或模型权重。
