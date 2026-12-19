"""Explicit, bounded local media inference that produces audit-only suggestions."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .config import LLMConfig, ModelCapabilities, PerceptionConfig, RulesConfig
from .core.actions import ActionExecutionRecord, MessageProposal, SilenceProposal
from .core.events import AsrTranscriptEvent
from .decision.llm_client import DecisionInput, _parse_proposal_strict, create_llm_client
from .decision.persona import (
    Persona,
    PersonaPrompt,
    build_prompt,
    has_projected_asr_anchor,
    read_bundled_persona,
)
from .local_model_check import (
    _PROTOCOLS,
    _anthropic_text,
    _local_messages_request,
    _local_messages_url,
    _WireProtocol,
    add_local_model_protocol_argument,
    validate_local_model_target,
)
from .perception.asr_sensevoice import SenseVoiceASR
from .perception.audio_slicer import AudioSlicer, FrameVAD, SileroVAD
from .perception.base import PCM_SAMPLE_RATE, AudioChunk, PerceptionPayload
from .perception.media_pipeline import MediaPipeline, MediaPipelineError
from .perception.session import PerceptionSession
from .platforms.base import PlatformCapabilities
from .safety.gate import SafetyGate
from .safety.ledger import SQLiteLedger

if TYPE_CHECKING:
    import httpx

_SCOPE = ("mock", "local-proposal")
_MEDIA_BYTES = 64 * 1024 * 1024
_MEDIA_SECONDS = 60
_MAX_FRAMES = 32
_MAX_UTTERANCES = 8
_CAPTURE_SEC = 45
_MODEL_SEC = 60
_REQUEST_SEC = 15
_APPROVED_PERSONA_HASH = "92439896d601c705799195e96e6692c99d6deaa1ec444091c60b3e3ec32b9e43"
_UNAVAILABLE = (
    "local model unavailable or incompatible; start your OpenAI-compatible server on the "
    "selected loopback port and check /v1, the model name and its vision support if enabled"
)


class LocalProposalError(ValueError):
    """A bounded, safe-to-report operator error."""


@dataclass(frozen=True, slots=True)
class LocalProposalReport:
    model_input_mode: str
    audio_samples: int
    sampled_frames: int
    model_calls: int
    requests_with_image: int
    records: tuple[ActionExecutionRecord, ...]
    saved_audit: str | None

    def summary(self, *, show_proposals: bool = False) -> dict[str, object]:
        result: dict[str, object] = {
            "model_input_mode": self.model_input_mode,
            "audio_seconds": self.audio_samples / PCM_SAMPLE_RATE,
            "sampled_frames": self.sampled_frames,
            "local_model_calls": self.model_calls,
            "requests_with_image": self.requests_with_image,
            "message_proposals": sum(isinstance(r.proposal, MessageProposal) for r in self.records),
            "silence_proposals": sum(isinstance(r.proposal, SilenceProposal) for r in self.records),
            "audit_mode": "PROPOSAL_ONLY",
            "saved_audit": self.saved_audit,
            "external_model_calls": 0,
            "send_message_calls": 0,
            "send_gift_calls": 0,
        }
        if show_proposals:
            result["records"] = [record.model_dump(mode="json") for record in self.records]
        return result


def _config(
    endpoint: str, model: str, *, allow_local_model: bool, vision: bool,
    protocol: _WireProtocol = "openai_compat",
) -> tuple[LLMConfig | None, PerceptionConfig, PerceptionConfig]:
    if allow_local_model is not True:
        raise LocalProposalError(
            "pass --allow-local-model to share approved file observations with your local model"
        )
    try:
        validate_local_model_target(endpoint, model)
    except ValueError as exc:
        raise LocalProposalError(str(exc)) from None
    if type(vision) is not bool:
        raise LocalProposalError("vision must be explicitly enabled")
    if protocol not in _PROTOCOLS:
        raise LocalProposalError("select one supported local model protocol")
    if protocol == "anthropic_messages" and vision:
        raise LocalProposalError("Anthropic Messages accepts transcript text only; remove --vision")
    model_config = (
        LLMConfig(
            provider="openai_compat", base_url=endpoint, model=model,
            capabilities=ModelCapabilities(supports_vision=vision),
        )
        if protocol == "openai_compat" else None
    )
    # The capture stage always uses ASR. The model's text-only route is real:
    # it never receives audio, and vision is a separate explicit choice.
    capture = PerceptionConfig(mode="asr_plus_vision", vision_enabled=vision)
    inference = capture if vision else PerceptionConfig(mode="text_only")
    return model_config, capture, inference


def _approved_persona() -> Persona:
    try:
        text = read_bundled_persona()
        if hashlib.sha256(text.encode("utf-8")).hexdigest() != _APPROVED_PERSONA_HASH:
            raise ValueError
        return Persona("小橘", text)
    except (OSError, ValueError, RuntimeError):
        raise LocalProposalError(
            "approved 小橘 persona missing or changed; use a complete distribution "
            "with its unmodified bundled template"
        ) from None


def _local_path(raw: str | Path) -> Path:
    if not isinstance(raw, (str, Path)) or not str(raw) or "\0" in str(raw):
        raise LocalProposalError("select a local file or directory, not a URL or network share")
    value = str(raw)
    if "://" in value or value.startswith(("//", "\\\\")):
        raise LocalProposalError("select a local file or directory, not a URL or network share")
    path = Path(raw)
    if os.name == "nt":
        import ctypes

        if path.drive and not path.is_absolute():
            raise LocalProposalError("select a local fixed-drive path")
        absolute = path.absolute()
        if (
            re.fullmatch(r"[A-Za-z]:\\", absolute.anchor) is None
            or ".." in absolute.parts
            or ctypes.windll.kernel32.GetDriveTypeW(absolute.anchor) != 3
        ):
            raise LocalProposalError("select a local fixed-drive path")
        # Never follow a junction or other reparse point to a different volume.
        component = Path(absolute.anchor)
        for part in absolute.parts[1:]:
            component /= part
            if component.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise LocalProposalError("select local paths without reparse points")
    return path


def _audit_root(directory: str | Path) -> Path:
    from .server.private_state import assert_private_state_path

    try:
        path = _local_path(directory)
        if path.is_symlink():
            raise ValueError
        path = path.resolve(strict=True)
        meta = path.stat()
        if not stat.S_ISDIR(meta.st_mode) or (
            os.name == "posix" and (meta.st_uid != os.getuid() or meta.st_mode & 0o077)
        ):
            raise ValueError
        assert_private_state_path(path, directory=True)
        return path
    except (OSError, RuntimeError, ValueError, ImportError):
        raise LocalProposalError(
            "audit storage needs an existing current-user private directory (0700 on POSIX; "
            "on Windows install the server extra for ACL verification)"
        ) from None


async def _capture(
    path: Path,
    config: PerceptionConfig,
    vad: FrameVAD,
    asr: SenseVoiceASR,
    *,
    deadline: float,
) -> tuple[int, int, list[PerceptionPayload]]:
    room_platform, room_id = _SCOPE
    slicer = AudioSlicer(room_platform, room_id, vad, config=config)
    caps = ModelCapabilities(supports_vision=config.vision_enabled)
    session = PerceptionSession(
        config, caps, platform=room_platform, room_id=room_id, slicer=slicer, asr=asr
    )
    samples = frames = 0
    candidates: list[PerceptionPayload] = []

    def collect(chunk_result: tuple[PerceptionPayload, ...]) -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError
        if len(candidates) + len(chunk_result) > _MAX_UTTERANCES:
            raise LocalProposalError("more than eight speech clips; select a shorter local file")
        if any(row.audio_clip is not None or row.transcript is None for row in chunk_result):
            raise LocalProposalError("local ASR did not produce a bounded text observation")
        candidates.extend(chunk_result)

    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        async with asyncio.timeout(remaining):
            async with aclosing(
                MediaPipeline(config).stream(
                    path,
                    include_audio=True,
                    include_vision=config.vision_enabled,
                    max_source_bytes=_MEDIA_BYTES,
                )
            ) as source:
                async for chunk in source:
                    if isinstance(chunk, AudioChunk):
                        samples += chunk.sample_count
                        if (
                            chunk.ts_end > _MEDIA_SECONDS
                            or samples > _MEDIA_SECONDS * PCM_SAMPLE_RATE
                        ):
                            raise LocalProposalError("decoded media exceeds sixty seconds")
                    else:
                        frames += 1
                        if chunk.ts > _MEDIA_SECONDS or frames > _MAX_FRAMES:
                            raise LocalProposalError(
                                "decoded video exceeds the local sampling limits"
                            )
                    collect(session.feed(chunk))
            collect(session.finish())
    finally:
        session.reset()
    if not samples:
        raise LocalProposalError("no local PCM audio was decoded")
    if config.vision_enabled and not frames:
        raise LocalProposalError("no video frames decoded; remove --vision for speech-only input")
    return samples, frames, candidates


async def _record(
    proposals: list[MessageProposal | SilenceProposal],
    path: Path,
) -> tuple[ActionExecutionRecord, ...]:
    # Exclusive file creation in a new, application-owned directory. Windows
    # verifies its DACL before the first SQLite write.
    from .server.private_state import assert_private_state_path

    exc_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    os.close(os.open(path, exc_flags, 0o600))
    assert_private_state_path(path, directory=False)
    gate = SafetyGate(SQLiteLedger(path), RulesConfig(execution_mode="proposal_only"))
    caps = PlatformCapabilities(platform=_SCOPE[0])
    records = tuple(
        [
            await gate.submit(proposal, room_id=_SCOPE[1], capabilities=caps)
            for proposal in proposals
        ]
    )
    return records


async def _audit(
    proposals: list[MessageProposal | SilenceProposal], root: Path | None
) -> tuple[tuple[ActionExecutionRecord, ...], str | None]:
    from .server.private_state import create_private_directory

    if not proposals:
        return (), None
    if root is None:
        with tempfile.TemporaryDirectory(prefix="viewer-local-proposal-") as directory:
            child = Path(directory) / "private"
            create_private_directory(child)
            checked = _audit_root(child)
            return await _record(proposals, checked / "audit.sqlite"), None
    # Check again just before the first mutation after inference. The existing
    # root and prior audits are not edited; a failure cleans only our temp child.
    checked = _audit_root(root)
    run_dir = checked / ("local-proposal-" + secrets.token_hex(8))
    create_private_directory(run_dir)
    target = run_dir / "audit.sqlite"
    try:
        child = _audit_root(run_dir)
        records = await _record(proposals, child / target.name)
    except BaseException:
        shutil.rmtree(run_dir, ignore_errors=True)
        raise
    return records, f"{run_dir.name}/{target.name}"


def _bounded_result(
    proposal: object, *, legacy_failure_reasons: bool = True,
) -> MessageProposal | SilenceProposal:
    if legacy_failure_reasons and isinstance(proposal, SilenceProposal):
        if proposal.reason == "model_response_unavailable":
            raise LocalProposalError(_UNAVAILABLE)
        if proposal.reason in {
            "invalid_model_output",
            "invalid_decision_input",
            "model_response_contains_credential",
        }:
            raise LocalProposalError("local model did not return a valid reply-or-silence proposal")
    if not isinstance(proposal, (MessageProposal, SilenceProposal)):
        raise LocalProposalError("only reply or silence proposals are accepted")
    text = proposal.text if isinstance(proposal, MessageProposal) else ""
    try:
        reason_bytes, text_bytes = len(proposal.reason.encode()), len(text.encode())
    except UnicodeError:
        raise LocalProposalError("local proposal contained invalid text") from None
    if not 1 <= reason_bytes <= 512 or text_bytes > 4096:
        raise LocalProposalError("local proposal exceeded the bounded review format")
    return proposal


def _messages_prompt(row: PerceptionPayload, persona: Persona) -> PersonaPrompt:
    event = row.transcript
    error = "local Messages requires a same-file transcript without attachments"
    if (
        type(event) is not AsrTranscriptEvent or row.audio_clip is not None
        or row.vision_frame is not None
    ):
        raise LocalProposalError(error)
    try:
        event = AsrTranscriptEvent.model_validate(event.model_dump(warnings=False))
    except (TypeError, ValueError):
        raise LocalProposalError(error) from None
    if (
        (event.platform, event.room_id) != _SCOPE
        or not 0 <= event.ts_start < event.ts == event.ts_end <= _MEDIA_SECONDS
    ):
        raise LocalProposalError(error)
    if not has_projected_asr_anchor(event.text):
        raise LocalProposalError("no usable text in the bounded local transcript")
    # Use the same disjoint trusted policy and delimiter-safe projection as the existing route.
    return build_prompt(persona, trigger_event=event)


async def _messages_proposal(
    endpoint: str, model: str, prompt: PersonaPrompt, transport: httpx.MockTransport | None,
) -> MessageProposal | SilenceProposal:
    import httpx

    from .decision.llm_backends import _MAX_TOKENS, _BoundedHttp, _HttpRejected

    url = _local_messages_url(endpoint, model)
    headers, body = _local_messages_request(model, prompt.system, prompt.user, max_tokens=_MAX_TOKENS)
    try:
        packet = await _BoundedHttp(
            url, headers, transport, _REQUEST_SEC, max_body=8192, max_headers=8192,
            strict_json_mime=True,
        ).post(body)
        text = _anthropic_text(packet)
    except _HttpRejected as exc:
        if exc.status_code in {401, 403}:
            raise LocalProposalError("local Messages rejected the keyless request; no audit saved") from None
        raise LocalProposalError("local Messages returned an HTTP failure; no audit saved") from None
    except (TimeoutError, httpx.TimeoutException):
        raise LocalProposalError("local Messages request timed out; no audit saved") from None
    except (httpx.ProtocolError, ValueError, TypeError, RecursionError):
        raise LocalProposalError("invalid local Messages envelope; no audit saved") from None
    except (httpx.HTTPError, OSError):
        raise LocalProposalError("local Messages endpoint unavailable; no audit saved") from None
    if type(packet.get("model")) is not str or packet["model"] != model:
        raise LocalProposalError("local Messages did not confirm the selected model; no audit saved")
    if text is None:
        raise LocalProposalError("local Messages refused the request; no audit saved")
    try:
        proposal = _parse_proposal_strict(text)
    except (ValueError, TypeError, RecursionError):
        raise LocalProposalError("local Messages did not return a valid text proposal; no audit saved") from None
    return _bounded_result(proposal, legacy_failure_reasons=False)


async def run_local_proposal(
    path: str | Path,
    *,
    endpoint: str,
    model: str,
    allow_local_model: bool = False,
    vision: bool = False,
    protocol: _WireProtocol = "openai_compat",
    vad: FrameVAD,
    asr: SenseVoiceASR,
    audit_dir: str | Path | None = None,
    capture_started_at: float | None = None,
    transport: httpx.MockTransport | None = None,
) -> LocalProposalReport:
    """One operator-approved file, no tools and no live platform client."""
    import httpx

    model_cfg, capture, inference = _config(
        endpoint, model, allow_local_model=allow_local_model, vision=vision, protocol=protocol
    )
    persona = _approved_persona()
    local = _local_path(path)
    root = _audit_root(audit_dir) if audit_dir is not None else None
    if transport is not None and type(transport) is not httpx.MockTransport:
        raise LocalProposalError("only the loopback transport or an in-process mock is accepted")
    now = time.monotonic()
    if capture_started_at is not None and (
        type(capture_started_at) not in (int, float)
        or not math.isfinite(capture_started_at)
        or capture_started_at > now
    ):
        raise LocalProposalError("invalid media processing start time")
    deadline = (now if capture_started_at is None else capture_started_at) + _CAPTURE_SEC
    try:
        samples, frames, candidates = await _capture(local, capture, vad, asr, deadline=deadline)
    except TimeoutError:
        raise LocalProposalError(
            "local media processing exceeded the forty-five second budget"
        ) from None
    if not candidates:
        return LocalProposalReport(inference.mode, samples, frames, 0, 0, (), None)

    client = None if model_cfg is None else create_llm_client(
        model_cfg,
        inference,
        persona=persona,
        allow_network=True,
        environment={},
        transport=transport,
        timeout_sec=_REQUEST_SEC,
    )
    proposals = []
    with_image = 0
    try:
        async with asyncio.timeout(_MODEL_SEC):
            if protocol == "anthropic_messages":
                # Validate all observations before sending any of them to the selected server.
                if frames or len(candidates) > _MAX_UTTERANCES:
                    raise LocalProposalError("unexpected observations on the local text-only route")
                prompts = tuple(_messages_prompt(row, persona) for row in candidates)
                for prompt in prompts:
                    proposals.append(await _messages_proposal(endpoint, model, prompt, transport))
            else:
                from .decision.llm_backends import RemoteProposalClient

                if type(client) is not RemoteProposalClient:
                    raise LocalProposalError("expected the selected local OpenAI-compatible client")
                for row in candidates:
                    text = row.transcript
                    assert text is not None
                    frame = row.vision_frame if vision else None
                    if frame is not None and (
                        frame.ts > text.ts_end
                        or text.ts_end - frame.ts > 2 * inference.frame_interval_sec
                    ):
                        frame = None
                    request = DecisionInput(
                        trigger_reason="local_media_observation", trigger_event=text, room_scope=_SCOPE
                    )
                    if frame is not None:
                        request = request._with_asr_frame(text, frame)
                    result, serialized_image = await client._propose_observed(request)
                    proposals.append(_bounded_result(result))
                    with_image += int(serialized_image)
    except TimeoutError:
        raise LocalProposalError(
            "local model run exceeded sixty seconds; no audit was saved"
        ) from None
    # Never publish a partial audit from a failed model run.
    records, saved = await _audit(proposals, root)
    return LocalProposalReport(
        inference.mode, samples, frames, len(proposals), with_image, records, saved
    )


class LocalProposalArgumentParser(argparse.ArgumentParser):
    """Used only with a newly explicit protocol; don't echo mistaken key arguments."""

    def error(self, message: str) -> None:
        self.exit(2, "local-propose: invalid arguments; check --help\n")


