"""Local deterministic model seam and a strict parser for proposal-only output."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Protocol
from weakref import ReferenceType, ref

from ..config import LLMConfig, PerceptionConfig
from ..core.actions import PROPOSAL_ADAPTER, ActionProposal, MessageProposal, SilenceProposal
from ..core.context_window import ContextItem
from ..core.events import (
    AsrTranscriptEvent,
    AudioClipEvent,
    ChatMessageEvent,
    LiveEvent,
    SuperChatEvent,
    VisionFrameEvent,
)
from .capabilities import ModelCapabilities
from .persona import Persona, build_prompt

if TYPE_CHECKING:
    import httpx

_MAX_RESPONSE_CHARS = 8192
_ALLOWED_OUTPUTS = {"send_message", "silence"}


@dataclass(frozen=True, slots=True, eq=False)
class _ASRFramePair:
    # Local selection evidence, not a wire type or authorization of the source.
    request: ReferenceType[DecisionInput]
    transcript: AsrTranscriptEvent
    frame: VisionFrameEvent


@dataclass(frozen=True, slots=True, weakref_slot=True)
class DecisionInput:
    """Trusted trigger classification and the bounded cohort of untrusted observations."""

    trigger_reason: str
    trigger_event: LiveEvent | None = None
    recent: tuple[ContextItem, ...] = ()
    delta: tuple[ContextItem, ...] = ()
    human_instruction: str | None = None
    memory: tuple[str, ...] = ()
    audio_clip: AudioClipEvent | None = None
    vision_frame: VisionFrameEvent | None = None
    room_scope: tuple[str, str] | None = None
    _asr_frame_pair: _ASRFramePair | None = field(
        default=None, init=False, repr=False, compare=False
    )

    def _with_asr_frame(
        self, transcript: AsrTranscriptEvent, frame: VisionFrameEvent
    ) -> DecisionInput:
        """Bind the same selected objects to only this actual local request."""
        selected = replace(self, vision_frame=frame)
        object.__setattr__(
            selected, "_asr_frame_pair", _ASRFramePair(ref(selected), transcript, frame)
        )
        return selected


class LLMClient(Protocol):
    async def propose(self, request: DecisionInput) -> ActionProposal: ...


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON keys")
        result[key] = value
    return result


def _reject_constant(_: str) -> None:
    raise ValueError("non-finite JSON number")


def parse_proposal(response: str, *, structured: bool = False) -> MessageProposal | SilenceProposal:
    """Accept exactly one typed Phase 1 proposal, or fail silently.

    No repairs or second attempts: fenced/prose responses, unknown fields,
    duplicate keys, gifts, and fullwidth pseudo-JSON are not accepted.
    """
    try:
        return _parse_proposal_strict(response, structured=structured)
    except (TypeError, ValueError, RecursionError):
        return SilenceProposal(reason="invalid_model_output")


def _parse_proposal_strict(
    response: str, *, structured: bool = False,
) -> MessageProposal | SilenceProposal:
    """Validate the actual reply; never represent a parse failure as model silence."""
    if not isinstance(response, str) or len(response) > _MAX_RESPONSE_CHARS:
        raise ValueError("not a bounded text response")
    data = json.loads(response, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    if not isinstance(data, dict) or data.get("proposal_type") not in _ALLOWED_OUTPUTS:
        raise ValueError("not a supported text proposal")
    if structured:
        if set(data) != {"proposal_type", "reason", "text"}:
            raise ValueError("invalid structured response fields")
        if data["proposal_type"] == "silence":
            if data["text"] is not None:
                raise ValueError("structured silence forbids message text")
            del data["text"]
    proposal = PROPOSAL_ADAPTER.validate_python(data, strict=True)
    if not isinstance(proposal, (MessageProposal, SilenceProposal)):
        raise ValueError("not a supported text proposal")
    return proposal


def _chinese_or_unspecified(text: str) -> bool:
    if any("\u3400" <= char <= "\u9fff" for char in text):
        return True
    return not any(char.isascii() and char.isalpha() for char in text)


class FakeLLMClient:
    """Repeatable trigger fixture, not a judgment or quality benchmark.

    With an operator persona, run bounded prompt construction for coverage.
    The prompt is neither stored nor sent and cannot influence canned replies.
    """

    capabilities = ModelCapabilities()

    def __init__(
        self,
        mention_keywords: tuple[str, ...] = ("小龙娘", "助手"),
        *,
        persona: Persona | None = None,
    ) -> None:
        self._mention_keywords = tuple(
            word.strip().casefold() for word in mention_keywords if word.strip()
        )
        self._call_count = 0
        self._persona = persona
        self._projection_count = 0

    @property
    def call_count(self) -> int:
        return self._call_count

    @property
    def projection_count(self) -> int:
        return self._projection_count

    async def propose(self, request: DecisionInput) -> ActionProposal:
        self._call_count += 1
        if self._persona is not None:
            build_prompt(
                self._persona,
                recent=request.recent,
                delta=request.delta,
                trigger_event=request.trigger_event,
                memory=request.memory,
                human_instruction=request.human_instruction,
            )
            self._projection_count += 1
        reason = request.trigger_reason
        event = request.trigger_event
        if isinstance(event, ChatMessageEvent) and event.is_self:
            return SilenceProposal(reason="fake_self_echo")
        if isinstance(event, SuperChatEvent) or reason == "super_chat":
            text = event.message if isinstance(event, SuperChatEvent) else ""
            reply = (
                "谢谢你的醒目留言！"
                if _chinese_or_unspecified(text)
                else "Thanks for the super chat!"
            )
            return MessageProposal(text=reply, reason="fake_super_chat")
        message = event.text if isinstance(event, ChatMessageEvent) else ""
        lowered = message.casefold()
        if reason == "mention" or any(word in lowered for word in self._mention_keywords):
            reply = (
                "我在，听到你叫我啦。" if _chinese_or_unspecified(message) else "Hi, I heard you!"
            )
            return MessageProposal(text=reply, reason="fake_mention")
        return SilenceProposal(reason="fake_no_direct_trigger")


def create_llm_client(
    config: LLMConfig,
    perception: PerceptionConfig,
    *,
    persona: Persona,
    transport: httpx.AsyncBaseTransport | None = None,
    allow_network: bool = False,
    environment: Mapping[str, str] | None = None,
    mention_keywords: tuple[str, ...] = ("小龙娘", "助手"),
    timeout_sec: float = 12.0,
) -> LLMClient:
    """A configured real provider also requires explicit network permission."""
    config = LLMConfig.model_validate(config.model_dump())
    perception = PerceptionConfig.model_validate(perception.model_dump())
    if config.provider == "fake":
        return FakeLLMClient(mention_keywords, persona=persona)
    from .llm_backends import make_http_backend

    return make_http_backend(
        config,
        perception,
        persona=persona,
        transport=transport,
        allow_network=allow_network,
        environment=environment,
        timeout_sec=timeout_sec,
    )
