"""One selected, room-scoped media unit to one inert proposal; no transport setup."""

from __future__ import annotations

from ..core.actions import MessageProposal, SilenceProposal
from ..core.context_window import ContextItem
from ..core.events import AsrTranscriptEvent, AudioClipEvent, ChatMessageEvent, VisionFrameEvent
from ..decision.capabilities import MediaRoute
from ..decision.llm_client import DecisionInput, LLMClient
from ..decision.persona import has_projected_asr_anchor
from .base import PerceptionPayload

_CONTEXT_LIMIT = 16


def _timeline(
    recent: tuple[ContextItem, ...],
    delta: tuple[ContextItem, ...],
    transcript: AsrTranscriptEvent | None,
) -> tuple[tuple[ContextItem, ...], tuple[ContextItem, ...]]:
    seen: set[ContextItem] = set()
    if transcript is not None:
        seen.add(transcript)

    def unique(items: tuple[ContextItem, ...]) -> tuple[ContextItem, ...]:
        kept = []
        # Most-recent equal observation wins; preserve chronological order.
        for item in reversed(items[-_CONTEXT_LIMIT:]):
            if isinstance(item, (AudioClipEvent, VisionFrameEvent)) or (
                isinstance(item, ChatMessageEvent) and item.is_self
            ):
                continue
            if item not in seen:
                seen.add(item)
                kept.append(item)
        return tuple(reversed(kept))

    fresh = unique(delta)
    return unique(recent), fresh


async def propose_perception(
    payload: PerceptionPayload,
    *,
    client: LLMClient,
    route: MediaRoute,
    platform: str,
    room_id: str,
    recent: tuple[ContextItem, ...] = (),
    delta: tuple[ContextItem, ...] = (),
) -> MessageProposal | SilenceProposal:
    """Dispatch one session-selected unit to its injected client.

    The caller chooses the client and submits each eligible unit once. This
    seam does not create a provider, read settings/secrets, enqueue anything,
    or open platform writers. A standalone frame is never an eligible unit.
    """
    scope = (platform, room_id)
    if any(type(piece) is not str or not piece.strip() for piece in scope):
        return SilenceProposal(reason="invalid_perception_scope")
    if route.mode == "text_only":
        return SilenceProposal(reason="no_perception_proposal")
    transcript, audio, frame = payload.transcript, payload.audio_clip, payload.vision_frame
    items = (
        *recent[-_CONTEXT_LIMIT:],
        *delta[-_CONTEXT_LIMIT:],
        transcript,
        audio,
        frame,
    )
    if any(item is not None and (item.platform, item.room_id) != scope for item in items):
        return SilenceProposal(reason="invalid_perception_scope")
    if route.mode == "omni_direct":
        if not route.include_audio or audio is None or transcript is not None:
            return SilenceProposal(reason="no_perception_proposal")
        end = audio.ts_end
    elif route.mode == "asr_plus_vision":
        if (
            route.include_audio or transcript is None
            or not has_projected_asr_anchor(transcript.text)
        ):
            return SilenceProposal(reason="no_perception_proposal")
        # Never forward audio on the local ASR route, even with a malformed mixed payload.
        audio = None
        end = transcript.ts_end
    else:
        return SilenceProposal(reason="no_perception_proposal")
    frame = frame if frame is not None and route.allows_frame(frame.ts, end) else None
    try:
        history, fresh = _timeline(recent, delta, transcript)
    except (TypeError, ValueError):
        return SilenceProposal(reason="invalid_perception_scope")
    request = DecisionInput(
        trigger_reason="perception_speech",
        trigger_event=transcript,
        recent=history,
        delta=fresh,
        audio_clip=audio,
        vision_frame=frame,
        room_scope=scope,
    )
    if transcript is not None and frame is not None:
        request = request._with_asr_frame(transcript, frame)
    result = await client.propose(request)
    if isinstance(result, (MessageProposal, SilenceProposal)):
        return result
    return SilenceProposal(reason="unsupported_perception_proposal")
