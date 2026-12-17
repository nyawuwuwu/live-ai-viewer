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


def test_check_data_directory_before_any_sqlite_open(tmp_path):
    from live_ai_viewer.server_cli import _data_directory

    private = tmp_path / "private"
    assert _data_directory(private) == private.resolve()
    other = tmp_path / "other"
    other.mkdir()
    link = tmp_path / "alias"
    try:
        link.symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip("local symlinks unavailable")
    with pytest.raises(ValueError):
        _data_directory(link)
    (private / "memory.sqlite").symlink_to(other / "not-a-state-db")
    with pytest.raises(ValueError):
        _data_directory(private)
    assert not (private / "audit.sqlite").exists() and list(other.iterdir()) == []


@pytest.mark.skipif(__import__("os").name != "posix", reason="POSIX directory modes only")
def test_posix_public_or_traversable_state_root_is_refused_without_rewriting(tmp_path):
    import stat

    from live_ai_viewer.server_cli import _data_directory

    chosen = tmp_path / "existing"
    chosen.mkdir(mode=0o700)
    chosen.chmod(0o755)
    with pytest.raises(ValueError):
        _data_directory(chosen)
    assert stat.S_IMODE(chosen.stat().st_mode) == 0o755
    assert list(chosen.iterdir()) == []
    chosen.chmod(0o700)
    assert _data_directory(chosen) == chosen.resolve()


@pytest.mark.parametrize(
    ("command", "flag", "source"),
    [
        ("serve-api", "--rules", "execution_mode: live\nenable_message: true\nenable_gift: true\n"),
        ("ui", "--config", "target:\n  platform: bilibili\n  room_id: '101'\n"),
    ],
)
def test_control_plane_refuses_real_room_or_live_policy_before_bind_or_state(
    tmp_path, monkeypatch, capsys, command, flag, source
):
    uvicorn = pytest.importorskip("uvicorn")
    from live_ai_viewer.memory.store import MemoryStore

    async def unexpected(*args, **kwargs):
        pytest.fail("a refused configuration started the server or opened a database")

    monkeypatch.setattr(uvicorn.Server, "serve", unexpected)
    monkeypatch.setattr(MemoryStore, "open", unexpected)
    owner = "synthetic_owner_token_for_cli_filter_only"
    monkeypatch.setenv("LIVE_AI_VIEWER_API_TOKEN", owner)
    monkeypatch.delenv("LIVE_AI_VIEWER_AGENT_TOKEN", raising=False)
    input_path = tmp_path / "config.yml"
    data_path = tmp_path / "not-created"
    input_path.write_text(source, encoding="utf-8")
    assert main([command, flag, str(input_path), "--data-dir", str(data_path)]) == 2
    assert not data_path.exists()
    output = capsys.readouterr()
    assert not output.out and output.err.startswith("server: could not start")
    assert owner not in output.err
