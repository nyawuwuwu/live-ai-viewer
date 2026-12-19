"""Operator drafts stay local; ASGI tests don't open a socket or call a model provider."""

import asyncio
import json
import os
import shutil
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite
import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from live_ai_viewer.config import AppConfig, PerceptionConfig, RulesConfig
from live_ai_viewer.core.actions import ActionExecutionRecord, ExecutionStatus, GiftProposal
from live_ai_viewer.safety.ledger import SQLiteLedger
from live_ai_viewer.server import manual_battery_value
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


def _service(tmp_path, *, room="demo_room", **kwargs):
    ledger = SQLiteLedger(tmp_path / "audit.sqlite")
    return ViewerService(
        room_id=room,
        owner_token=_OWNER,
        rules=RulesConfig(),
        ledger=ledger,
        gift_catalog=MOCK_GIFT_CATALOG,
        **kwargs,
    ), ledger


def _console(service, root):
    return OperatorConsole(
        service,
        data_dir=root,
        default_persona_text=_TEMPLATE,
        sensitive_values=(_OWNER, _AGENT),
    )


def _install(service, console, *, manual_note=False):
    app = create_http_app(service, operator_token=_OWNER, agent_token=_AGENT)
    install_operator_routes(app, console, operator_token=_OWNER, mount_manual_battery_note=manual_note)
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


async def test_review_seen_marker_sticks_across_service_recreation_and_never_changes_ledger(tmp_path):
    service, ledger = _service(tmp_path)
    await _unknown(ledger, execution_id="review-local")
    await _unknown(ledger, execution_id="review-other", room_id="other_room")
    await _unknown(ledger, execution_id="review-bili", platform="bilibili")
    before = await ledger.list_records()
    audit_bytes = ledger.path.read_bytes()
    sidecar = tmp_path / "operator-review.sqlite"
    app = _install(service, _console(service, tmp_path))
    async with _client(app, headers=_AUTH) as c:
        review = (await c.get("/v1/safety/review")).json()["records"]
        assert [r["execution_id"] for r in review] == ["review-local"]
        assert review[0]["seen_locally_at"] is None
        url = "/v1/safety/unknown/acknowledge"
        for record in ("review-other", "review-bili", "missing"):
            assert (await c.post(url, json={"execution_id": record})).status_code == 409
        assert not sidecar.exists()
        marked = (await c.post(url, json={"execution_id": "review-local"})).json()
        assert marked["seen_locally_at"] > 0 and marked["manual_review_required"]
        assert not marked["retry_allowed"] and marked["persistence"] == "private_local_audit"
        assert (await c.post(url, json={"execution_id": "review-local"})).json() == marked
        after = (await c.get("/v1/safety/review")).json()["records"][0]
        assert after["seen_locally_at"] == marked["seen_locally_at"]
        assert after["status"] == "UNKNOWN_TIMEOUT" and after["reserved_amount_cents"] == 20
        old = (await c.get("/v1/safety/unknown")).json()["records"][0]
        assert "seen_locally_at" not in old
    assert before == await ledger.list_records() and ledger.path.read_bytes() == audit_bytes
    assert sidecar.is_file()
    service.close()
    reopened, _ = _service(tmp_path)
    fresh = await _console(reopened, tmp_path).safety_review(_OWNER)
    assert fresh["persistence"] == "private_local_audit"
    assert fresh["records"][0]["seen_locally_at"] == marked["seen_locally_at"]
    reopened.close()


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


_REVIEW_URL = "/v1/safety/review"
_ACK_URL = "/v1/safety/unknown/acknowledge"
_SIDECAR = "operator-review.sqlite"


