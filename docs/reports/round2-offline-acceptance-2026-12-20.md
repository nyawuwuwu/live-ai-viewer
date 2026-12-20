# 开源前第二轮：离线修复验收

2026-12-20，原生 Windows。基线：`main@45e322fa1c2aa5d697ad7a91dda307562929ca78`。范围为原审查的 2 项 P0、8 项 P1、5 项 P2。以下结论限于本地工作区和合成回归；没有提交、推送或发布。

## 结论和验证口径

| 验证 | 最终结果 |
|---|---|
| Python 后端 | 全量 **778 通过，1 跳过**。本机 FFmpeg 不带可选 `flite` 滤镜（`tests/test_audio_slicer.py:197`）。用于测试的静态文件与下列浏览器测试、工作区交付文件逐字节一致。 |
| 前端 | `npm --offline test` **78/78**，无跳过。`tsc` 类型检查及 Vite 生产构建成功。 |
| Reader 与编译后 UI | 五个 `*.test.mjs` 用 `node --test --test-concurrency=1` 一次跑完，**101/101**，无跳过。含房间证明 96 项、余额解析 2 项及 3 个整文件脚本（输出、工作台、退出）；脚本内部断言不再累加。 |
| 点击与回执 | P0 专项 39 个拒绝场景均零点击，12 个有效对照各一次合成点击。另有 2 个最后时刻账户失效、2 个截止时间失效，均零点击；点后账户失证的 1 例保留为未知。所有点击均针对合成页面，不是平台操作。 |
| 盲审 | 先封 P0 后进 P1，再进 P2。实现与独立审查分开，复核中补强了报价锚点、不可见名称、最终点击截止时间等边界；全范围独立盲审又指出说明书虚构了一个 UI 选项。修正后复核覆盖全部 15 项。 |

隔离快照只包含公开源码、测试、依赖和测试用静态文件。Python 使用仓库虚拟环境与已缓存依赖，关闭插件自动加载，仅显式启用 pytest-asyncio；HTTP、CLI、账户和账本均由夹具替代。Edge 使用临时空白浏览器配置、合成页面或被拦截的假 HTTP。没有运行实际工作台、请求 B 站或模型服务，没有读取真实运行目录、账号、密钥、Cookie 或账本。

最终全量验收纠正了两项旧测试契约，而非改变产品逻辑：预检严格检查的字段集合加入 `agy_path_issue`，正常路径必须为空；注销测试的假状态明确返回 `llm_api_ready: true`，不再用 localhost URL 冒充就绪。原退出、会话和撤权断言保留；另有正反例证明就绪字段缺失或为 false 时不能启动。

## 逐项验收

下表 `R/` 指 `.deployment/reader/`，`S/` 指 `src/live_ai_viewer/server/`，`W/` 指 `web/src/`；行号对应本次工作区。

