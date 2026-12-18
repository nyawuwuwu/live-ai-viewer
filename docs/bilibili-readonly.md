# Bilibili Open Live read-only check

The smoke command verifies that the machine can receive and decode events for **one explicitly authorized room**. This is not a model-quality check. It does not use anonymous chat listeners, browser cookies, an LLM, a database, chat or gift writers, or another account's credentials.

## Before you run it

1. Use the official [Bilibili Open Live developer portal](https://open-live.bilibili.com/) and an authorized app/streamer relationship. Confirm that the room owner consented to this observation and verify their canonical numeric room ID. Do not use another room's credentials or account.
2. Provide the app's `BILIBILI_ACCESS_KEY_ID`, `BILIBILI_ACCESS_KEY_SECRET`, `BILIBILI_APP_ID`, and that room owner's `BILIBILI_ROOM_OWNER_AUTH_CODE` in the process environment locally. Do not put their values in command-line flags, source files, shared logs, chat messages, or repository history. The program does not load a separate browser session. The official session must report exactly the same room ID before any events are accepted.
3. First run the offline checks with the installed development dependencies: `pytest tests/test_bilibili_smoke.py`. For the authorized live check, install the pinned optional client from this repository with `python -m pip install ".[bilibili]"`. Then run the command on an authorized, active room with the owner's agreement. An empty stream may just mean the room has no supported events; a quiet or offline room cannot prove event receipt.

```text
live-ai-viewer run --room-id <AUTHORIZED_CANONICAL_ROOM_ID> --confirm-authorized
```

The default is 1,800 seconds (30 minutes), including startup and observation, measured by elapsed monotonic time. Cleanup has a separate short time allowance and its own verification flag. To do a shorter check, set `--duration-sec` between 1 and 1,800. You may ask for an intentional local close/reopen using `--controlled-restart-sec N`, where `0 < N < duration`. It stops only this tool's authorized Open Live observation session, not the stream.

## Read the result

- `outcome: received` means the observation lasted the requested duration and decoded recognized events of the right room; if you requested a controlled restart, at least one event was decoded on each side. It does **not** establish continuous connectivity, zero event loss, or actual unplanned recovery. `room_bound` indicates a successful authorized startup, not a confirmed WebSocket channel. `socket_authenticated_at_end` reports final observed authentication when supported; `null` means that evidence was unavailable. If the socket is known to be unauthenticated at the end, the check is inconclusive even if it received earlier events.
- `organic_reconnect_auths` counts additional authenticated WebSocket handshakes within a session when this telemetry is available. `organic_recovery: reauthenticated` is evidence of re-authentication, not of no lost events. `not_observed` means no such handshake was seen; `not_instrumented` means the adapter did not expose that observation. A quiet period alone is not evidence of a disconnect or recovery.
- `controlled_restart_verified` is only the separate intentionally requested close/reopen test, with actual recognized receive events both before and after. Do not count it as an unexpected interruption. For stronger acceptance, observe actual room-owner-approved traffic after an unexpected interruption, or explicitly report that only the controlled test was performed.
- Positive exit 0 is for `received` only. Exit 2 means setup or authorization confirmation is incomplete; exit 3 means an on-run failure or incomplete evidence (for example no messages observed, shutdown not confirmed, or no event after an intentional restart). Exit 130 means you interrupted the observation.
- The report contains counts and sanitized status only, not usernames, room ID, raw event bodies, or credentials. The two `smoke_send_*_calls` counts describe calls from this receive-only command. Tests also spy on the fake adapter and verify explicitly that the command never calls either writer; these are not account-wide send metrics. When the adapter exposes counters, `adapter_send_*_attempts` additionally shows the measured delta of deny-only writer calls during this observation.

Automated tests exercise local fakes only. A successful fixture replay is not proof of a real authorized 30-minute run.

### 内部状态契约尚未挂接

工作台没有读取官方会话的可信通道。来源与现有事件适配器现在可在同一进程内核对匿名的候选见证，但没有工作台报告入口；测试见证、配置和终端 JSON 都不能生成工作台的官方状态。现在面向工作台仍只有“未接入”，不会自动发起连接。

锁定版 SDK 的本地接收包装层会在**实际套接字入口、异步解码之前**标记这条输入所属的连接，并在处理鉴权和读取队列时复核。断开前未读的旧帧不会作为重连后的新事件返回。仅在入队时读当前鉴权状态不够：若解码与连接切换重叠，就可能把旧内容归到新连接。离线用例特意制造了这种重叠来检查防护；正常的锁定版 SDK 会逐条等待解码，测试不代表真实直播中发生过这种重叠。

候选见证只有在既有适配器拿同一帧的当前连接见证、成功规范化同房事件后才成立。鉴权前进入的批次和见证满额可能仍能按正常规则输出事件，但无法据此确认“已见证事件”或“零事件”；弃读当前事件、转换异常或转换结果类型与房间不符时，候选状态按证据不足处理；适配器明确拒绝的事件（如重复事件）不计入。仅有当前鉴权确认，不代表收到事件，也不代表直播间没有事件。原始帧读取不是规范化证据。时效是见证上限，不会让真实会话自动退出。别把两次鉴权看成自然断线恢复，也别把普通关闭重开当成有证据的受控重启。终端命令的入口与工作台仍未连通，不增加自动连接，也不改变终端输出格式。

内部契约仅接受入口实际登记的一次性见证。未处理的见证总量有限，满额时显式拒绝追加；解析失败可以放弃原见证，副本、重新构造和已撤销的见证都不能补记事件。收尾状态区分“等待核验”“已核验”“明确失败”和“结果未知”；后两种不会被迟到结果改成成功，也不允许在同一契约里重新启动。以上仍未接入工作台。

同场次的停止信号会立即撤销接收见证。仅当旧连接的关闭任务与实际本地响应均已确认释放，并且原有收尾检查通过，才记为清理已核验；等待超时、关闭出错或缺少释放证据时仍保留未核验，不会被后续重连覆盖。