async def test_review_bound_to_actual_audit_instance_and_not_reset_by_ordinary_append(tmp_path):
    host, ledger = _service(tmp_path, wall_clock=lambda: 10)
    await _unknown(ledger, execution_id="repeatable-id")
    first = await _console(host, tmp_path).acknowledge(_OWNER, "repeatable-id")
    assert first["seen_locally_at"] == 10
    old_inode = ledger.path.stat().st_ino
    await _unknown(ledger, execution_id="other-valid")
    assert ledger.path.stat().st_ino == old_inode
    assert (await _console(host, tmp_path).safety_review(_OWNER))["records"][1]["seen_locally_at"] == 10
    host.close()

    copied = tmp_path / "different-audit.sqlite"
    shutil.copyfile(ledger.path, copied)
    assert copied.read_bytes() == ledger.path.read_bytes() and copied.stat().st_ino != old_inode
    copied.replace(ledger.path)  # Same exact logical receipts, different physical file.
    other, same_path_ledger = _service(tmp_path, wall_clock=lambda: 12)
    try:
        before = same_path_ledger.path.read_bytes()
        console = _console(other, tmp_path)
        assert [row["seen_locally_at"] for row in (await console.safety_review(_OWNER))["records"]] == [None, None]
        assert (await console.acknowledge(_OWNER, "repeatable-id"))["seen_locally_at"] == 12
        assert same_path_ledger.path.read_bytes() == before
    finally:
        other.close()


async def test_concurrent_repeated_owner_ack_keeps_first_time_and_original_budget(tmp_path):
    times = iter((15, 16, 17, 18))
    host, ledger = _service(tmp_path, wall_clock=lambda: next(times))
    await _unknown(ledger, execution_id="local")
    await _unknown(ledger, execution_id="local", room_id="other")
    original = await ledger.list_records()
    before = ledger.path.read_bytes()
    console = _console(host, tmp_path)
    initial = _install(host, console)
    async with _client(initial, headers=_AUTH) as client:
        replies = await asyncio.gather(*(
            client.post(_ACK_URL, json={"execution_id": "local"}) for _ in range(8)
        ))
        assert [reply.status_code for reply in replies] == [200] * 8
        assert {reply.json()["seen_locally_at"] for reply in replies} == {15}
        assert all(reply.json()["retry_allowed"] is False for reply in replies)
    assert next(times) == 16
    async with ledger._connect() as db:
        assert await ledger._gift_total(db, "1970-01-01", "CNY") == 40
    assert await ledger.list_records() == original and ledger.path.read_bytes() == before
    host.close()
    foreign, _ = _service(tmp_path, room="other")
    viewed = (await _console(foreign, tmp_path).safety_review(_OWNER))["records"][0]
    assert viewed["execution_id"] == "local" and viewed["seen_locally_at"] is None
    foreign.close()


@pytest.mark.parametrize("case", ["unrecognized", "symlink", "hardlink", "group_writable"])
async def test_review_rejects_unsafe_sidecar_without_touching_it_or_execution(tmp_path, case):
    host, ledger = _service(tmp_path)
    await _unknown(ledger, execution_id="local")
    before = ledger.path.read_bytes()
    sidecar = tmp_path / _SIDECAR
    target = tmp_path / "existing-unrelated"
    if case == "unrecognized":
        with closing(sqlite3.connect(sidecar)) as connection:
            connection.execute("CREATE TABLE unrelated_test(message TEXT)")
        target = sidecar
    elif case == "group_writable":
        if os.name != "posix":
            pytest.skip("POSIX mode assertion")
        sidecar.write_text("synthetic fixture")
        sidecar.chmod(0o660)
        target = sidecar
    else:
        target.write_text("synthetic fixture")
        if case == "symlink":
            try:
                sidecar.symlink_to(target)
            except OSError as exc:
                if os.name == "nt" and exc.winerror == 1314:
                    host.close()
                    pytest.skip("Windows account lacks the privilege to create symlinks")
                raise
        else:
            os.link(target, sidecar)
    existing = target.read_bytes()
    async with _client(_install(host, _console(host, tmp_path)), headers=_AUTH) as client:
        for resp in (await client.get(_REVIEW_URL),
                     await client.post(_ACK_URL, json={"execution_id": "local"})):
            assert resp.status_code == 503 and "operator_review_storage_unavailable" in resp.text
            assert str(tmp_path) not in resp.text and _OWNER not in resp.text
    assert ledger.path.read_bytes() == before and target.read_bytes() == existing
    host.close()