| 编号 | 修复与回归证据 | 实现位置 | 重点回归 |
|---|---|---|---|
| P0-01 | 旧卡、磁贴及磁贴面板都核对所有声明的总价。金额不符、不能解析或数量框形态改变，均在点击前拦截；无数量框的旧卡必须有唯一、明确的“1个”按钮。 | `R/outputs.mjs:171,309,477,563` | `R/outputs.test.mjs`（金额、数量形态与单件按钮；矩阵汇总 :1377） |
| P0-02 | 无稳定 ID 时必须读到实时可见的礼物名称；只有 ID 持续一致、且唯一选中时才能沿用悬停前名称。扫描、填数后和最终点击都复核已观察到的 ID 及其来源。 | `R/outputs.mjs:309,364,563` | `R/outputs.test.mjs`（来源增减、可见性、唯一选中 :1204–1224） |
| P1-01 | 本机接口返回不含明文密钥的配置版本。试聊用同一设置快照验版本和调用模型；不匹配返回 409，界面清空旧轮次、只刷新配置，手动再点才发送。编译后界面已走通 A→409→B 空历史。 | `S/watch_media.py:414,433`；`S/watch.py:1756`；`W/watchSandboxChat.ts:49,88`、`W/WatchSandboxStats.tsx:97` | `tests/test_round2_watch_state.py:83`、`tests/test_round2_sandbox.py:60,67`、`web/tests/watch-sandbox.browser.mjs:71` |
| P1-02 | 只有严格标为新版的 CLI 记录可以续用。旧记录不会自动恢复或被顺带升级，但仍可在已核验房间按客户端清除；界面不把旧条目称为可续用。 | `S/watch_sessions.py:50,77,124,220,228`；`W/watchShared.ts:54`、`W/AgentButtons.tsx` | `tests/test_round2_cli.py:28,59,91,207`、`web/tests/watch-session-reset.test.ts` |
| P1-03 | 音频等设置推进观察代次时，同时作废服务端旧菜单和修订号，先通知 Reader 新代次，再按仍有效的权限重扫。同一合成 Reader 进程证实只发布新修订菜单。 | `S/watch.py:578,1830`；`R/reader.mjs:977`；`R/room-proof.test.mjs:433` | `tests/test_round2_watch_state.py:141`、`R/room-proof.test.mjs:433` |
| P1-04 | 纯文本 API＋未绑定房间的共享标签页＋关闭转写，启动前拒绝并解释三种补救办法；运行中失去最后输入也不继续占用等待或转发私信。单独共享预览不受影响。 | `S/watch_api_runner.py:229,616`；`S/watch.py:1811,2018`；`W/watchShared.ts:40`、`W/WatchDesk.tsx` | `tests/test_round2_input.py:70,88,113,143,161`、`web/tests/watch-api-input.test.ts` |
| P1-05 | 同一观看期间锁定首次验证的账号，在轮询、扫描、发布菜单和最终操作时复核。账号缺失、切换或文档身份丢失后撤销发送并清菜单；恢复只读播放不会重新获权。UID 不离开渲染进程。 | `R/outputs.mjs:423,428,477`；`R/reader.mjs:880,960,965,977`；`S/watch.py`、`W/watchShared.ts:27` | `tests/test_round2_watch_state.py:195`、`R/room-proof.test.mjs`、`R/outputs.test.mjs`、`web/tests/watch-account-warning.test.ts` |
| P1-06 | 人设预设写入前和试聊调用前检查凭据；覆盖选中人设、临时人设、模拟弹幕／语音／留言、礼物名称和两种角色的历史文本。命中返回固定 400，不回显敏感内容。 | `S/watch.py:1747,1756,1910`；`S/watch_sandbox.py:77,105` | `tests/test_round2_sandbox.py:106,116,127` |
| P1-07 | 保留取消中音频任务的引用；停止流程等待真实收尾，超时不假报已停，正常取消不会误判为清理失败。 | `S/watch.py:631,643,1353,1364` | `tests/test_round2_watch_state.py:242,270` |
| P1-08 | 结构化核对 agy MCP 列表中的唯一服务名、状态、解释器、完整参数和桥接脚本；注册或启用后必须重新查询并匹配。未知、截断或含糊的格式不启动。 | `S/companion.py:466,632` | `tests/test_round2_cli.py:120,133,153,182,229` |
| P2-01 | 配置值无效返回 400 `invalid_media_settings`；保留变更凭据目的地的 409 和存储异常的 503。前端只采信后端就绪位，不再拿 localhost 或密钥字段推测。 | `S/watch.py:1802`；`W/watchShared.ts:10`、`W/WatchDesk.tsx:453` | `tests/test_round2_media_errors.py:63,82`、`web/tests/watch-launch-settings.test.ts:7` |
| P2-02 | 试聊和直连共用有效字数与截断提示；模拟房间上限 20 字，实际发送按房间上限且不超过 40 字。先检查完整回复，再裁剪，避免敏感内容藏在截断边界之后。 | `S/watch_chat_limits.py:3,8,15`；`S/watch_api_runner.py:814`、`S/watch_sandbox.py:164,194` | `tests/test_round2_chat_limits.py:21,75,89`、`tests/test_watch_sandbox.py` |
| P2-03 | 从实际绝对路径检查 agy 不支持的字符，在读取模板、写策略或启动进程之前给出固定说明，不回显私有路径；普通空格和中文可用。预检、启动和快速入门使用同一限制。 | `S/companion.py:138,197`；`S/watch.py:2021,2263`；`W/watchShared.ts:15`；`docs/quickstart-windows.md:29` | `tests/test_round2_agy_path.py:19,30,52,96`、`tests/test_round2_media_errors.py:106` |
| P2-04 | 中英文 README 与 Windows 指南说明：用尚未保存的密钥查询时列表仅留在内存；Fake-IP 例外默认关闭，只用于明确保存后符合条件的 HTTPS 域名。没有把底层能力误写成页面上的“仅本次跳过已存密钥”选项。 | `README.md:58–59`；`README.en.md:58–59`；`docs/quickstart-windows.md:50–53` | `tests/test_round2_docs.py:12` |
| P2-05 | 送礼区明确：关闭工作台标签页会结束该页共享，不会自动停止已运行的后台观看和已开启送礼。离开前应点“停止观看”或“退出”。已验证提示可见，并与开关的辅助描述关联。 | `W/DeliveryControls.tsx:324,363`；`R/watch-desk.test.mjs`；`docs/quickstart-windows.md:83` | `R/watch-desk.test.mjs:355–358` |

