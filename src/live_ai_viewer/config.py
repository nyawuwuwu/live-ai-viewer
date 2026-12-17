"""Typed operator configuration. Parsing never connects to a service or resolves secrets."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal, Self, TypeVar
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

NonnegativeInt = Annotated[int, Field(strict=True, ge=0)]
MoneyCents = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
PositiveInt = Annotated[int, Field(strict=True, gt=0)]
PositiveSeconds = Annotated[float, Field(gt=0)]
NonnegativeSeconds = Annotated[float, Field(ge=0)]
Ratio = Annotated[float, Field(ge=0, le=1)]
Name = Annotated[str, Field(min_length=1, pattern=r"\S")]
EnvName = Annotated[str, Field(pattern=r"^[a-zA-Z_][a-zA-Z0-9_]*$")]


class ConfigModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        allow_inf_nan=False,
        hide_input_in_errors=True,
        validate_default=True,
        frozen=True,
    )


class RuntimeConfig(ConfigModel):
    mode: Literal["standalone", "agent_bridge", "hybrid"] = "standalone"


class TargetConfig(ConfigModel):
    platform: Name = "mock"
    room_id: Name = "demo_room"
    persona: Name = "default"


class TriggerConfig(ConfigModel):
    mention_keywords: list[Name] = Field(default_factory=list)
    debounce_sec: NonnegativeSeconds = 2.5
    decision_cooldown_sec: PositiveSeconds = 15.0
    priority_ttl_sec: PositiveSeconds = 30.0
    heartbeat_sec: PositiveSeconds = 60.0

    @model_validator(mode="after")
    def check_priority_ttl(self) -> Self:
        if self.priority_ttl_sec <= self.decision_cooldown_sec:
            raise ValueError("priority_ttl_sec must exceed decision_cooldown_sec")
        return self


class PerceptionConfig(ConfigModel):
    mode: Literal["text_only", "asr_plus_vision", "omni_direct"] = "text_only"
    vision_enabled: bool = False
    frame_interval_sec: PositiveSeconds = 4.0
    frame_diff_threshold: Ratio = 0.06
    vad_min_clip_sec: PositiveSeconds = 2.0
    vad_max_clip_sec: PositiveSeconds = 12.0
    vad_silence_ms: PositiveInt = 700
    fallback_to_asr: bool = False

    @model_validator(mode="after")
    def check_clip_bounds(self) -> Self:
        if self.vad_min_clip_sec > self.vad_max_clip_sec:
            raise ValueError("vad_min_clip_sec must not exceed vad_max_clip_sec")
        return self


class ModelCapabilities(ConfigModel):
    supports_audio: bool = False
    supports_vision: bool = False
    supports_structured_output: bool = False


def _validate_http_url(value: str | None) -> str | None:
    if value is not None:
        parts = urlsplit(value)
        if (
            parts.scheme not in {"https", "http"}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.fragment
        ):
            raise ValueError("expected an HTTP(S) URL without credentials or fragment")
    return value


class LLMConfig(ConfigModel):
    provider: Literal["fake", "openai_compat", "gemini_native"] = "fake"
    model: Name = "fake"
    base_url: str | None = None
    api_key_env: EnvName = "LIVE_AI_VIEWER_LLM_API_KEY"
    capabilities: ModelCapabilities = Field(default_factory=ModelCapabilities)

    _base_url_is_http = field_validator("base_url")(_validate_http_url)


class ServerConfig(ConfigModel):
    host: Literal["127.0.0.1", "::1", "localhost"] = "127.0.0.1"
    port: Annotated[int, Field(ge=1, le=65535)] = 8765
    api_token_env: EnvName = "LIVE_AI_VIEWER_API_TOKEN"
    agent_webhook_url: str | None = None

    _webhook_is_http = field_validator("agent_webhook_url")(_validate_http_url)


class AppConfig(ConfigModel):
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    target: TargetConfig = Field(default_factory=TargetConfig)
    trigger: TriggerConfig = Field(default_factory=TriggerConfig)
    perception: PerceptionConfig = Field(default_factory=PerceptionConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)

    @model_validator(mode="after")
    def check_audio_capability(self) -> Self:
        if (
            self.perception.mode == "omni_direct"
            and not self.llm.capabilities.supports_audio
            and not self.perception.fallback_to_asr
        ):
            raise ValueError("omni_direct requires audio capability or explicit fallback_to_asr")
        return self


class RulesConfig(ConfigModel):
    execution_mode: Literal["proposal_only", "dry_run", "live"] = "proposal_only"
    enable_message: bool = False
    enable_gift: bool = False
    min_message_interval_sec: NonnegativeSeconds = 60.0
    max_daily_messages: NonnegativeInt = 60
    dedup_window_size: PositiveInt = 10
    dedup_similarity_threshold: Ratio = 0.8
    blocked_patterns: list[str] = Field(default_factory=list)
    allowed_gift_ids: dict[Name, list[Name]] = Field(default_factory=dict)
    max_single_gift_amount_cents: MoneyCents = 100
    max_daily_gift_amount_cents: MoneyCents = 500
    min_gift_interval_sec: NonnegativeSeconds = 300.0
    circuit_breaker_sec: NonnegativeSeconds = 600.0

    @field_validator("blocked_patterns")
    @classmethod
    def check_patterns(cls, values: list[str]) -> list[str]:
        for value in values:
            try:
                re.compile(value)
            except re.error as exc:
                raise ValueError("invalid blocked_patterns regex") from exc
        return values


class _NoDuplicateKeys(yaml.SafeLoader):
    """Reject ambiguous operator inputs instead of accepting the last duplicate."""


def _mapping(loader: _NoDuplicateKeys, node: yaml.MappingNode) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for k_node, v_node in node.value:
        key = loader.construct_object(k_node)
        if not isinstance(key, str) or key in result:
            raise ValueError("configuration keys must be unique strings")
        result[key] = loader.construct_object(v_node)
    return result


_NoDuplicateKeys.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)
_Config = TypeVar("_Config", bound=ConfigModel)


def _load(path: str | Path, model: type[_Config]) -> _Config:
    with Path(path).open(encoding="utf-8") as source:
        try:
            data = yaml.load(source, Loader=_NoDuplicateKeys)
        except yaml.YAMLError:
            raise ValueError("invalid configuration YAML") from None
    if not isinstance(data, dict):
        raise ValueError("configuration must be a YAML mapping")
    return model.model_validate(data)


def load_config(path: str | Path) -> AppConfig:
    return _load(path, AppConfig)


def load_rules(path: str | Path) -> RulesConfig:
    return _load(path, RulesConfig)


def mask_secrets(data: Any) -> Any:
    """Make a fresh, display-only projection. Never read environment secret values."""
    if isinstance(data, BaseModel):
        return mask_secrets(data.model_dump(mode="json"))
    if isinstance(data, Mapping):

        def sensitive(key: str) -> bool:
            norm = key.casefold().replace("-", "_")
            return not norm.endswith("_env") and (
                any(
                    word in norm
                    for word in (
                        "password",
                        "cookie",
                        "secret",
                        "token",
                        "authorization",
                        "api_key",
                        "apikey",
                    )
                )
                or norm in {"base_url", "agent_webhook_url"}
            )

        return {
            key: ("***" if value is not None and sensitive(str(key)) else mask_secrets(value))
            for key, value in data.items()
        }
    if isinstance(data, (tuple, list)):
        return [mask_secrets(item) for item in data]
    return data