async def test_review_never_initializes_a_missing_or_nonlegacy_ledger(tmp_path):
    host, ledger = _service(tmp_path)
    console = _console(host, tmp_path)
    async with _client(_install(host, console), headers=_AUTH) as client:
        assert (await client.get(_REVIEW_URL)).json() == {
            "records": [], "persistence": "private_local_audit", "has_more_unreviewed": False,
        }
        assert (await client.post(_ACK_URL, json={"execution_id": "absent"})).status_code == 409
        assert not ledger.path.exists() and not (tmp_path / _SIDECAR).exists()
        await _unknown(ledger, execution_id="fixture")
        # An unknown nonzero marker stands in for an unsupported layout, not a conversion.
        with closing(sqlite3.connect(ledger.path)) as conn:
            conn.execute("PRAGMA user_version=713")
        before = ledger.path.read_bytes()
        assert (await client.get(_REVIEW_URL)).status_code == 503
        assert (await client.post(_ACK_URL, json={"execution_id": "fixture"})).status_code == 503
        assert not (tmp_path / _SIDECAR).exists() and ledger.path.read_bytes() == before
    host.close()


@pytest.mark.parametrize("commit_before_disconnect", [False, True])
async def test_disconnected_owner_ack_reports_neither_rollback_nor_fake_receipt(
    tmp_path, monkeypatch, commit_before_disconnect,
):
    times = iter((31, 32))
    host, ledger = _service(tmp_path, wall_clock=lambda: next(times))
    await _unknown(ledger, execution_id="local")
    before = ledger.path.read_bytes()
    reached, disconnected = asyncio.Event(), asyncio.Event()
    real_execute = aiosqlite.Connection.execute
    real_commit = aiosqlite.Connection.commit

    async def delayed_execute(db, sql, parameters=None):
        result = await real_execute(db, sql, parameters)
        if sql.startswith("INSERT INTO review.unknown_seen"):
            reached.set()
            await asyncio.Future()
        return result

    async def committed_but_no_response(db):
        await real_commit(db)
        reached.set()
        await asyncio.Future()

    # Delay only this fixture between its real SQLite operation and HTTP receipt.
    body = json.dumps({"execution_id": "local"}).encode()
    received = False
    sent = []

    async def receive():
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    console = _console(host, tmp_path)
    app = _install(host, console)
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "scheme": "http", "http_version": "1.1",
        "method": "POST", "path": _ACK_URL, "raw_path": _ACK_URL.encode(), "root_path": "",
        "query_string": b"", "client": ("127.0.0.1", 29531), "server": ("127.0.0.1", 8765),
        "headers": [(b"host", b"127.0.0.1:8765"), (b"content-type", b"application/json"),
                    (b"authorization", _AUTH["Authorization"].encode())],
    }
    with monkeypatch.context() as patch:
        if commit_before_disconnect:
            patch.setattr(aiosqlite.Connection, "commit", committed_but_no_response)
        else:
            patch.setattr(aiosqlite.Connection, "execute", delayed_execute)
        pending = asyncio.create_task(app(scope, receive, send))
        try:
            await asyncio.wait_for(reached.wait(), 2)
            disconnected.set()
            await asyncio.wait_for(pending, 2)
        finally:
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
    assert [message["status"] for message in sent if message["type"] == "http.response.start"] == [499]
    assert ledger.path.read_bytes() == before
    async with _client(app, headers=_AUTH) as client:
        observed = (await client.get(_REVIEW_URL)).json()["records"][0]["seen_locally_at"]
        assert observed == (31 if commit_before_disconnect else None)
        confirmed = (await client.post(_ACK_URL, json={"execution_id": "local"})).json()
        assert confirmed["seen_locally_at"] == (31 if commit_before_disconnect else 32)
        assert confirmed["manual_review_required"] and not confirmed["retry_allowed"]
    assert ledger.path.read_bytes() == before
    host.close()


