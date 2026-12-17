"""Operator drafts stay local; ASGI tests don't open a socket or call a model provider."""

import json
import os
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from live_ai_viewer.config import AppConfig, PerceptionConfig, RulesConfig
from live_ai_viewer.core.actions import ActionExecutionRecord, ExecutionStatus, GiftProposal
from live_ai_viewer.safety.ledger import SQLiteLedger
from live_ai_viewer.server import operator_console as store_module
from live_ai_viewer.server.http_api import create_http_app
from live_ai_viewer.server.operator_console import (
    MOCK_GIFT_CATALOG,
    OperatorConsole,
    OperatorRevisionError,
    OperatorStorageError,
    PersonaDraft,
)
from live_ai_viewer.server.operator_routes import install_operator_routes
from live_ai_viewer.server.service import ViewerService

pytestmark = pytest.mark.asyncio
_OWNER = "test-owner-demo-fake-credentials-2026"
_AGENT = "test-agent-demo-fake-credentials-2026"
_AUTH = {"Authorization": f"Bearer {_OWNER}"}
_AGENT_AUTH = {"Authorization": f"Bearer {_AGENT}"}
_TEMPLATE = (Path(__file__).resolve().parents[1] / "configs/personas/default.example.md").read_text(
    encoding="utf-8"
)
_FILE = "operator-drafts.json"


def _service(tmp_path, *, room="demo_room"):
    ledger = SQLiteLedger(tmp_path / "audit.sqlite")
    return ViewerService(
        room_id=room,
        owner_token=_OWNER,
        rules=RulesConfig(),
        ledger=ledger,
        gift_catalog=MOCK_GIFT_CATALOG,
    ), ledger


def _console(service, root):
    return OperatorConsole(
        service,
        data_dir=root,
        default_persona_text=_TEMPLATE,
        sensitive_values=(_OWNER, _AGENT),
    )


def _install(service, console):
    app = create_http_app(service, operator_token=_OWNER, agent_token=_AGENT)
    install_operator_routes(app, console, operator_token=_OWNER)
    return app


@asynccontextmanager
async def _client(app, *, headers=None):
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 29531))
    async with httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1:8765", headers=headers
    ) as client:
        yield client


async def _unknown(ledger, *, execution_id, platform="mock", room_id="demo_room"):
    pending = ActionExecutionRecord(
        execution_id=execution_id,
        platform=platform,
        room_id=room_id,
        proposal=GiftProposal(gift_id="mock_rose", count=1, reason="private review context"),
        status=ExecutionStatus.PENDING,
        currency="CNY",
        reserved_amount_cents=20,
        created_at=1,
        updated_at=1,
    )
    await ledger._reserve_pending(pending, daily_gift_cap_cents=100)
    return await ledger._settle_outcome(
        platform, room_id, execution_id, TimeoutError(), updated_at=2
    )


async def test_owner_persona_default_is_approved_template_and_preview_is_canned(tmp_path):
    service, _ = _service(tmp_path)
    console = _console(service, tmp_path)
    async with _client(_install(service, console), headers=_AUTH) as client:
        initial = (await client.get("/v1/persona")).json()
        assert initial == {
            "name": "default",
            "instructions": _TEMPLATE,
            "revision": 0,
            "persistence": "private_local_draft",
            "applied": False,
        }
        assert not (tmp_path / _FILE).exists()
        response = await client.post("/v1/persona/preview")
        assert response.status_code == 200
        preview = response.json()
        assert preview["mode"] == "fake_preview" and preview["persona_revision"] == 0
        assert preview["proposal"]["proposal_type"] == "send_message"
        assert preview["external_model_calls"] == 0 and not preview["applied"]
        assert "观众人设模板" not in response.text
        assert not (tmp_path / "audit.sqlite").exists()  # no audit proposal from preview
        assert not (tmp_path / _FILE).exists()