## 本地静态成品

这三份文件在最终后端与浏览器两套快照、仓库交付目录中均一致。旧的两份哈希资源已从公开分发目录移出，并有本轮本地备份。

| 文件 | SHA-256 |
|---|---|
| `src/live_ai_viewer/web_dist/index.html` | `f34cb83b430a6cfcd8c907ad47632412fe90b76168ea3d1dd06de69b1f3903ab` |
| `src/live_ai_viewer/web_dist/assets/index-DTfnqD25.js` | `9c0fbe9034e3b3d82e4ca893543ac2a2389998788694c7a43eeb6db628bae2fc` |
| `src/live_ai_viewer/web_dist/assets/index-wbD6QBjS.css` | `66f96d01a332c6c989b55381875e9b5922b72f7aab28fba4e116f9b6a9b2827a` |

## 完整改动清单

共 51 个路径：30 个已跟踪文件修改、2 个旧静态资源移出、19 个新文件（含本报告）。全部未暂存。M = 修改，D = 移出，A = 本轮新增的未跟踪文件。

```text
M  .deployment/reader/fixtures/room-proof-playwright.mjs
M  .deployment/reader/outputs.mjs
M  .deployment/reader/outputs.test.mjs
M  .deployment/reader/reader.mjs
M  .deployment/reader/room-proof.test.mjs
M  .deployment/reader/watch-desk.test.mjs
M  .deployment/reader/watch-logout.test.mjs
M  README.en.md
M  README.md
M  docs/quickstart-windows.md
A  docs/reports/round2-offline-acceptance-2026-12-20.md
M  src/live_ai_viewer/server/companion.py
M  src/live_ai_viewer/server/watch.py
M  src/live_ai_viewer/server/watch_api_runner.py
A  src/live_ai_viewer/server/watch_chat_limits.py
M  src/live_ai_viewer/server/watch_media.py
M  src/live_ai_viewer/server/watch_sandbox.py
M  src/live_ai_viewer/server/watch_sessions.py
D  src/live_ai_viewer/web_dist/assets/index-CBhclc7m.js
D  src/live_ai_viewer/web_dist/assets/index-D99KvGlL.css
A  src/live_ai_viewer/web_dist/assets/index-DTfnqD25.js
A  src/live_ai_viewer/web_dist/assets/index-wbD6QBjS.css
M  src/live_ai_viewer/web_dist/index.html
M  tests/test_desktop_watch.py
A  tests/test_round2_agy_path.py
A  tests/test_round2_chat_limits.py
A  tests/test_round2_cli.py
A  tests/test_round2_docs.py
A  tests/test_round2_input.py
A  tests/test_round2_media_errors.py
A  tests/test_round2_sandbox.py
A  tests/test_round2_watch_state.py
M  tests/test_watch_auth_stop.py
M  tests/test_watch_client.py
M  tests/test_watch_history_reset_v2.py
M  tests/test_watch_owner_message.py
M  tests/test_watch_recovery.py
M  tests/test_watch_runtime_safety_v2.py
M  tests/test_watch_sandbox.py
M  web/src/AgentButtons.tsx
M  web/src/DeliveryControls.tsx
M  web/src/WatchDesk.tsx
M  web/src/WatchSandboxStats.tsx
A  web/src/watchSandboxChat.ts
M  web/src/watchShared.ts
A  web/tests/watch-account-warning.test.ts
A  web/tests/watch-api-input.test.ts
A  web/tests/watch-launch-settings.test.ts
A  web/tests/watch-sandbox-chat.test.ts
A  web/tests/watch-sandbox.browser.mjs
A  web/tests/watch-session-reset.test.ts
```

## 不在结论内

- 未验证 B 站真实页面结构、真实账户切换或平台支付；不能以合成 DOM 的通过率推断实际发送成功。结果为 UNKNOWN 时保留占用，不自动重试。此次 P0 修改 Reader 校验；无需改动原有后端 `watch_delivery.py` 的预算、回执与保留逻辑。
- agy/CLI 的进程、MCP 状态与模型目录均为假数据，未用真实 CLI 配置或调用实际 CLI 二进制。遇到未知或无法证明的 agy 输出会拒绝继续；真实 CLI 版本兼容性不是本次结论。
- 仅验收原生 Windows 的本地工作区，不代表 Linux、线上集成、实际直播、认证或审计认证；未安装、发布或上传任何内容。