async def _review_fixture(
    ledger, indexes, *, room="demo_room", platform="mock", status=ExecutionStatus.UNKNOWN_TIMEOUT,
):
    async with ledger._write() as db:
        for index in indexes:
            await ledger._insert(db, ActionExecutionRecord(
                execution_id=f"event-{index:03d}", platform=platform, room_id=room,
                proposal=GiftProposal(gift_id="mock_rose", count=1, reason="synthetic audit residue"),
                status=status, currency="CNY", reserved_amount_cents=1,
                created_at=24, updated_at=25,
            ))


@pytest.mark.parametrize("total,more", [(0, False), (19, False), (20, False), (21, True)])
async def test_unseen_boundary_without_sidecar_uses_tied_id_order_and_one_bit(tmp_path, total, more):
    host, ledger = _service(tmp_path)
    try:
        await _review_fixture(ledger, reversed(range(total)))
        await _review_fixture(ledger, range(25), room="other_room")
        await _review_fixture(ledger, range(25), platform="bilibili")
        await _review_fixture(ledger, range(40, 60), status=ExecutionStatus.PENDING)
        old_audit = ledger.path.read_bytes()
        async with _client(_install(host, _console(host, tmp_path)), headers=_AUTH) as client:
            body = (await client.get(_REVIEW_URL)).json()
            assert set(body) == {"records", "persistence", "has_more_unreviewed"}
            assert body["has_more_unreviewed"] is more
            assert [item["execution_id"] for item in body["records"]] == [
                f"event-{n:03d}" for n in range(min(total, 20))
            ]
            assert all(item["seen_locally_at"] is None for item in body["records"])
            assert not (tmp_path / _SIDECAR).exists()
            if total == 21:
                assert (await client.post(_ACK_URL, json={"execution_id": "event-000"})).status_code == 200
                updated = (await client.get(_REVIEW_URL)).json()
                assert updated["has_more_unreviewed"] is False  # 20 unseen + 1 seen.
                assert [row["execution_id"] for row in updated["records"]] == [
                    f"event-{n:03d}" for n in range(1, 21)
                ]
                assert all(row["seen_locally_at"] is None for row in updated["records"])
        assert ledger.path.read_bytes() == old_audit
    finally:
        host.close()


