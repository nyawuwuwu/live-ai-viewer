from pathlib import Path
from types import SimpleNamespace

import pytest

from live_ai_viewer import bilibili_smoke, cli
from live_ai_viewer.config import AppConfig, TargetConfig
from live_ai_viewer.platforms.bilibili.open_live import OpenLiveEventSource
from live_ai_viewer.platforms.registry import PlatformRegistry

_FIXTURE = Path(__file__).parent / "fixtures" / "sample_events.jsonl"


def _registry_tracer(trace):
    class TracedRegistry(PlatformRegistry):
        def register(self, name, factory):
            trace.append(("register", name))
            return super().register(name, factory)

        def create(self, name, **kwargs):
            trace.append(("create", name))
            adapter = super().create(name, **kwargs)
            trace.append(("adapter", adapter))
            return adapter

    return TracedRegistry


@pytest.mark.asyncio
async def test_replay_selects_only_builtin_mock_and_preserves_reproducibility(
    tmp_path, monkeypatch
):
    trace = []
    monkeypatch.setattr(cli, "PlatformRegistry", _registry_tracer(trace))

    with pytest.raises(ValueError):
        await cli.run_replay(
            _FIXTURE,
            tmp_path / "denied.sqlite",
            config=AppConfig(target=TargetConfig(platform="bilibili")),
        )
    assert trace == []
    assert not (tmp_path / "denied.sqlite").exists()

    one = await cli.run_replay(_FIXTURE, tmp_path / "first.sqlite")
    two = await cli.run_replay(_FIXTURE, tmp_path / "second.sqlite")
    assert one == two
    assert one.events_read > 0 and one.records
    assert one.send_message_calls == one.send_gift_calls == 0

    assert [(kind, name) for kind, name in trace if kind != "adapter"] == [
        ("register", "mock"),
        ("create", "mock"),
    ] * 2
    adapters = [value for kind, value in trace if kind == "adapter"]
    assert len(adapters) == 2 and adapters[0] is not adapters[1]
    assert all(adapter.send_message_calls == adapter.send_gift_calls == 0 for adapter in adapters)


def test_bili_flag_valid_room_and_env_precede_registry_and_source(monkeypatch, capsys):
    # A synthetic source whose connect would fail if anything tried to open a room.
    trace = []
    monkeypatch.setattr(bilibili_smoke, "PlatformRegistry", _registry_tracer(trace))

    class OfflineSource:
        async def connect(self, room_id):
            pytest.fail("this startup/registry test must never connect to a room")

    def construct_source(*, authorized_room_id, confirm_room_authorization):
        trace.append(("scope", authorized_room_id, confirm_room_authorization))
        return OfflineSource()

    async def observe(adapter, room_id, **options):
        trace.append(("observe", room_id, options["duration_sec"]))
        caps = adapter.capabilities
        assert caps.platform == "bilibili" and caps.supports_read_events
        assert not caps.supports_message_send and not caps.supports_gift_send
        assert adapter.send_message_calls == adapter.send_gift_calls == 0
        return SimpleNamespace(outcome="received", summary=lambda: {"outcome": "received"})

    monkeypatch.setattr(OpenLiveEventSource, "from_environment", staticmethod(construct_source))
    monkeypatch.setattr(bilibili_smoke, "run_smoke", observe)
    for name in bilibili_smoke._REQUIRED_ENV:
        monkeypatch.delenv(name, raising=False)
    bare = ["run", "--room-id", "12"]
    assert cli.main(bare) == 2
    assert cli.main([*bare, "--confirm-authorized"]) == 2
    for name in bilibili_smoke._REQUIRED_ENV:
        monkeypatch.setenv(name, "synthetic-only")
    assert cli.main(["run", "--confirm-authorized", "--room-id", "00012"]) == 2
    assert cli.main([*bare, "--confirm-authorized", "--duration-sec", "1801"]) == 2
    assert trace == []
    assert not capsys.readouterr().out

    assert cli.main([*bare, "--confirm-authorized", "--duration-sec", "1"]) == 0
    assert [entry for entry in trace if entry[0] != "adapter"] == [
        ("register", "bilibili"),
        ("scope", "12", True),
        ("create", "bilibili"),
        ("observe", "12", 1),
    ]
    assert '"outcome": "received"' in capsys.readouterr().out