def add_local_propose_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--input", required=True, help="approved local media file, no URLs")
    parser.add_argument("--endpoint", required=True, help="literal loopback /v1 API base")
    add_local_model_protocol_argument(parser)
    parser.add_argument("--model", required=True, help="model already loaded in your local server")
    parser.add_argument("--silero-model", required=True, help="local supported Silero ONNX")
    parser.add_argument("--sensevoice-model", required=True, help="local supported SenseVoice ONNX")
    parser.add_argument("--sensevoice-tokens", required=True, help="matching local vocabulary")
    parser.add_argument(
        "--allow-local-model",
        action="store_true",
        help="allow approved observations to local model",
    )
    parser.add_argument(
        "--vision", action="store_true", help="allow fresh JPEG samples in addition to ASR text"
    )
    parser.add_argument("--show-proposals", action="store_true", help="include suggestion text")
    parser.add_argument(
        "--audit-dir", type=Path, help="existing private root for a separate new audit"
    )


def local_propose_from_args(args: argparse.Namespace) -> int:
    started = time.monotonic()
    protocol = args.protocol or "openai_compat"
    try:
        _config(
            args.endpoint, args.model, allow_local_model=args.allow_local_model, vision=args.vision,
            protocol=protocol,
        )
        media = _local_path(args.input)
        assets = [
            _local_path(p)
            for p in (args.silero_model, args.sensevoice_model, args.sensevoice_tokens)
        ]
        if args.audit_dir is not None:
            _audit_root(args.audit_dir)
        try:
            vad = SileroVAD(assets[0])
            asr = SenseVoiceASR.from_local_model(assets[1], assets[2])
        except (OSError, ValueError, RuntimeError, ImportError):
            raise LocalProposalError(
                "could not load the pinned local Silero and SenseVoice assets; "
                "check your files and install the media extra"
            ) from None
        report = asyncio.run(
            run_local_proposal(
                media,
                endpoint=args.endpoint,
                model=args.model,
                allow_local_model=args.allow_local_model,
                vision=args.vision,
                protocol=protocol,
                vad=vad,
                asr=asr,
                audit_dir=args.audit_dir,
                capture_started_at=started,
            )
        )
    except KeyboardInterrupt:
        print("local-propose: stopped; no platform actions were taken", file=sys.stderr)
        return 130
    except (LocalProposalError, MediaPipelineError) as exc:
        print(f"local-propose: {exc}", file=sys.stderr)
        return 2
    except (ValueError, OSError, RuntimeError, ImportError, sqlite3.Error):
        print(
            "local-propose: local processing or audit failed; check the private files",
            file=sys.stderr,
        )
        return 2
    print(
        json.dumps(
            report.summary(show_proposals=args.show_proposals),
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
        )
    )
    return 0