async def test_all_24_tied_unknown_records_reach_existing_owner_page_by_viewing(tmp_path):
    host, ledger = _service(tmp_path)
    try:
        await _review_fixture(ledger, reversed(range(24)))
        await _review_fixture(ledger, range(23), room="never_this_room")
        await _review_fixture(ledger, range(40, 64), status=ExecutionStatus.PENDING)
        before = ledger.path.read_bytes()
        received = set()
        async with _client(_install(host, _console(host, tmp_path)), headers=_AUTH) as client:
            legacy = (await client.get("/v1/safety/unknown")).json()
            for number in range(24):
                response = (await client.get(_REVIEW_URL)).json()
                page = response["records"]
                assert len(page) == 20
                remaining = [item["execution_id"] for item in page if item["seen_locally_at"] is None]
                assert remaining == [f"event-{n:03d}" for n in range(number, min(24, number + 20))]
                received.update(remaining)
                assert response["has_more_unreviewed"] == (number < 4)
                viewed = [item for item in page if item["seen_locally_at"] is not None]
                assert len(viewed) == 20 - len(remaining)
                assert all(x["status"] == "UNKNOWN_TIMEOUT" and x["manual_review_required"]
                           and x["retry_allowed"] is False for x in page)
                assert (await client.post(_ACK_URL, json={"execution_id": remaining[0]})).status_code == 200
            complete = (await client.get(_REVIEW_URL)).json()
            assert complete["has_more_unreviewed"] is False
            assert len(complete["records"]) == 20 and all(
                item["seen_locally_at"] is not None and item["status"] == "UNKNOWN_TIMEOUT"
                and item["manual_review_required"] and item["reserved_amount_cents"] == 1
                for item in complete["records"]
            )
            assert received == {f"event-{n:03d}" for n in range(24)}
            assert (await client.get("/v1/safety/unknown")).json() == legacy
            assert "has_more_unreviewed" not in legacy
            assert all("seen_locally_at" not in item for item in legacy["records"])

        assert ledger.path.read_bytes() == before
        # Many seen rows must not turn 20 unseen into an overflow hint. New
        # append-only history in this same physical file stays visible.
        await _review_fixture(ledger, reversed(range(70, 90)))
        scope_before = ledger.path.read_bytes()
        async with _client(_install(host, _console(host, tmp_path)), headers=_AUTH) as client:
            page = (await client.get(_REVIEW_URL)).json()
            assert page["has_more_unreviewed"] is False
            assert [entry["execution_id"] for entry in page["records"]] == [
                f"event-{n:03d}" for n in range(70, 90)
            ]
            assert all(entry["seen_locally_at"] is None for entry in page["records"])
            assert ledger.path.read_bytes() == scope_before
        # The initial before hash intentionally differs after seeding new history,
        # never from either endpoint. Reviews don't add to economic reservations.
        assert before != scope_before
        async with ledger._connect() as db:
            assert await ledger._gift_total(db, "1970-01-01", "CNY") == 91
    finally:
        host.close()


_NOTE = "/v1/operator/manual-battery-note"
_EMPTY_NOTE = {"battery": None, "recorded_at": None}


