"""Legacy selector keeps its response shape without treating stdout logs as IDs."""
import asyncio

import httpx
import pytest

from live_ai_viewer.server import companion
from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.watch import Desktop


@pytest.mark.asyncio
@pytest.mark.parametrize("mixed_stdout", [False, True])
async def test_compatibility_catalog_uses_same_strict_cli_parser(tmp_path, monkeypatch, mixed_stdout):
    own = "o" * 40
    desktop = Desktop(tmp_path, 8765)
    app = create_desktop_app(
        desktop, operator_token=own, host="127.0.0.1", port=8765, default_persona_text="ok"
    )
    spawns = []

    class Fake:
        returncode = 0
        stdin = None

        def __init__(self):
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            self.stdout.feed_data(b"gemini-4-neon-high\tGemini Neon (High)\r\n")
            if mixed_stdout:
                self.stdout.feed_data(b"agent-startup-complete  process ready\r\n")
            self.stdout.feed_eof()
            self.stderr.feed_eof()

        async def wait(self):
            return self.returncode

    async def spawn(exe, command, **kwargs):
        assert exe == "agy.fixture" and command == "models"
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        spawns.append(command)
        return Fake()

    monkeypatch.setattr(companion, "installed_cli", lambda name: "agy.fixture" if name == "agy" else None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
    ) as browser:
        path = "/v1/watch/cli-models"
        assert (await browser.get(path)).status_code == 401
        assert spawns == []
        answer = await browser.get(path, headers={"Authorization": f"Bearer {own}"})
    assert spawns == ["models"] and answer.status_code == 200
    assert answer.json() == {
        "codex": list(companion.CODEX_MODEL_PRESETS),
        "agy": ([] if mixed_stdout else ["gemini-4-neon-high"]) + list(companion.AGY_MODEL_PRESETS),
        "agy_detected": not mixed_stdout,
    }
