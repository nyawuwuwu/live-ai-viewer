"""Optional owner-only console API on the existing loopback HTTP boundary."""

from __future__ import annotations

from hmac import compare_digest
from typing import Annotated

from fastapi import FastAPI, Request
from fastapi.responses import Response
from pydantic import Field

from live_ai_viewer.config import ConfigModel, PerceptionConfig

from .http_api import _bounded_json, _error, _json_body, _LoopbackBoundary
from .operator_console import (
    OperatorConsole,
    OperatorStorageError,
    PersonaDraft,
    Provider,
    Revision,
)


class _PersonaUpdate(PersonaDraft):
    revision: Revision = Field(...)


class _ModelUpdate(ConfigModel):
    perception: PerceptionConfig
    revision: Revision
    draft_provider: Provider | None = None


class _GiftUpdate(ConfigModel):
    allowed_gift_ids: Annotated[list[str], Field(max_length=2)]


class _Ack(ConfigModel):
    execution_id: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]


def install_operator_routes(app: FastAPI, console: OperatorConsole, *, operator_token: str) -> None:
    """Attach only to the authenticated mock app, never to the agent RPC route."""
    console.protect_owner_token(operator_token)
    if not any(
        entry.cls is _LoopbackBoundary
        and isinstance(bound_token := entry.kwargs.get("operator_token"), str)
        and bound_token.isascii()
        and compare_digest(bound_token, operator_token)
        for entry in app.user_middleware
    ):
        raise ValueError("operator routes require the matching authenticated loopback boundary")

    @app.exception_handler(OperatorStorageError)
    async def draft_unavailable(_: Request, __: OperatorStorageError) -> Response:
        return _error(503, "operator_draft_storage_unavailable")

    @app.get("/v1/persona")
    async def persona() -> Response:
        return _bounded_json(console.persona(operator_token))

    @app.put("/v1/persona")
    async def save_persona(request: Request) -> Response:
        draft = _PersonaUpdate.model_validate(await _json_body(request, maximum=32_768))
        return _bounded_json(console.save_persona(operator_token, draft))

    @app.post("/v1/persona/preview")
    async def preview(request: Request) -> Response:
        await _json_body(request, empty=True)
        return _bounded_json(await console.preview_persona(operator_token))

    @app.get("/v1/model-perception")
    async def model_perception() -> Response:
        return _bounded_json(console.model_perception(operator_token))

    @app.put("/v1/model-perception")
    async def save_model_perception(request: Request) -> Response:
        draft = _ModelUpdate.model_validate(await _json_body(request))
        return _bounded_json(
            console.save_model_perception(
                operator_token,
                perception=draft.perception,
                revision=draft.revision,
                draft_provider=draft.draft_provider,
            )
        )

    @app.get("/v1/operator/export")
    async def export() -> Response:
        return _bounded_json(console.export(operator_token))

    @app.get("/v1/gifts")
    async def gifts() -> Response:
        return _bounded_json(console.gifts(operator_token))

    @app.put("/v1/gifts")
    async def save_gifts(request: Request) -> Response:
        selection = _GiftUpdate.model_validate(await _json_body(request))
        return _bounded_json(console.save_gifts(operator_token, selection.allowed_gift_ids))

    @app.get("/v1/safety/review")
    async def review() -> Response:
        return _bounded_json(await console.safety_review(operator_token))

    @app.post("/v1/safety/unknown/acknowledge")
    async def acknowledge(request: Request) -> Response:
        item = _Ack.model_validate(await _json_body(request))
        return _bounded_json(await console.acknowledge(operator_token, item.execution_id))
