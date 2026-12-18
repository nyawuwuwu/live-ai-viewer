# Unmounted mock CNY mao v2 wire contract

These DTOs and the raw confirmation parser are structural, not an authority
to approve a quote, write SQLite, transfer money, or enable a provider. The
ordinary fen-based app does not mount them. The separate opt-in
[ephemeral CNY-MAO lab](mock-mao-lab.md) projects its own synthetic results
through this vocabulary; it does not adopt any prior ledger or edit its state.

## Exact decoded JSON contract

Both top-level message types (state and confirmation) use the exact string
`"contract_version":"mock-demo-cny-mao-v2"`; a quote revision has a different
purpose and is never interpreted as the protocol version. Money-bearing state
and every nested quote/receipt include exact `"currency":"CNY"` and
`"amount_unit":"CNY_MAO"`. Unknown keys are invalid, including all old cents
fields or any battery note; fields must be present even when explicitly null.
A server state sample before rows exist would be:

```json
{"contract_version":"mock-demo-cny-mao-v2","currency":"CNY","amount_unit":"CNY_MAO","quote":null,"receipt":null}
```

- A quote has `quote_revision`, `gift_id`, `quantity`, `virtual_amount_mao` and
  its two basis fields. Both numbers are positive. A quote revision is an opaque
  ASCII token to echo, not authority or approval.
- A receipt has `execution_id`, `status`, `virtual_reserved_mao` and its two
  basis fields. Status is one of `PENDING`, `CONFIRMED`, `FAILED`,
  `UNKNOWN_TIMEOUT`. A failed receipt has explicit `"0"` reserve; not
  `null`, omitted, or a guessed 0. This projection neither settles nor
  records a receipt. `null` is only used instead of the entire quote or
  entire receipt when known absent. Unknown or malformed numbers must not
  display as zero. All opaque fields use 1–96 ASCII letters, digits, underscore
  or hyphen.
- All quantities and amounts on the wire are decimal **strings**, `"0"` or
  nonzero ASCII decimal digits without leading zeros, capped at signed int64
  positive bound `"9223372036854775807"`. There is no scale factor or float:
  `"2"` means 2 simulated mao, never 2 fen or a real debit. The Python DTO
  stores exact integers and serializes back to canonical strings. The TS
  decoder stores exact BigInt and formats, for example, `0 模拟毛（不扣款）`.
- Confirmation takes **only** `contract_version` and `quote_revision`.
  Client amounts, currency/unit, batteries, room IDs, old numeric revision
  requests and additional keys all fail shape validation. The fixtures' list
  append is a test-only tripwire after validation; no quote is fetched or
  consumed, and valid parsing is not consent. Future transport must reject
  duplicate raw JSON keys before decoding; these DTOs are defined for parsed
  JSON objects and cannot see keys a caller's decoder has discarded.

Both languages use the same synthetic fixture, with tests for mixed generations
and nested bases, null/omitted data, zero, lexical numeric forms and exact int64
limits. The current Lab remains on HOLD: its initial unarmed view can hide
history, which **must not** be reused as evidence of an empty ledger. A later
same-release integration must align v2 ledger and hold/approval semantics with
HTTP and a matching React build, prove scoped A/B/C shared budgets and no
retry, and keep the manually entered battery note independent. The ordinary
existing v1 console/MCP and its approvals, rules and effective config have not
changed.

## Local source checks (no services)

From the source root: `python -m pytest tests/test_mock_money_wire_v2.py` and
`node --test web/tests/mock-money-wire-v2.test.ts` on the project's supported
Node version. Nothing builds or mounts the decoder into the existing UI.

## Raw confirmation body parser (also unmounted)

`parse_mock_money_confirm_body_v2(bytes)` accepts one UTF-8 JSON object
from 1 to 255 bytes, including any JSON whitespace. The largest canonical
compact ASCII object is 159 bytes (96-character opaque revision). A fully
escaped 96-character revision can take 639 bytes even without whitespace; it
is deliberately rejected by the raw cap. Short equivalent spellings that
fit the cap remain valid. This is not an unrestricted JSON receiver.
It rejects BOMs, invalid encoding, duplicate keys in any object (after
escape decoding), and numeric tokens including non-finite constants. The
body must then match the exact v2
confirmation DTO described above. No HTTP status codes, header policy, quote
lookup, authorization, or execution are implemented by parsing. A future route
must enforce its streaming byte limit, encoding/content-type and role checks
without first invoking a framework JSON decoder, and independently verify the
current quote, scope and funds.
The unit tests use only raw synthetic byte strings and a test-only lookup tripwire.