async def test_manual_battery_note_is_local_owner_state_separate_from_money_and_notifications(
    tmp_path, monkeypatch,
):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz):
            assert tz is UTC
            return cls(2026, 12, 18, 10, 20, 30, 123000, tzinfo=tz)

    monkeypatch.setattr(manual_battery_value, "datetime", FixedClock)
    notices = []
    service, ledger = _service(tmp_path, on_change=notices.append)
    await _unknown(ledger, execution_id="original-unchanged-unknown")
    app = _install(service, _console(service, tmp_path), manual_note=True)
    paths = ("/v1/settings", "/v1/gifts", "/v1/safety/review", "/v1/operator/export")
    digest_before = {entry.name: entry.read_bytes() for entry in tmp_path.iterdir()}

    async with _client(app, headers=_AUTH) as owner, _client(app, headers=_AGENT_AUTH) as agent:
        invite = (await owner.post("/v1/agent/invite")).json()["invite_token"]
        lease = (await agent.post("/v1/agent-rpc/bind_agent_session", json={
            "arguments": {"invite_token": invite, "session_id": "synthetic-note-agent"},
        })).json()["result"]["session_token"]

        async def agent_budget():
            return (await agent.post("/v1/agent-rpc/get_safety_status", json={
                "arguments": {"session_token": lease},
            })).json()

        safety = await agent_budget()
        before = [await owner.get(path) for path in paths]
        assert all(reply.status_code == 200 for reply in before)
        assert before[2].json()["records"][0]["reserved_amount_cents"] == 20
        notices.clear()
        with service.human_change_subscription(_OWNER) as feed:
            assert feed is not None
            response = await owner.get(_NOTE)
            assert response.json() == _EMPTY_NOTE and response.headers["cache-control"] == "no-store"
            for value in (0, 29, 2**53 - 1):
                result = await owner.put(_NOTE, json={"battery": value})
                assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
                assert result.json() == {"battery": value, "recorded_at": "2026-12-18T10:20:30.123Z"}
                assert (await owner.get(_NOTE)).json() == result.json()

            for invalid in (
                b'{"battery":true}', b'{"battery":1.0}', b'{"battery":"1"}',
                b'{"battery":-1}', b'{"battery":9007199254740992}', b'{}',
                b'{"battery":1,"recorded_at":"operator-supplied"}', b'{"battery":1,"battery":2}',
                b'{"battery":{"balance":1}}', b'{"battery":1}' + b' ' * 65,
            ):
                result = await owner.put(_NOTE, content=invalid, headers={"Content-Type": "application/json"})
                assert result.status_code in (400, 413) and b"operator-supplied" not in result.content
            assert (await owner.get(_NOTE + "?scope=external")).status_code == 400
            assert (await owner.put(_NOTE, json={"battery": 2}, headers={"Origin": "http://example.invalid"})).status_code == 403
            assert (await agent.get(_NOTE)).status_code == 401
            assert (await agent.put(_NOTE, json={"battery": 2})).status_code == 401
            async with _client(app) as anonymous:
                assert (await anonymous.get(_NOTE)).status_code == 401
                assert (await anonymous.put(_NOTE, json={"battery": 2})).status_code == 401
            unknown = await agent.post("/v1/agent-rpc/manual_battery_note", json={})
            assert unknown.status_code == 404
            assert (await owner.get(_NOTE)).json()["battery"] == 2**53 - 1
            assert [response.json() for response in before] == [
                (await owner.get(path)).json() for path in paths
            ]
            assert await agent_budget() == safety
            assert not notices
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.02):
                    await feed.next_changes()

        assert (await owner.put(_NOTE, json={"battery": None})).json() == _EMPTY_NOTE
        assert (await owner.put(_NOTE, json={"battery": 42})).json()["battery"] == 42

    assert digest_before == {entry.name: entry.read_bytes() for entry in tmp_path.iterdir()}
    service.close()

    # A fresh standard app/console resurrects no note from the existing audit directory.
    fresh, _ = _service(tmp_path)
    async with _client(_install(fresh, _console(fresh, tmp_path), manual_note=True), headers=_AUTH) as owner:
        assert (await owner.get(_NOTE)).json() == _EMPTY_NOTE
        assert (await owner.get("/v1/safety/review")).json()["records"][0]["reserved_amount_cents"] == 20
    fresh.close()


async def test_manual_battery_note_is_not_a_default_operator_route_on_other_apps(tmp_path):
    service, _ = _service(tmp_path)
    for app in (
        create_http_app(service, operator_token=_OWNER, agent_token=_AGENT),
        _install(service, _console(service, tmp_path)),
    ):
        async with _client(app, headers=_AUTH) as owner:
            assert (await owner.get(_NOTE)).status_code == 404
            assert (await owner.put(_NOTE, json={"battery": 0})).status_code == 404
    service.close()


async def test_manual_battery_note_rechecks_live_owner_after_awaiting_request_body(tmp_path):
    service, _ = _service(tmp_path)
    app = _install(service, _console(service, tmp_path), manual_note=True)
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed_body():
        entered.set()
        await release.wait()
        yield b'{"battery":614}'

    async with _client(app, headers=_AUTH) as owner:
        assert (await owner.put(_NOTE, json={"battery": 29})).json()["battery"] == 29
        async with asyncio.timeout(2):
            pending = asyncio.create_task(owner.put(
                _NOTE, content=delayed_body(), headers={"Content-Type": "application/json"},
            ))
            await entered.wait()
            service.close()
            release.set()
            blocked = await pending
        assert blocked.status_code == 403
        assert blocked.json() == {"error": "authority_denied"}
        for response in (await owner.get(_NOTE), await owner.put(_NOTE, json={"battery": 9})):
            assert response.status_code == 403
            assert response.json() == {"error": "authority_denied"}
