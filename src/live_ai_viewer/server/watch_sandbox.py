"""Text-only persona trials. No live Watch, delivery object, or session store."""
from __future__ import annotations

import time
from collections.abc import Iterator, Mapping
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .watch_api_runner import (
    build_api_system_prompt,
    build_turn_user_text,
    call_llm_api,
    decode_decision,
    normalize_decision,
    validate_gift_decision,
)
from .watch_chat_limits import SANDBOX_CHAT_LIMIT, limit_chat_text
from .watch_media import MediaSettings, checked_output, llm_api_configured
from .watch_personas import MAX_INSTRUCTIONS_BYTES, MAX_NAME_CHARS

_ERRORS = {
    "config_incomplete": "请在「模型与感知」配置主对话 API。",
    "auth_error": "模型鉴权失败，请检查密钥和访问权限。",
    "rate_limit": "模型请求受限，请稍后再试。",
    "timeout": "模型响应超时，请稍后再试。",
    "http_error": "模型服务不可用，请检查接口地址和网络。",
}
_DEFAULT_MENU = [
    {"name": "人气票", "unit": 1, "single_only": True},
    {"name": "辣条", "unit": 10},
]
Line = Annotated[str, Field(max_length=240)]


class _Input(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class _Persona(_Input):
    name: str = Field(min_length=1, max_length=MAX_NAME_CHARS)
    instructions: str

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        if not value.strip() or not value.isprintable():
            raise ValueError
        return value.strip()

    @field_validator("instructions")
    @classmethod
    def byte_limit(cls, value: str) -> str:
        if "\0" in value or len(value.encode("utf-8")) > MAX_INSTRUCTIONS_BYTES:
            raise ValueError
        return value


class _Gift(_Input):
    name: str = Field(min_length=1, max_length=32)
    unit: int = Field(gt=0)
    single_only: bool = False

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        if not value.strip() or not value.isprintable():
            raise ValueError
        return value.strip()


class _Message(_Input):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=400)


class SandboxTurn(_Input):
    llm_config_version: str = Field(min_length=32, max_length=32, pattern=r"^[0-9a-f]{32}$")
    persona_source: Literal["active", "preset", "custom"]
    persona_version: str | None = Field(default=None, min_length=32, max_length=32, pattern=r"^[0-9a-f]{32}$")
    preset_id: str | None = None
    persona: _Persona | None = None
    note: str = Field(default="", max_length=300)
    lines: list[Line] = Field(default_factory=list, max_length=20)
    speech: list[Line] = Field(default_factory=list, max_length=6)
    auto_chat: bool = False
    auto_gift: bool = False
    max_batteries: int = Field(default=0, ge=0, le=10000)
    available_gifts: list[_Gift] = Field(default_factory=list, max_length=12)
    history: list[_Message] = Field(default_factory=list, max_length=20)

    def resolve(self, active, presets):
        if self.persona_source == "active":
            return active()
        if self.persona_source == "custom":
            if self.persona is None:
                raise ValueError
            return self.persona.model_dump()
        if not self.preset_id:
            raise ValueError
        for item in presets():
            if item["id"] == self.preset_id:
                return item
        raise LookupError

    def secret_texts(self, resolved_persona: Mapping[str, object]) -> Iterator[str]:
        """Enumerate text inputs, including legacy selected presets and unused draft fields."""
        if self.persona is not None:
            yield self.persona.name
            yield self.persona.instructions
        for field in ("label", "name", "instructions"):
            value = resolved_persona.get(field)
            if isinstance(value, str):
                yield value
        yield self.note
        yield from self.lines
        yield from self.speech
        yield from (gift.name for gift in self.available_gifts)
        yield from (message.content for message in self.history)

    def menu(self):
        if not self.auto_gift:
            return []
        if "available_gifts" not in self.model_fields_set:
            return _DEFAULT_MENU
        return [item.model_dump() for item in self.available_gifts]


def _review(raw: str, turn: SandboxTurn, menu: list[dict]):
    obj = decode_decision(raw, live=True)
    decision = normalize_decision(obj)
    if obj is None:
        return decision, ["模型未返回合法的动作 JSON，本轮按安静观察处理。"]

    warnings = []
    wants_text = obj["action"] in ("reply", "reply_and_gift")
    wants_gift = obj["action"] in ("gift", "reply_and_gift")
    text = decision["text"] if wants_text else ""
    gift = decision["gift"] if wants_gift else None
    if wants_text and not text:
        warnings.append("回复内容为空，已忽略发言。")
    if wants_gift or obj.get("gift") is not None:
        warning = ""
        if not turn.auto_gift:
            warning = "未开启模拟送礼。"
        else:
            gift, warning = validate_gift_decision(gift, menu, turn.max_batteries)
        if warning:
            warnings.append("已拦截送礼意图。" + warning)
            gift = None
    action = ("reply_and_gift" if text else "gift") if gift else ("reply" if text else "silence")
    return {"action": action, "text": text, "gift": gift}, warnings


async def run_sandbox_turn(turn: SandboxTurn, persona: dict, settings: MediaSettings) -> dict:
    menu = turn.menu()
    view = {
        "version": len(turn.history) // 2 + 1,
        "lines": turn.lines,
        "speech": turn.speech,
        "auto_chat": turn.auto_chat,
        "auto_gift": turn.auto_gift,
        "max_batteries": turn.max_batteries,
        "available_gifts": menu,
        "chat_max_length": SANDBOX_CHAT_LIMIT,
    }
    started = time.monotonic()
    status, raw = "config_incomplete", ""
    if llm_api_configured(settings):
        try:
            status, raw = await call_llm_api(
                settings,
                build_api_system_prompt(
                    persona, turn.note, settings, SANDBOX_CHAT_LIMIT, auto_chat=turn.auto_chat,
                ),
                [msg.model_dump() for msg in turn.history],
                build_turn_user_text(view, has_image=False),
            )
        except TimeoutError:
            status = "timeout"
        except (OSError, ValueError, TypeError, RecursionError):
            status = "http_error"
    latency = round((time.monotonic() - started) * 1000)
    if status != "ok":
        code = status if status in _ERRORS else "http_error"
        return dict(ok=False, status=code, message=_ERRORS[code], latency_ms=latency)
    decision, warnings = _review(raw, turn, menu)
    summary = " · ".join(label + " / ".join(values) for label, values in (
        ("弹幕 ", turn.lines), ("语音 ", turn.speech), ("留言 ", [turn.note] if turn.note else [])
    ) if values)
    user_summary = ("[试聊] " + (summary or "安静观察"))[:400]
    fields = (settings.llm_api_model, user_summary, decision["text"],
              (decision["gift"] or {}).get("name", ""))
    try:
        # Check the full decoded reply before taking any visible prefix.
        for field in fields:
            checked_output(field, settings)
    except ValueError:
        return dict(ok=False, status="http_error", message="本轮包含敏感信息，已隐藏。", latency_ms=latency)
    decision["text"], limit_warning = limit_chat_text(
        decision["text"], SANDBOX_CHAT_LIMIT, turn.auto_chat,
    )
    if limit_warning:
        warnings.insert(0, limit_warning)
    return dict(ok=True, status="ok", model=settings.llm_api_model,
                provider=settings.llm_api_provider, latency_ms=latency,
                user_summary=user_summary, decision=decision, warnings=warnings)
