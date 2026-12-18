# Explicit CNY-MAO mock lab

The independent **local simulation** is off by default. With the server extra,
rebuild the matching web assets and run
`live-ai-viewer ui-mock-mao-lab --port 8783`. It binds only `127.0.0.1` and
requires a separate local owner bearer in `LIVE_AI_VIEWER_MOCK_MAO_LAB_TOKEN`.
The static login shell is not the API. The token is not printed or put in
the URL, code bundle, database, or settings, and no provider/agent credentials
are read. An older web build missing the lab discriminator cannot start this
mode. The ordinary `ui`, API, Bridge, MCP, and fen-based behavior are unchanged.

The new operator-only routes share the local Host/Origin/peer/credential
boundary. They do not expose docs, settings, an agent endpoint, a proxy mode,
or a filesystem option. Only this app's `GET /v1/status` advertises
`mock_mao_lab: true`. The namespace is `/v1/mock-mao-lab/`: read `state`,
explicitly post `arm`, then `quote` and `confirm`, then separately choose
`exercise-cap`. Only confirmation has a body, the strict v2
`{contract_version,quote_revision}` under 256 bytes. State, quote, and
receipt report amounts/quantity as canonical decimal strings in
`CNY_MAO`, never a binary float, cents value, or battery value.

- **A:** the process seeds only the original synthetic scoped
  `UNKNOWN_TIMEOUT` with 8 mao. It is not a historical file import or a
  delivery. Reading state never creates a quote or advances the lab.
- **B:** the deliberately separate fixed synthetic room can be armed for up to
  60 seconds. A server-generated single-use revision lasts at most 20 seconds
  and binds exactly one 2-mao review. A stale/different revision cannot spend.
  The PENDING reservation and its matching quote commit before the synchronous
  local fake is eligible. Cancellation/expiry after the pending commit can
  leave PENDING with no retry; a lost response does not undo a settled audit.
- **C:** only after B is confirmed, an explicit second operation checks a
  different fixed permitted room's 1 mao against the very same UTC-day cap 10.
  The expected denial is a result, not a failed authorization or a new ledger
  row. The total remains exactly 10.

The lab never mounts a sender, provider, platform adapter, account, wallet,
or file-backed database. Closing/restarting destroys its single SQLite
`:memory:` database and seeds a new synthetic A only. It does not test,
approve or perform migration/adoption, real approval or purchasing, durable
recovery, messages, gifts, fees, or official battery data.

## Optional manual battery note

The separate owner-only `GET /v1/mock-mao-lab/manual-battery-note` reads a
hand-entered note. `PUT` to that same address accepts at most 64 UTF-8 bytes
and exactly `{"battery": N}`, where `N` is one integer from zero through
9,007,199,254,740,991, or `null` to clear the note. The response is
`{"battery": ..., "recorded_at": ...}`; the latter is the server's UTC
timestamp to milliseconds, or `null` when empty. Zero is a value, not empty.
Closing/restarting this app forgets the note. Reloading the page while the
same process runs does not. An older build that already supports the Lab can
still show its original panel, but does not display this new card; rebuild the
combined web source to see it.

This is not an official account balance. Official battery data is not
connected; the note has no relationship to yuan, mao, budgets, approvals,
proposals, receipts, payouts, or exports. It is not stored in SQLite and
the normal UI, agent, and bridge do not mount its routes.

## Optional fixed mock-chat receipt

The dedicated Lab may run a fixed anonymous line from 小橘 in an in-process
fake transport. It is independent of the A/B/C ledger, approval process and
manual note. It does not call a platform, network sender or account. Neither
the line, its author, nor a room can be supplied by the browser.

The owner reads `GET /v1/mock-mao-lab/chat-receipt`. It never sends or issues
a new revision on read. An explicit button may post the current revision
with exactly `contract_version: "mock-demo-chat-v1"`, `run_revision` and
`simulated: true` under 256 UTF-8 bytes. Only a new process-local, unclaimed
48-hex revision can be used; it is not a login credential and always requires
the same operator boundary. Restarting invalidates old revisions. Logout
clears the browser session; two browsers with the same valid bearer still
represent the same operator and share one Lab lane.

The next revision becomes usable after at least 60 monotonic seconds from
a successful fake completion. The server is authoritative; displayed seconds
are rounded up. The existing trigger cooldown and priority TTL are unchanged.
The previous confirmed receipt can be shown as the last result until a new
claim, which clears it immediately. Pending, failed, or unknown results are not
successful receipts and are never retried. An observed disconnect before
claim cannot dispatch; after claim the fate may be unknown, so read state
instead of resubmitting. No data from this lane survives restart.

An older Lab web bundle can still show the earlier panel. Rebuild the combined
web source to display the new receipt lane.

### Owner-started automatic chat rehearsal

The same dedicated Lab can run a single bounded fixture per server lifetime.
The authenticated, same-origin start request holds the run open. A detected
disconnect or explicit stop revokes the current observation before cleanup;
neither operation starts new work. A fake in progress at revocation has an
unknown result, no usable receipt and no retry. A previously confirmed fake
is not retroactively undone. Reload can read the current state; it does not
start the fixture. The next process has its own one-use start revision and
no chat receipt. An older static Lab build needs a rebuild to render the
rehearsal card; the existing manual controls and receipt contract still work.

This is a literal in-memory synthetic source passed through the existing
read-only observer, trigger scheduler, and deterministic FakeLLM. No external
model, room connection, sender, additional audit database, PAUSE/lease change,
gift action, or raw-text storage is involved. Ordinary chatter can trigger a
debounced decision outside the decision cooldown. Here that first decision is
silent, and the next ordinary comment inside the cooldown does not call the model.

For this fixture only, virtual observation time advances from the initial
debounce at **2.5 s** to a queued name mention at **4 s**. At **17.5 s** the real
scheduler wakes it with no new input. A second queued mention at **18 s** wakes
at **32.5 s**. The existing **15 s** decision cooldown and **30 s** priority TTL
are unchanged. These are virtual times, not the wait that the browser must
perform. Both manual and automatic attempts use the same actual local monotonic
**60 s** chat lane. The second decision is blocked by that lane and is not
rescheduled: the rehearsal clock cannot accelerate chat eligibility. The fixture
can never claim a second fake receipt, even if the lane clock has advanced.
If a manual receipt already occupies the cooldown, both automatic proposals
are blocked.

The FakeLLM only chooses whether a reply would be made. No model-generated or
event-provided text goes into a receipt. The shared chat panel still shows the
single existing fixed line only on confirmed local simulation. The automatic
panel reports aggregate counts, not real engagement, model quality, live room
activity or proof of a platform send.
