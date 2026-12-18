# Synthetic yuan/mao A/B/C witness

This is a test-only witness based on the independently reviewed unmounted v2
confirmation DTO/parser (tree `eb8066f9b7140c0a7fc5ed297cad93b4fa8a3f00`) and
CNY-MAO physical schema and unit constants from offline candidate
`a475852a7df2f99f58e5a64f28b662030a97805c11230402a6ef5940f62a2467`.
It uses one actual SQLite memory connection for A, B and C; one ledger cap of
10 mao; a fixed synthetic UTC day; and the same daily sum, unresolved-room
gate, identity and terminal update primitives as the existing simulated rules.
The memory fixture never constructs the file-backed ledger/executor or calls
the copy, inspection, validation, adoption or migration entry points.

- A is a seeded synthetic original, not an executed/disk-imported row.
  Its original request maps to the same scoped ID, approved quote, unchanged
  `UNKNOWN_TIMEOUT` and reserved 8 mao. A fresh request in its room is blocked.
- In another room, B's synthetic owner matches the exact trusted 2 mao quote
  through the strict v2 body. The pending row and approval commit before a
  second transaction runs one synchronous fake call and confirms the row.
- In a third permitted room, C's valid 1 mao quote is denied by the ledger's
  shared cap, not by a role failure. The total remains 10 mao.
- Unauthorized scopes, malformed versions, duplicate members, wrong currency,
  expired/mismatched/consumed requests and already-failed outcomes do not
  cause another fake call. Battery is not mounted or included in the schema
  or cap.

`python -m pytest -q -s tests/test_mock_mao_abc_memory.py` emits only aggregate
synthetic evidence, plus separate in-memory legacy cents-rule regression.
The witness is not a public endpoint, UI, model, actual human approval, wallet,
database migration, adopter, restart test or durable audit. The entire ledger
disappears on close; no file path, account, credentials, playback/room contact,
real message, gift, or fee is used. The test's audit hook permits only
`:memory:` SQLite connections and refuses socket/process attempts while active.