async def test_revisions_across_two_instances_and_restart_preserve_exact_text(tmp_path):
    service, _ = _service(tmp_path)
    first, second = _console(service, tmp_path), _console(service, tmp_path)
    initial = first.persona(_OWNER)
    original = "本地默认设定\r\n\r\n纯草稿，不应用。\n"
    assert (
        first.save_persona(_OWNER, PersonaDraft(name="小龙", instructions=original))["revision"]
        == 1
    )
    with pytest.raises(OperatorRevisionError):
        second.save_persona(
            _OWNER, PersonaDraft(name="late", instructions="stale", revision=initial["revision"])
        )
    second.save_model_perception(
        _OWNER,
        perception=PerceptionConfig(mode="omni_direct", vision_enabled=True),
        revision=0,
        draft_provider="gemini_native",
    )
    fresh, _ = _service(tmp_path)
    reopened = _console(fresh, tmp_path)
    assert reopened.persona(_OWNER)["instructions"] == original
    model = reopened.model_perception(_OWNER)
    assert model["draft_provider"] == "gemini_native"
    assert model["perception"]["mode"] == "omni_direct"
    assert model["provider"] == model["model"] == "fake"
    assert model["effective_mode"] == "text_only"
    assert not model["external_connection_enabled"] and not model["applied"]
    exported = reopened.export(_OWNER)
    assert exported["persona_markdown"] == original
    config = AppConfig.model_validate(exported["offline_config"])
    assert config.llm.provider == "fake" and config.perception.mode == "text_only"
    raw = json.loads((tmp_path / _FILE).read_bytes())
    assert set(raw) == {"schema_version", "room_id", "persona", "model_draft"}
    assert not any(token in json.dumps(raw) for token in (_OWNER, _AGENT))
    expected = {_FILE} | ({".operator-drafts.lock"} if os.name == "nt" else set())
    assert {item.name for item in tmp_path.iterdir()} == expected
    if os.name == "posix":
        assert (tmp_path / _FILE).stat().st_mode & 0o777 == 0o600


async def test_invalid_conflicting_and_credential_bodies_are_never_saved(tmp_path):
    service, _ = _service(tmp_path)
    console = _console(service, tmp_path)
    async with _client(_install(service, console), headers=_AUTH) as c:
        valid = {"name": "本地人格", "instructions": "普通话聊天", "revision": 0}
        for change in (
            {"instructions": f"wrong {_OWNER}"},
            {"instructions": f"wrong {_AGENT}"},
            {"instructions": "api_key=synthetic-unsafe-key"},
            {"instructions": "试" * 1400},
            {"base_url": "https://example.invalid"},
            {"revision": False},
        ):
            response = await c.put("/v1/persona", json={**valid, **change})
            assert response.status_code == 400
            assert not (tmp_path / _FILE).exists()
            assert all(value not in response.text for value in (_OWNER, _AGENT, "synthetic-unsafe"))
        assert (
            await c.put("/v1/persona", json={"name": "x", "instructions": "x"})
        ).status_code == 400
        assert (await c.put("/v1/persona", json=valid)).status_code == 200
        raw = (tmp_path / _FILE).read_bytes()
        assert (await c.put("/v1/persona", json=valid)).status_code == 409
        model = (await c.get("/v1/model-perception")).json()
        payload = {"revision": 0, "perception": model["perception"]}
        for change in (
            {"base_url": "http://127.0.0.1:9999"},
            {"api_key": "secret"},
            {"draft_provider": "unknown"},
            {"perception": {**model["perception"], "model_path": "/tmp/forbidden"}},
            {"perception": {**model["perception"], "vad_max_clip_sec": 61}},
        ):
            assert (
                await c.put("/v1/model-perception", json={**payload, **change})
            ).status_code == 400
        assert (tmp_path / _FILE).read_bytes() == raw


