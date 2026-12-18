# Evaluate a real text model separately from replay mechanics

No quality score is reported yet: deterministic FakeLLM only checks triggering, audit chronology and zero writes. A successful synthetic media run does not establish live-model judgment or transcription quality.

1. Prepare a lawful, privately held, anonymized held-out replay set. Give each **decision opportunity** a stable opaque ID (include silent periods and unanswered questions; do not score only callbacks that reached the LLM). Remove identifying and sensitive material. Do not check raw chat/keys into Git. Human annotators see sufficient prior context, **not** the model reply, and mark whether a response would be appropriate. Resolve disagreements before evaluation.
2. For the same timeline, capture one real model's text-only proposals in an isolated replay, never using real chat/gift actions. Use the actual candidate model's pinned version, persona, prompt and settings; report the full number of evaluated items, errors and the selection protocol. If the pipeline really chose silence, record silence. A failed or missing run must not be silently dropped or reclassified as success. Do not send private examples to an outside model without authorization. For choices involving opinions, also inspect suggested wording separately.
3. Produce two private UTF-8 JSONL files:
   - labels: `{"item_id":"sample-01","expected":"silence"}`
   - predictions: `{"item_id":"sample-01","predicted":"reply"}`
   The only classes are `reply` or `silence`: this is a *text response* task, not a reward/budget or payment predictor.
4. Run `python -m live_ai_viewer.evaluation labels.jsonl predictions.jsonl`. The command compares IDs exactly and returns overall counts. **False-reply rate** = replies on *should stay silent* items / all should-stay-silent items. **Miss rate** = silence on *should reply* items / all should-reply items. An absent denominator is `null`, not 0%. Do not claim these metrics from a toy set, templates, or FakeLLM.

Public web playback is distinct from authenticated Open Live: if a user and streamer authorize local replay of a few visible messages, use only what a normal logged-out page displays, de-identify/minimize before saving and record synthetic opaque speaker IDs. Never scrape around login prompts or identify masked users. Such clips are supplementary/offline and do **not** prove an authenticated session, reauthorization or reconnect.

An optional programmatic collection seam, `infer_held_out_text` in `live_ai_viewer.evaluation_inference`, accepts an operator-selected, already configured text-only model client and reviewed `HeldOutTextItem` rows. The caller must explicitly confirm that the anonymized samples may be processed by **that** provider, set a request budget, and mark which opportunities the independently replayed trigger actually selected. Opaque IDs and labels are not sent to the model. The function yields scoring-compatible records only after every selected request succeeds; a timeout or bad response invalidates the run rather than becoming a silent decision. It does not write files, call a platform writer, or expose an external-inference CLI. Its automated tests use a mock provider; a real authorized annotated corpus and model run are still needed for any quality claim.

## Reproduce the historical Core46 synthetic acceptance

If you already hold the frozen **synthetic draft** privately, keep its original
`core46-inputs.jsonl`, `core46-labels.jsonl`, and `trigger-trace.jsonl` in one
local directory. They are not bundled or downloaded. Run:

```sh
python -m live_ai_viewer.text_acceptance --dataset-dir /path/to/private-core46
```

The command verifies those three original SHA-256 hashes before binding any
socket. It replays the **46-row intersection** with the original trace using
the current production scheduler and virtual clock. The other two trace rows
are excluded, not re-run. The report separates selected and unselected
opportunities and the historic annotation denominators. For example the one
unselected historic `reply` label is a trigger/annotation observation, not a
model miss. This does not approve the historic draft as a new quality gold set.

Separately, the real HTTP client talks only to a built-in ephemeral fixture on
literal `127.0.0.1` through its OpenAI-compatible text path. It ignores provider
keys and proxies, accepts no provider/endpoint switches, and sends neither
labels nor source IDs. The fixture's canned reply and silence counts test
protocol only. The under-budget probe sends nothing; the failure probes return
no predictions rather than reclassifying errors as silence. No actual provider,
platform adapter/sender, or production SQLite state is used. Only aggregate
evidence and input hashes are reported; no raw text, receipt, or credential
is printed or written. A real model's quality remains **not run**, with null
rates.

## Inventory witness categories before designing a real holdout

For a small synthetic planning exercise, run
`python -m live_ai_viewer.holdout_preflight --fixture tests/fixtures/holdout-synthetic-witnesses.jsonl`
from the source checkout (or pass the path to your local copy of the example
when using an installed package). The closed JSONL schema accepts only the
fixture's enum fields: synthetic provenance, declared speaker and addressee,
form, nickname, continuation, host-to-audience, and peak witness. It does not
accept sample identifiers, transcripts, URLs, timestamps, credentials,
predictions, scores, or media. Use a stable, trusted ordinary local file, not
a mounted remote path, special file, symlink, or device locator. This is not a
filesystem sandbox and does not discover remote mounts.

These are **assertions in a synthetic fixture**, not independently established
identities, addressees, causal links, or evidence about a real room. The report
shows one primary category per case, with separate reasons for cases needing
review. Unknown roles/witnesses, inconsistent declarations, missing address
evidence, and hearsay about a peak are not treated as established witnesses.
A continuation requires a declared link to the prior turn with the same author
and assistant in the same episode; adjacency alone needs review. A host's
room-wide question requires a declared explicit solicitation to the room, not
merely a host address or a question with no addressee. A peak requires declared
same-episode visual corroboration, not a single visible glimpse, hearsay, or
a different episode. Categories with zero rows expose coverage gaps without
invalidating a partial draft. A malformed, unknown, too-large, or duplicate-key
row rejects the whole input instead of appearing as a review case. Only counts
leave the command, not case rows.

This inventory does not assign reply/silence labels, call any model, measure
performance, prove representativeness, or certify that real data is anonymized.
A real holdout still needs lawful collection and consent, anonymization, and
blind human review/adjudication. This is separate from the frozen historic
Core46 draft and does not modify it.
