from pathlib import Path

import httpx
import pytest

from live_ai_viewer.server.web_ui import _assets, mount_web_ui, read_default_persona


def test_packaged_default_is_exact_approved_persona():
    import hashlib

    value = read_default_persona()
    assert hashlib.sha256(value.encode("utf-8")).hexdigest() == (
        "92439896d601c705799195e96e6692c99d6deaa1ec444091c60b3e3ec32b9e43"
    )
    assert value == (Path(__file__).parents[1] / "configs/personas/default.example.md").read_text(
        encoding="utf-8"
    )


@pytest.fixture
def sample_build(tmp_path):
    root = tmp_path / "dist"
    assets = root / "assets"
    assets.mkdir(parents=True)
    (root / "index.html").write_text(
        "<!doctype html><main>Local synthetic console</main>", encoding="utf-8"
    )
    (assets / "index-a1b2c3.js").write_text("const sample = 1;", encoding="utf-8")
    (assets / "index-A2BbC3.css").write_text("main { color: #123; }", encoding="utf-8")
    return root


def test_unknown_files_not_served_as_assets(sample_build):
    (sample_build / "assets" / "debug.log").write_text("not for release")
    with pytest.raises(ValueError):
        _assets(sample_build)


def test_reject_missing_compiled_assets(tmp_path):
    with pytest.raises(RuntimeError):
        _assets(tmp_path)


@pytest.mark.asyncio
async def test_local_index_available_without_credentials_data_remains_locked(
    sample_build, tmp_path
):
    from live_ai_viewer.config import RulesConfig
    from live_ai_viewer.safety.ledger import SQLiteLedger
    from live_ai_viewer.server.http_api import create_http_app
    from live_ai_viewer.server.service import ViewerService

    owner = "O" * 48
    srv = ViewerService(
        room_id="demo_room",
        owner_token=owner,
        rules=RulesConfig(),
        ledger=SQLiteLedger(tmp_path / "a.sqlite"),
    )
    app = create_http_app(srv, operator_token=owner)
    mount_web_ui(app, directory=sample_build)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
            base_url="http://127.0.0.1:8765",
        ) as c:
            assert (await c.get("/")).headers["Location"] == "/ui/"
            index = await c.get("/ui/")
            assert index.status_code == 200 and owner not in index.text
            assert index.headers["X-Frame-Options"] == "DENY"
            for name in ("index-a1b2c3.js", "index-A2BbC3.css"):
                assert (await c.get("/ui/assets/" + name)).status_code == 200
            assert (await c.get("/ui/assets/notes.txt")).status_code == 404
            assert (await c.get("/v1/status")).status_code == 401
            assert (await c.get("/ui/", headers={"Host": "foreign.invalid"})).status_code == 403
    finally:
        srv.close()
