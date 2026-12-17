import pytest

from live_ai_viewer.cli import main


@pytest.mark.parametrize(("owner", "agent"), [(None, None), ("short", None), ("m" * 40, "m" * 40)])
def test_cli_refuses_before_db_creation(owner, agent, tmp_path, monkeypatch, capsys):
    for name, value in [("LIVE_AI_VIEWER_API_TOKEN", owner), ("LIVE_AI_VIEWER_AGENT_TOKEN", agent)]:
        if value:
            monkeypatch.setenv(name, value)
        else:
            monkeypatch.delenv(name, raising=False)
    target = tmp_path / "new"
    assert main(["serve-api", "--data-dir", str(target)]) == 2
    assert not target.exists()
    if owner:
        assert owner not in capsys.readouterr().err


def test_stdio_proxy_cannot_fall_back_to_owner_key(monkeypatch, capsys):
    monkeypatch.setenv("LIVE_AI_VIEWER_API_TOKEN", "private_synthetic_owner" * 2)
    monkeypatch.delenv("LIVE_AI_VIEWER_AGENT_TOKEN", raising=False)
    assert main(["serve-mcp"]) == 2
    assert "private_synthetic" not in capsys.readouterr().err


def test_cli_cannot_contact_remote_api_origin(monkeypatch, capsys):
    monkeypatch.setenv("LIVE_AI_VIEWER_AGENT_TOKEN", "private_synthetic_agent" * 2)
    assert main(["serve-mcp", "--api-origin", "https://example.invalid/api"]) == 2
    assert "private_synthetic" not in capsys.readouterr().err


@pytest.mark.asyncio
async def test_preload_scopes_validated_local_fixture_and_rejects_incomplete_file(tmp_path):
    import json

    from live_ai_viewer.server_cli import _prime_mock_fixture

    class Consumer:
        def __init__(self):
            self.events = []

        def ingest_mock_event(self, evt):
            self.events.append(evt)
            return True

    c = Consumer()
    fixture = tmp_path / "events.jsonl"
    rows = [
        {
            "kind": "room_status",
            "platform": "mock",
            "room_id": r,
            "ts": i + 1,
            "title": "synthetic",
            "host_name": "fixture",
            "is_live": True,
        }
        for i, r in enumerate(["demo_room", "other_room"])
    ]
    good = "\n".join(json.dumps(row) for row in rows) + "\n"
    fixture.write_text(good, encoding="utf-8")
    assert await _prime_mock_fixture(c, fixture, "demo_room") == 1
    assert [e.room_id for e in c.events] == ["demo_room"]
    fixture.write_text(good + "{invalid}", encoding="utf-8")
    with pytest.raises(ValueError):
        await _prime_mock_fixture(c, fixture, "demo_room")
    assert len(c.events) == 1
