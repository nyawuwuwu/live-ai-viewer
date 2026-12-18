import os
import subprocess
import sys
from pathlib import Path

import pytest

from live_ai_viewer import text_acceptance
from live_ai_viewer.evaluation_inference import HeldOutTextItem

_ROOT = Path(__file__).resolve().parents[1]


def test_real_cli_refuses_altered_corpus_without_emitting_private_input(tmp_path):
    path = tmp_path / "core46-inputs.jsonl"
    path.write_bytes(b"synthetic-personal-marker: not a frozen fixture")
    local_env = {
        key: os.environ[key]
        for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR")
        if key in os.environ
    }
    proc = subprocess.run(
        [sys.executable, "-m", "live_ai_viewer.text_acceptance", "--dataset-dir", str(tmp_path)],
        cwd=tmp_path,
        env={**local_env, "PYTHONPATH": str(_ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=6,
        check=False,
    )
    assert proc.returncode == 2 and not proc.stdout
    assert proc.stderr == "text-acceptance: frozen synthetic validation failed; no report produced\n"


def test_bad_frozen_sha_never_binds_a_stub(tmp_path, monkeypatch, capsys):
    file = tmp_path / "core46-inputs.jsonl"
    file.write_text("changed synthetic fixture", encoding="utf-8")

    def must_not_bind(*_args, **_kwargs):
        pytest.fail("invalid frozen inputs reached the localhost test stub")

    monkeypatch.setattr(text_acceptance, "_LoopbackStub", must_not_bind)
    assert text_acceptance.main(["--dataset-dir", str(tmp_path)]) == 2
    observed = capsys.readouterr()
    assert not observed.out and "changed synthetic fixture" not in observed.err


def test_prior_trace_compares_virtual_cooldown_and_cancelled_priority():
    assert text_acceptance._clock_dispatch("cool_priority", "小橘请看") == [
        {"kind": "mention", "scheduled_at": 2.0, "dispatched_at": 15.0}
    ]
    assert text_acceptance._clock_dispatch("ended_queued", "小橘请看") == []
    assert text_acceptance._clock_dispatch("cool_ordinary", "没有点名的测试内容") == []


@pytest.mark.asyncio
async def test_real_socket_stub_no_ambient_credentials_distinguishes_failures(monkeypatch):
    monkeypatch.setenv("LIVE_AI_VIEWER_LLM_API_KEY", "test-only-not-an-actual-key")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    items = (
        HeldOutTextItem(item_id="never-in-wire-001", selected=True, incoming_text="合成样例甲"),
        HeldOutTextItem(item_id="never-in-wire-002", selected=False, incoming_text="合成样例乙"),
        HeldOutTextItem(item_id="never-in-wire-003", selected=True, incoming_text="合成样例丙"),
    )
    result = await text_acceptance._protocol(items, {item.item_id for item in items})
    assert result["accepted_stub_http_requests"] == 2
    assert result["completed_prediction_rows"] == 3
    assert result["stub_reply_responses"] == result["stub_silence_responses"] == 1
    assert result["under_budget_requests"] == result["external_provider_requests"] == 0
    assert result["non_trigger_rows_without_model_request"] == 1
    assert result["failure_probes"] == {
        error: {
            "attempted": 2,
            "failure_classified_as_silence": False,
            "predictions_returned": 0,
            "run_completed": False,
        }
        for error in ("http_error", "malformed")
    }
