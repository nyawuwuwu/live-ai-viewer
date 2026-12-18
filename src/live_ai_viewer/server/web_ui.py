"""Serve only shipped local UI assets; never resolve user-provided filesystem paths."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import RedirectResponse, Response

from ..decision.persona import read_bundled_persona

_ASSET = re.compile(r"[A-Za-z0-9_-]+-[A-Za-z0-9_-]{6,}\.(?:js|css)")
_ROOT = Path(__file__).resolve().parents[1]
_MAX_ASSET = 8_000_000
_MAX_TOTAL = 16_000_000


def read_default_persona() -> str:
    return read_bundled_persona()


def _assets(directory: Path) -> dict[str, tuple[bytes, str]]:
    index, asset_dir = directory / "index.html", directory / "assets"
    if (
        directory.is_symlink()
        or not index.is_file()
        or index.is_symlink()
        or asset_dir.is_symlink()
        or not asset_dir.is_dir()
    ):
        raise RuntimeError("UI assets missing: build the web package before starting ui")
    with index.open("rb") as stream:
        html = stream.read(131073)
    if not html or len(html) > 131072:
        raise ValueError("invalid local index")
    blobs = {"index.html": (html, "text/html")}
    total = len(html)
    for path in asset_dir.iterdir():
        if not _ASSET.fullmatch(path.name) or not path.is_file() or path.is_symlink():
            raise ValueError("unexpected UI build artifact")
        if len(blobs) >= 65:
            raise ValueError("too many UI build artifacts")
        with path.open("rb") as stream:
            data = stream.read(_MAX_ASSET + 1)
        total += len(data)
        if not data or len(data) > _MAX_ASSET or total > _MAX_TOTAL:
            raise ValueError("UI build exceeds local asset limits")
        kind = "text/javascript" if path.suffix == ".js" else "text/css"
        blobs["assets/" + path.name] = (data, kind)
    if len(blobs) == 1:
        raise ValueError("missing UI assets")
    return blobs


def mount_web_ui(
    app: FastAPI, *, directory: Path | None = None, required_js_markers: tuple[bytes, ...] = ()
) -> None:
    blobs = _assets(directory or _ROOT / "web_dist")
    if any(
        not any(marker in data for data, kind in blobs.values() if kind == "text/javascript")
        for marker in required_js_markers
    ):
        raise RuntimeError("rebuild the local UI assets for this opt-in mode")

    @app.get("/", include_in_schema=False)
    @app.get("/ui", include_in_schema=False)
    async def landing() -> RedirectResponse:
        return RedirectResponse("/ui/", status_code=307)

    @app.get("/ui/", include_in_schema=False)
    async def index() -> Response:
        data, kind = blobs["index.html"]
        return Response(data, media_type=kind)

    @app.get("/ui/assets/{filename}", include_in_schema=False)
    async def asset(filename: str) -> Response:
        item = blobs.get("assets/" + filename)
        if item is None:
            return Response(status_code=404)
        data, kind = item
        return Response(data, media_type=kind)
