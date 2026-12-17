import json

import httpx
import pytest
from pydantic import ValidationError

from live_ai_viewer.config import LLMConfig, PerceptionConfig
from live_ai_viewer.decision.llm_client import FakeLLMClient, create_llm_client
from live_ai_viewer.decision.persona import Persona
from live_ai_viewer.evaluation import score
from live_ai_viewer.evaluation_inference import (
    HeldOutTextItem,
    IncompleteHeldOutRun,
    infer_held_out_text,
)

_ITEMS = (
    HeldOutTextItem(item_id="never-model-001", selected=False),
    HeldOutTextItem(
        item_id="never-model-002", selected=True, history=("先前",), incoming_text="问候"
    ),
    HeldOutTextItem(item_id="never-model-003", selected=True, incoming_text="不需要回复"),
)


def _reply(decision):
    return httpx.Response(
        200,
        json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(decision)}}]},
    )


def _client(handler, mode="text_only"):
    return create_llm_client(
        LLMConfig(provider="openai_compat", model="synthetic", base_url="http://127.0.0.1:8097/v1"),
        PerceptionConfig(mode=mode),
        persona=Persona("Fixture", ""),
        transport=httpx.MockTransport(handler),
        environment={},
    )


@pytest.mark.asyncio
async def test_private_text_preflight_selected_calls_and_scoring_compatible_records(tmp_path):
    records = []

    def handler(req):
        payload = json.loads(req.content)
        records.append(payload)
        user = payload["messages"][1]["content"]
        assert "never-model" not in user and "synthetic-speaker" not in user
        assert "tools" not in payload
        if "问候" in user:
            assert "先前" in user
            return _reply({"proposal_type": "send_message", "text": "你好", "reason": "greeting"})
        assert "不需要回复" in user and "问候" not in user
        return _reply({"proposal_type": "silence", "reason": "does not need reply"})

    result = await infer_held_out_text(
        _ITEMS, client=_client(handler), confirm_deidentified_text_processing=True, request_budget=2
    )
    assert len(records) == result.model_calls == 2
    assert [row.predicted for row in result.predictions] == ["silence", "reply", "silence"]
    labels, predictions = tmp_path / "labels.jsonl", tmp_path / "predictions.jsonl"
    labels.write_text(
        "".join(
            json.dumps({"item_id": i.item_id, "expected": expected}) + "\n"
            for i, expected in zip(_ITEMS, ["reply", "silence", "silence"], strict=True)
        ),
        encoding="utf8",
    )
    predictions.write_text(
        "".join(json.dumps(p.to_record()) + "\n" for p in result.predictions), encoding="utf8"
    )
    metrics = score(labels, predictions)
    assert metrics["false_reply_rate"] == 0.5 and metrics["missed_reply_rate"] == 1


@pytest.mark.asyncio
async def test_failure_does_not_export_partial_or_relabel_transport_error_as_silence():
    attempts = 0

    def handler(_req):
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            return httpx.Response(500, text="secret raw server failure")
        return _reply({"proposal_type": "silence", "reason": "irrelevant text"})

    with pytest.raises(IncompleteHeldOutRun) as error:
        await infer_held_out_text(
            _ITEMS,
            client=_client(handler),
            confirm_deidentified_text_processing=True,
            request_budget=3,
        )
    assert error.value.attempted_calls == attempts == 2
    assert "secret" not in str(error.value)


@pytest.mark.asyncio
async def test_no_traffic_if_no_consent_budget_short_duplicates_or_non_text_client():
    def unexpected(_req):
        pytest.fail("failed preflight must not contact a model")

    for items, budget, consent, client in (
        (_ITEMS, 2, False, _client(unexpected)),
        (_ITEMS, 1, True, _client(unexpected)),
        (_ITEMS[:1], 1, True, _client(unexpected)),
        (_ITEMS + _ITEMS[:1], 3, True, _client(unexpected)),
        (_ITEMS, 3, True, _client(unexpected, "asr_plus_vision")),
        (_ITEMS, 3, True, FakeLLMClient()),
    ):
        with pytest.raises(ValueError):
            await infer_held_out_text(
                items,
                client=client,
                confirm_deidentified_text_processing=consent,
                request_budget=budget,
            )


def test_human_label_and_unreviewed_large_data_are_rejected():
    with pytest.raises(ValidationError):
        HeldOutTextItem.model_validate(
            {"item_id": "a", "selected": True, "incoming_text": "hi", "expected": "reply"}
        )
    with pytest.raises(ValidationError):
        HeldOutTextItem(item_id="a", selected=True, incoming_text="x" * 321)
