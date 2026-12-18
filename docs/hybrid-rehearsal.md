# Hybrid mock rehearsal

`replay-hybrid-mock` is a separate local CLI rehearsal. It uses a synthetic
JSONL fixture, two fixed in-process decision stubs, and a fresh private temporary
SQLite audit. It does not connect to an LLM, an Agent client, Bilibili, a webhook
or a platform sender. No rule, process environment token, or fixture text grants
those permissions. The only accepted audit status is `PROPOSAL_ONLY`. No
message is sent, no gift is sent, and no amount is reserved.

Save a separate trusted YAML config (do not change your normal viewer config):

```yaml
runtime:
  mode: hybrid
trigger:
  mention_keywords: [小橘]
```

For example, save the following local file as `synthetic.jsonl`. The room
status is part of the mock input, not a real live status. Only the first
explicit live interval is used; input stops at its offline event or EOF.

```jsonl
{"kind":"room_status","platform":"mock","room_id":"demo_room","ts":0,"title":"fixture","host_name":"fixture","is_live":true}
{"kind":"chat_message","platform":"mock","room_id":"demo_room","ts":1,"user_id":"fixture","username":"fixture","text":"小橘你好"}
{"kind":"chat_message","platform":"mock","room_id":"demo_room","ts":16,"user_id":"fixture","username":"fixture","text":"小橘你好"}
{"kind":"chat_message","platform":"mock","room_id":"demo_room","ts":31,"user_id":"fixture","username":"fixture","text":"小橘你好"}
{"kind":"room_status","platform":"mock","room_id":"demo_room","ts":32,"title":"fixture","host_name":"fixture","is_live":false}
```

```shell
live-ai-viewer replay-hybrid-mock --config hybrid.yaml --events synthetic.jsonl --simulate-agent-at 3 --show-records
```

The operator selects an eligible source position, counted from 1 among *all*
events in the configured room, including status and ignored chat. The CLI binds
one short-lived synthetic Agent for that position only; other eligible events
use simulated standalone. Fixture text cannot choose the role. Repeating the
same position is refused; identical text on separate rows is not a duplicate
position. Only explicit synthetic mentions are eligible, excluding self echo.
They must be separated by at least 15 seconds, or by the configured decision
cooldown if greater. This rehearsal does not implement the production trigger
scheduler, pending slots, heartbeat, or the rules for sending at 60-second
intervals. The existing `replay` command is unchanged.

To exercise a failure, append `--agent-result revoked`, `timeout`, or
`invalid`. A late or invalid result leaves no proposal for that position and
does not give it to standalone. The next independent mention still runs.
The timeout advances a separate virtual decision clock, not the source
timestamps. Identical runs produce the same inert audit rows; the database is
temporary and removed at exit. Omit `--show-records` for counts only.

This subcommand neither enables server hybrid mode nor changes old generic
preview behavior. It is not a live observer, a Codex/ChatGPT/MCP client workflow,
or a multiprocess/restart deduplication guarantee.
