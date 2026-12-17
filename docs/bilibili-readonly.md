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
