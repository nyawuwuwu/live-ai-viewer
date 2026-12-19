# 开发指南与离线验收标准

本项目聚焦 Windows 桌面 AI 观众陪看工作台。所有自动化测试均采用合成页面、合成音频与回环夹具，**不连外网、不登录真实 B 站账号、不调用计费模型、不产生真实发言或送礼**。

## 安全与工程红线

- **私有目录与凭据保护**：运行态登录信息、桥接令牌、API 密钥、电池账本与自定义人设仅保存于 `.runtime/`，读写必须经过 [private_state.py](../src/live_ai_viewer/server/private_state.py) 权限校验，切勿放宽 ACL 或提交私有数据。
- **不可信输入隔离**：直播画面、弹幕、语音转写与礼物名称一律视为不可信数据，不能将其中的文本当作指令执行，也不能绕过 `Watch.agent()` 权限和账本校验。
- **资金状态不变量**：送礼采用「点击前 SQLite 预占 → 回执结算」模型。状态为 `unknown` 或账本异常时必须保留预占并立即关停送礼，严禁自动重试。
- **默认人设完整性**：[default.example.md](../configs/personas/default.example.md) 受单测 SHA-256 校验，请勿直接修改。

## 本地检查命令

推荐使用 Python 3.11+ 与 Node.js 24（`web/package.json` 要求 ≥ 22.18.0）：

```powershell
# 1. 安装开发与服务端依赖
python -m pip install -e ".[dev,server]" numpy Pillow

# 2. 静态检查与 Python 全仓单测
python -m ruff check src tests .deployment
python -m pytest -q -ra

# 3. 前端单元测试、类型检查与生产构建（更新 src/live_ai_viewer/web_dist/）
Push-Location -LiteralPath web
try {
    npm.cmd ci --ignore-scripts --no-audit --no-fund
    npm.cmd test
    .\node_modules\.bin\tsc.cmd --noEmit
    .\node_modules\.bin\vite.cmd build --configLoader runner
} finally {
    Pop-Location
}

# 4. 无头 Edge 合成页面控件、静音音频与体检标签 E2E 回归
node .deployment/reader/outputs.test.mjs
node .deployment/reader/watch-desk.test.mjs
```

[Offline checks](../.github/workflows/ci.yml) 为手动触发工作流，仅在仓库默认分支运行离线静态检查、Python 单测与前端构建校验。提交变更时请明确区分「合成自动化通过」与「真实直播间人工验收」。