async def test_wrong_room_or_invalid_draft_file_is_not_overwritten(tmp_path):
    service, _ = _service(tmp_path)
    original = _console(service, tmp_path)
    original.save_persona(_OWNER, PersonaDraft(name="first", instructions="one room"))
    raw = (tmp_path / _FILE).read_bytes()
    foreign_service, _ = _service(tmp_path, room="somewhere_else")
    wrong_room = _console(foreign_service, tmp_path)
    with pytest.raises(OperatorStorageError):
        wrong_room.save_persona(_OWNER, PersonaDraft(name="second", instructions="other room"))
    assert (tmp_path / _FILE).read_bytes() == raw

    (tmp_path / _FILE).write_bytes(b"{}")  # existing private file, invalid format
    async with _client(_install(service, original), headers=_AUTH) as c:
        response = await c.get("/v1/persona")
        assert response.status_code == 503
        assert _FILE not in response.text
    assert (tmp_path / _FILE).read_bytes() == b"{}"


@pytest.mark.parametrize("hardlink", [False, True])
async def test_linked_files_never_expose_or_replace_a_user_template(tmp_path, hardlink):
    source = tmp_path / "trusted-template.md"
    source.write_bytes(b"keep original template")
    source.chmod(0o600)
    path = tmp_path / _FILE
    try:
        if hardlink:
            os.link(source, path)
        else:
            path.symlink_to(source)
    except (OSError, NotImplementedError):
        pytest.skip("this environment does not create these links")
    source_data = source.read_bytes()
    service, _ = _service(tmp_path)
    console = _console(service, tmp_path)
    with pytest.raises(OperatorStorageError):
        console.persona(_OWNER)
    with pytest.raises(OperatorStorageError):
        console.save_persona(_OWNER, PersonaDraft(name="cannot", instructions="override template"))
    assert source.read_bytes() == source_data and path.read_bytes() == source_data


async def test_failed_atomic_replace_preserves_draft_and_removes_transient_files(
    tmp_path, monkeypatch
):
    service, _ = _service(tmp_path)
    console = _console(service, tmp_path)
    console.save_persona(_OWNER, PersonaDraft(name="first", instructions="keep present"))
    path = tmp_path / _FILE
    content = path.read_bytes()

    def denied(*_):
        raise OSError("simulated filesystem failure with local path")

    with monkeypatch.context() as patch:
        patch.setattr(store_module.os, "replace", denied)
        with pytest.raises(OperatorStorageError, match="could not confirm"):
            console.save_persona(
                _OWNER, PersonaDraft(name="next", instructions="new but failed", revision=1)
            )
    assert path.read_bytes() == content
    expected = {_FILE} | ({".operator-drafts.lock"} if os.name == "nt" else set())
    assert {item.name for item in tmp_path.iterdir()} == expected
    assert console.persona(_OWNER)["revision"] == 1


async def test_catalog_proposal_state_is_mock_only_and_keeps_pause(tmp_path):
    service, _ = _service(tmp_path)
    console = _console(service, tmp_path)
    async with _client(_install(service, console), headers=_AUTH) as c:
        assert (await c.post("/v1/safety/pause")).status_code == 200
        view = (await c.get("/v1/gifts")).json()
        entries = view["gifts"]
        assert view["platform"] == "mock"
        assert {item["gift_id"] for item in entries} == {"mock_rose", "mock_star"}
        assert all(
            type(item["unit_price_cents"]) is int and not item["allowlisted"] for item in entries
        )
        assert (await c.put("/v1/gifts", json={"allowed_gift_ids": ["unknown"]})).status_code == 400
        updated = await c.put("/v1/gifts", json={"allowed_gift_ids": ["mock_rose"]})
        assert updated.status_code == 200
        assert [x["gift_id"] for x in updated.json()["gifts"] if x["allowlisted"]] == ["mock_rose"]
        settings = (await c.get("/v1/settings")).json()
        assert settings["allowed_gift_ids"] == {"mock": ["mock_rose"]}
        assert settings["execution_mode"] == "proposal_only" and not settings["enable_gift"]
        assert (await c.get("/v1/status")).json()["safety"]["paused"]


async def test_review_seen_marker_is_local_sticky_for_process_and_never_changes_ledger(tmp_path):
    service, ledger = _service(tmp_path)
    await _unknown(ledger, execution_id="review-local")
    await _unknown(ledger, execution_id="review-other", room_id="other_room")
    await _unknown(ledger, execution_id="review-bili", platform="bilibili")
    before = await ledger.list_records()
    app = _install(service, _console(service, tmp_path))
    async with _client(app, headers=_AUTH) as c:
        review = (await c.get("/v1/safety/review")).json()["records"]
        assert [r["execution_id"] for r in review] == ["review-local"]
        assert review[0]["seen_locally_at"] is None
        url = "/v1/safety/unknown/acknowledge"
        for record in ("review-other", "review-bili", "missing"):
            assert (await c.post(url, json={"execution_id": record})).status_code == 409
        marked = (await c.post(url, json={"execution_id": "review-local"})).json()
        assert marked["seen_locally_at"] > 0 and marked["manual_review_required"]
        assert not marked["retry_allowed"] and marked["persistence"] == "process_only"
        assert (await c.post(url, json={"execution_id": "review-local"})).json() == marked
        after = (await c.get("/v1/safety/review")).json()["records"][0]
        assert after["seen_locally_at"] == marked["seen_locally_at"]
        assert after["status"] == "UNKNOWN_TIMEOUT" and after["reserved_amount_cents"] == 20
        old = (await c.get("/v1/safety/unknown")).json()["records"][0]
        assert "seen_locally_at" not in old
    assert before == await ledger.list_records()
    fresh = await _console(service, tmp_path).safety_review(_OWNER)
    assert fresh["records"][0]["seen_locally_at"] is None


async def test_operator_endpoints_denied_to_agent_bearer_and_not_an_agent_tool(tmp_path):
    service, _ = _service(tmp_path)
    console = _console(service, tmp_path)
    with pytest.raises(ValueError, match="authenticated loopback boundary"):
        install_operator_routes(FastAPI(), console, operator_token=_OWNER)

    app = _install(service, console)
    async with _client(app, headers=_AGENT_AUTH) as c:
        for method, url in (
            ("GET", "/v1/persona"),
            ("PUT", "/v1/persona"),
            ("POST", "/v1/persona/preview"),
            ("GET", "/v1/model-perception"),
            ("PUT", "/v1/model-perception"),
            ("GET", "/v1/operator/export"),
            ("GET", "/v1/gifts"),
            ("PUT", "/v1/gifts"),
            ("GET", "/v1/safety/review"),
            ("POST", "/v1/safety/unknown/acknowledge"),
        ):
            answer = await c.request(method, url)
            assert answer.status_code == 401 and _OWNER not in answer.text
        result = await c.post("/v1/agent-rpc/save_persona", json={"arguments": {}})
        assert result.status_code == 404


async def test_in_memory_draft_label_and_falsy_config_revision(tmp_path):
    service, _ = _service(tmp_path)
    console = _console(service, None)
    saved = console.save_persona(_OWNER, PersonaDraft(name="temporary", instructions="test"))
    assert saved["persistence"] == "process_only"
    assert not (tmp_path / _FILE).exists()
    with pytest.raises(ValidationError):
        PersonaDraft.model_validate({"name": "x", "instructions": "a", "revision": True})


async def test_contended_writer_releases_os_lock_and_preserves_committed_revision(tmp_path):
    service, _ = _service(tmp_path)
    first, other = _console(service, tmp_path), _console(service, tmp_path)
    with first._lock(), pytest.raises(OperatorRevisionError, match="busy"):
        other.save_persona(_OWNER, PersonaDraft(name="collision", instructions="wait"))
    assert not (tmp_path / _FILE).exists()
    other.save_persona(_OWNER, PersonaDraft(name="saved", instructions="after release"))
    assert first.persona(_OWNER)["revision"] == 1


async def test_body_limit_counts_escaped_encoding_separately_from_utf8_draft_size(tmp_path):
    service, _ = _service(tmp_path)
    async with _client(_install(service, _console(service, tmp_path)), headers=_AUTH) as c:
        raw = b'{"name":"escaped","instructions":"' + b"\\u005c" * 4096 + b'","revision":0}'
        assert 8192 < len(raw) < 32768
        response = await c.put(
            "/v1/persona", content=raw, headers={"content-type": "application/json"}
        )
        assert response.status_code == 200
        assert response.json()["instructions"] == "\\" * 4096
