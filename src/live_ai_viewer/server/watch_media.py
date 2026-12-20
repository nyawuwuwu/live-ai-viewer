"""Desktop watch media settings, frame-diff & WAV helpers, and external audio API client."""
from __future__ import annotations

import asyncio
import base64
import hmac
import json
import math
import re
import secrets
import struct
import sys
import threading
from array import array
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Protocol
from urllib.parse import quote

import httpx

from .private_state import PrivateStateError, assert_private_state_path
from .watch_service_url import HttpsRequired, service_url
from .watch_service_url import is_loopback_url as _is_loopback_url

AUDIO_MODES = ("off", "api", "local")
AUDIO_API_PROVIDERS = ("openai_transcriptions", "openai_audio_chat", "gemini_native", "deepseek_asr")
LLM_API_PROVIDERS = ("openai_chat", "gemini_native", "anthropic_messages")
LOCAL_ASR_ENGINES = ("sensevoice", "faster_whisper", "custom")
LOCAL_ASR_DEVICES = ("cuda", "cpu", "auto")
_CODEX_EFFORT = re.compile(r"[a-z][a-z0-9_-]{0,31}")
AGY_EFFORTS = ("", "none", "low", "medium", "high", "xhigh", "max")
MAX_WAV_SECONDS = 10
MAX_WAV_BYTES = 16000 * 2 * MAX_WAV_SECONDS + 44
THUMB_BYTES = 16 * 16 * 3
_DEFAULT_OPENAI_BASE = "https://api.openai.com/v1"
_DEFAULT_GEMINI_BASE = "https://generativelanguage.googleapis.com"
_DEFAULT_DEEPSEEK_BASE = "https://api.deepseek.com/v1"
_DEFAULT_ANTHROPIC_BASE = "https://api.anthropic.com"
_CLI_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_SILENCE_MARKERS = frozenset({
    "",
    "无",
    "静音",
    "[静音]",
    "（静音）",
    "(静音)",
    "silence",
    "[silence]",
    "(silence)",
    "no speech",
})
_LANG_RE = re.compile(r"^[A-Za-z]{2,8}(?:[-_][A-Za-z0-9]{1,8})?$")
_TRANSCRIBE_PROMPT = (
    "请听这段直播音频并简要转写：如果是主播说话，直接输出说话内容；"
    "如果明显在唱歌，输出「[唱歌] 歌词或哼唱内容」；"
    "如果只有纯背景音乐、游戏音效或静音没有人声，请回复空字符串。不要解释。"
)


class KeyDestinationChanged(ValueError):
    """An existing secret must not follow a change of protocol or endpoint."""


def mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "***"
    return f"{key[:3]}***{key[-4:]}"


def _valid_int(value: object, lo: int, hi: int) -> int:
    if type(value) is not int or not lo <= value <= hi:
        raise ValueError("invalid integer setting")
    return value


def _valid_float(value: object, lo: float, hi: float) -> float:
    if type(value) not in (int, float) or not lo <= value <= hi:
        raise ValueError("invalid float setting")
    num = float(value)
    return round(num, 4)


def _valid_url(value: object) -> str:
    if not isinstance(value, str) or not value.isprintable():
        raise ValueError("invalid url")
    trimmed = value.strip()
    if not trimmed:
        return ""
    if len(trimmed) > 512:
        raise ValueError("invalid url")
    service_url(trimmed)
    return trimmed.rstrip("/")


def api_base(provider: str, base_url: str) -> str:
    return _valid_url(base_url) or {
        "gemini_native": _DEFAULT_GEMINI_BASE,
        "anthropic_messages": _DEFAULT_ANTHROPIC_BASE,
        "deepseek_asr": _DEFAULT_DEEPSEEK_BASE,
    }.get(provider, _DEFAULT_OPENAI_BASE)


def llm_api_endpoint(provider: str, base_url: str, model: str) -> str:
    base = api_base(provider, base_url)
    if provider == "openai_chat":
        return base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    if provider == "anthropic_messages":
        if base.endswith("/messages"):
            return base
        return f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"
    if provider == "gemini_native":
        return f"{base}/v1beta/models/{quote(model, safe='')}:generateContent"
    return base


def _audio_api_endpoint(provider: str, base_url: str, model: str) -> str:
    base = api_base(provider, base_url)
    if provider == "openai_transcriptions":
        return f"{base}/audio/transcriptions"
    if provider == "openai_audio_chat":
        return f"{base}/chat/completions"
    if provider == "deepseek_asr":
        return base if base.endswith("/tools/asr") else f"{base}/tools/asr"
    if provider == "gemini_native":
        return llm_api_endpoint(provider, base_url, model)
    return base


def credential_destination(settings: MediaSettings, prefix: str) -> tuple[str, httpx.URL]:
    """Bind each saved key to its protocol and normalized wire route in both save and query."""
    if prefix == "llm_api":
        provider = settings.llm_api_provider
        endpoint = llm_api_endpoint(provider, settings.llm_api_base_url, "")
    elif prefix == "audio_api":
        provider = settings.audio_api_provider
        endpoint = _audio_api_endpoint(provider, settings.audio_api_base_url, "")
    else:
        raise ValueError("invalid API settings group")
    # An empty model placeholder retains the full base path, but changing models
    # on the same service must not require replacing its key (notably for Gemini).
    return provider, service_url(endpoint)


def _valid_single_line(value: object, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid text")
    if any(ord(ch) < 32 for ch in value):
        raise ValueError("invalid text")
    trimmed = value.strip()
    trimmed.encode("utf-8")
    if len(trimmed) > limit:
        raise ValueError("invalid text")
    return trimmed


def _valid_cli_model(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid cli model")
    if any(ord(ch) < 32 for ch in value):
        raise ValueError("invalid cli model")
    trimmed = value.strip()
    if not trimmed:
        return ""
    if _CLI_MODEL_RE.fullmatch(trimmed) is None:
        raise ValueError("invalid cli model")
    return trimmed


@dataclass(frozen=True)
class MediaSettings:
    image_fast_sec: int = 5
    image_slow_sec: int = 30
    frame_diff_threshold: float = 0.06
    audio_mode: str = "off"
    audio_interval_sec: int = 6
    audio_silence_rms: float = 0.008
    reply_cooldown_sec: int = 60
    hide_cli: bool = True
    codex_model: str = ""
    codex_effort: str = ""
    agy_model: str = "gemini-4-hydrogen-high"
    agy_effort: str = ""
    llm_api_provider: str = "openai_chat"
    llm_api_base_url: str = ""
    llm_api_model: str = ""
    llm_api_key: str = ""
    llm_api_vision: bool = False
    llm_api_temperature: float = 0.7
    audio_api_provider: str = "openai_transcriptions"
    audio_api_base_url: str = ""
    audio_api_model: str = ""
    audio_api_key: str = ""
    audio_api_language: str = "zh"
    audio_api_prompt: str = ""
    local_asr_engine: str = "sensevoice"
    local_asr_device: str = "cuda"
    # Model listing only: opt in to TLS-pinned DNS answers from a local TUN proxy.
    allow_proxy_fake_ip: bool = False

    def validate(self) -> MediaSettings:
        fast = _valid_int(self.image_fast_sec, 3, 60)
        slow = _valid_int(self.image_slow_sec, 5, 300)
        if fast > slow:
            raise ValueError("image_fast_sec must not exceed image_slow_sec")
        diff = _valid_float(self.frame_diff_threshold, 0.01, 0.50)
        if self.audio_mode not in AUDIO_MODES:
            raise ValueError("invalid audio_mode")
        interval = _valid_int(self.audio_interval_sec, 3, 60)
        rms = _valid_float(self.audio_silence_rms, 0.001, 0.20)
        cooldown = _valid_int(self.reply_cooldown_sec, 5, 300)
        if type(self.allow_proxy_fake_ip) is not bool:
            raise ValueError("invalid allow_proxy_fake_ip")
        if type(self.hide_cli) is not bool:
            raise ValueError("invalid hide_cli")
        codex_model = _valid_cli_model(self.codex_model)
        # The installed CLI advertises its own effort IDs; the workbench passes
        # a single JSON-quoted config value rather than interpreting the value.
        if not isinstance(self.codex_effort, str) or (
            self.codex_effort and not _CODEX_EFFORT.fullmatch(self.codex_effort)
        ):
            raise ValueError("invalid codex_effort")
        agy_model = _valid_cli_model(self.agy_model)
        if self.agy_effort not in AGY_EFFORTS:
            raise ValueError("invalid agy_effort")
        if self.llm_api_provider not in LLM_API_PROVIDERS:
            raise ValueError("invalid llm_api_provider")
        llm_base_url = _valid_url(self.llm_api_base_url)
        llm_model = _valid_single_line(self.llm_api_model, 128)
        llm_key = _valid_single_line(self.llm_api_key, 512)
        if type(self.llm_api_vision) is not bool:
            raise ValueError("invalid llm_api_vision")
        llm_temp = _valid_float(self.llm_api_temperature, 0.0, 1.5)
        if self.audio_api_provider not in AUDIO_API_PROVIDERS:
            raise ValueError("invalid audio_api_provider")
        base_url = _valid_url(self.audio_api_base_url)
        model = _valid_single_line(self.audio_api_model, 128)
        key = _valid_single_line(self.audio_api_key, 512)
        if not isinstance(self.audio_api_language, str):
            raise ValueError("invalid language")
        lang = self.audio_api_language.strip()
        if len(lang) > 16 or (lang and _LANG_RE.fullmatch(lang) is None):
            raise ValueError("invalid language")
        prompt = _valid_single_line(self.audio_api_prompt, 200)
        if self.local_asr_engine not in LOCAL_ASR_ENGINES:
            raise ValueError("invalid local_asr_engine")
        if self.local_asr_device not in LOCAL_ASR_DEVICES:
            raise ValueError("invalid local_asr_device")
        return MediaSettings(
            image_fast_sec=fast,
            image_slow_sec=slow,
            frame_diff_threshold=diff,
            audio_mode=self.audio_mode,
            audio_interval_sec=interval,
            audio_silence_rms=rms,
            reply_cooldown_sec=cooldown,
            hide_cli=self.hide_cli,
            codex_model=codex_model,
            codex_effort=self.codex_effort,
            agy_model=agy_model,
            agy_effort=self.agy_effort,
            llm_api_provider=self.llm_api_provider,
            llm_api_base_url=llm_base_url,
            llm_api_model=llm_model,
            llm_api_key=llm_key,
            llm_api_vision=self.llm_api_vision,
            llm_api_temperature=llm_temp,
            audio_api_provider=self.audio_api_provider,
            audio_api_base_url=base_url,
            audio_api_model=model,
            audio_api_key=key,
            audio_api_language=lang,
            audio_api_prompt=prompt,
            local_asr_engine=self.local_asr_engine,
            local_asr_device=self.local_asr_device,
            allow_proxy_fake_ip=self.allow_proxy_fake_ip,
        )

    @property
    def audio_ready(self) -> bool:
        if self.audio_mode == "api":
            return audio_api_configured(self)
        if self.audio_mode == "local":
            return get_local_transcriber(self.local_asr_engine) is not None
        return False

    def public_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["audio_ready"] = self.audio_ready
        key = str(data.pop("audio_api_key", ""))
        data["audio_api_has_key"] = bool(key)
        data["audio_api_key_hint"] = mask_key(key)
        llm_key = str(data.pop("llm_api_key", ""))
        data["llm_api_has_key"] = bool(llm_key)
        data["llm_api_key_hint"] = mask_key(llm_key)
        return data


def llm_api_configured(settings: MediaSettings) -> bool:
    if settings.llm_api_provider not in LLM_API_PROVIDERS or not settings.llm_api_model.strip():
        return False
    try:
        local = _is_loopback_url(api_base(settings.llm_api_provider, settings.llm_api_base_url))
    except ValueError:
        return False
    return bool(settings.llm_api_key.strip()) or local


def audio_api_configured(settings: MediaSettings) -> bool:
    provider = settings.audio_api_provider
    if provider not in AUDIO_API_PROVIDERS or (
        provider != "deepseek_asr" and not settings.audio_api_model.strip()
    ):
        return False
    try:
        local = _is_loopback_url(api_base(provider, settings.audio_api_base_url))
    except ValueError:
        return False
    return bool(settings.audio_api_key.strip()) or (
        provider not in {"gemini_native", "deepseek_asr"} and local
    )


_SETTING_FIELDS = frozenset(MediaSettings.__dataclass_fields__)
_ALLOWED_PATCH_KEYS = _SETTING_FIELDS | {"clear_audio_api_key", "clear_llm_api_key"}


class MediaSettingsStore:
    """Thread-safe private store for desktop watch media and CLI visibility settings."""

    def __init__(self, root: Path) -> None:
        self.path = Path(root) / ".runtime/data/watch-media-settings.json"
        self._lock = threading.Lock()
        self._memory = MediaSettings()
        self._loaded = False
        self._llm_version_key = secrets.token_bytes(32)

    def _can_access_disk(self, *, create: bool = False) -> bool:
        parent = self.path.parent
        if not parent.exists():
            return False
        try:
            assert_private_state_path(parent, directory=True)
            if self.path.exists():
                if self.path.is_symlink() or not self.path.is_file() or self.path.stat().st_nlink != 1:
                    return False
                assert_private_state_path(self.path, directory=False)
            elif not create:
                return False
        except (PrivateStateError, OSError, ValueError):
            return False
        return True

    def _load_locked(self) -> None:
        if not self._can_access_disk(create=False):
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return
        if not isinstance(raw, dict):
            return
        filtered = {k: v for k, v in raw.items() if k in _SETTING_FIELDS}
        if filtered.get("audio_mode") == "direct":
            filtered["audio_mode"] = (
                "api"
                if (filtered.get("audio_api_model") or filtered.get("audio_api_key"))
                else "off"
            )
        try:
            # Older versions accepted cleartext remote URLs. Keep these visible for
            # correction, never use them (including with a stored key), and do not
            # replace their addresses with the provider default or discard other settings.
            inactive = {}
            for field in ("llm_api_base_url", "audio_api_base_url"):
                if field in filtered:
                    try:
                        _valid_url(filtered[field])
                    except HttpsRequired:
                        inactive[field] = filtered[field].strip().rstrip("/")
                        filtered[field] = ""
            self._memory = replace(MediaSettings(**filtered).validate(), **inactive)
            self._loaded = True
        except (TypeError, ValueError):
            return

    def _save_locked(self, updated: MediaSettings) -> None:
        if not self.path.parent.exists() and not self.path.parent.parent.exists():
            # Embedded/in-memory workbenches do not have a runtime directory.
            return
        if not self._can_access_disk(create=True):
            raise OSError("media settings storage unavailable")
        temp = self.path.parent / f"watch-media-{secrets.token_hex(8)}.new"
        try:
            with temp.open("x", encoding="utf-8") as handle:
                json.dump(asdict(updated), handle, ensure_ascii=True, separators=(",", ":"))
            assert_private_state_path(temp, directory=False)
            temp.replace(self.path)
        except (PrivateStateError, OSError, ValueError):
            with suppress(OSError):
                temp.unlink(missing_ok=True)
            raise OSError("media settings storage unavailable") from None

    def get(self) -> MediaSettings:
        with self._lock:
            if not self._loaded:
                self._load_locked()
            return replace(self._memory)

    def llm_config_version(self, settings: MediaSettings) -> str:
        # Match inference's normalized wire endpoint; changes of provider, model,
        # or credential must not carry a client's previous sandbox history over.
        provider = settings.llm_api_provider
        model = settings.llm_api_model.strip()
        try:
            endpoint = ("wire", str(service_url(llm_api_endpoint(provider, settings.llm_api_base_url, model))))
        except ValueError:
            # Older cleartext settings can still be displayed for correction.
            # Never substitute a working/default destination for them.
            endpoint = ("inactive", settings.llm_api_base_url)
        binding = json.dumps(
            (provider, endpoint, model, settings.llm_api_key.strip()),
            ensure_ascii=True, separators=(",", ":"),
        ).encode("ascii")
        # Expose only an opaque, process-local comparison tag, not a credential
        # hash that can be checked against guesses offline.
        return hmac.digest(self._llm_version_key, binding, "sha256")[:16].hex()

    def public_dict(self, settings: MediaSettings | None = None) -> dict[str, object]:
        snapshot = self.get() if settings is None else settings
        return dict(snapshot.public_dict(), llm_api_ready=llm_api_configured(snapshot),
                    llm_config_version=self.llm_config_version(snapshot))

    def update(self, patch: dict[str, object]) -> MediaSettings:
        if not isinstance(patch, dict) or not patch.keys() <= _ALLOWED_PATCH_KEYS:
            raise ValueError("unknown media setting")
        clear_key = patch.get("clear_audio_api_key", False)
        if type(clear_key) is not bool:
            raise ValueError("invalid clear_audio_api_key")
        clear_llm_key = patch.get("clear_llm_api_key", False)
        if type(clear_llm_key) is not bool:
            raise ValueError("invalid clear_llm_api_key")
        with self._lock:
            if not self._loaded:
                self._load_locked()
                if not self._loaded and self.path.exists():
                    raise OSError("cannot replace unreadable media settings")
            current = asdict(self._memory)
            for key, value in patch.items():
                if key in {"clear_audio_api_key", "clear_llm_api_key"}:
                    continue
                if key in {"audio_api_key", "llm_api_key"}:
                    if not isinstance(value, str):
                        raise ValueError("invalid api key")
                    if value.strip():
                        current[key] = value
                else:
                    current[key] = value
            if clear_key:
                current["audio_api_key"] = ""
            if clear_llm_key:
                current["llm_api_key"] = ""
            if (clear_key or clear_llm_key) and patch.keys() <= {"clear_audio_api_key", "clear_llm_api_key"}:
                # Erasure must work even before the owner fixes a legacy HTTP URL.
                validated = replace(self._memory, audio_api_key=current["audio_api_key"],
                                    llm_api_key=current["llm_api_key"])
            else:
                validated = MediaSettings(**current).validate()
            for prefix in ("llm_api", "audio_api"):
                key = prefix + "_key"
                if not getattr(validated, key) or patch.get(key, "").strip():
                    continue
                if all(getattr(self._memory, prefix + field) == getattr(validated, prefix + field)
                       for field in ("_provider", "_base_url")):
                    continue
                try:
                    old_destination = credential_destination(self._memory, prefix)
                    new_destination = credential_destination(validated, prefix)
                except HttpsRequired:
                    # Moving away from an inactive legacy service still needs a *new* key.
                    raise KeyDestinationChanged(prefix) from None
                except httpx.InvalidURL:
                    raise ValueError("invalid service URL") from None
                if old_destination != new_destination:
                    raise KeyDestinationChanged(prefix)
            self._save_locked(validated)
            self._memory = validated
            self._loaded = True
            return replace(validated)


def decode_thumb(value: object) -> bytes | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > 1200:
        raise ValueError("invalid thumb")
    raw = base64.b64decode(value, validate=True)
    if len(raw) != THUMB_BYTES:
        raise ValueError("invalid thumb byte length")
    return raw


def thumb_diff(a: bytes, b: bytes) -> float:
    if len(a) != THUMB_BYTES or len(b) != THUMB_BYTES:
        raise ValueError("invalid thumb length")
    return sum(abs(x - y) for x, y in zip(a, b, strict=True)) / (THUMB_BYTES * 255.0)


def wav_rms(raw_wav: bytes) -> float:
    if len(raw_wav) <= 44:
        return 0.0
    pcm = raw_wav[44:]
    usable = len(pcm) - (len(pcm) % 2)
    if usable <= 0:
        return 0.0
    samples = array("h")
    samples.frombytes(pcm[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    total = sum(s * s for s in samples)
    return math.sqrt(total / len(samples)) / 32768.0


def build_wav_header(pcm_bytes: int, sample_rate: int = 16000) -> bytes:
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + pcm_bytes,
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        sample_rate,
        sample_rate * 2,
        2,
        16,
        b"data",
        pcm_bytes,
    )


def concat_wavs(clips: Sequence[bytes], max_seconds: int = MAX_WAV_SECONDS) -> bytes:
    max_pcm = max(1, max_seconds) * 16000 * 2
    parts = bytearray()
    for clip in clips:
        if len(clip) <= 44 or clip[:4] != b"RIFF" or clip[8:16] != b"WAVEfmt ":
            continue
        pcm = clip[44:]
        usable = len(pcm) - (len(pcm) % 2)
        if usable > 0:
            parts.extend(pcm[:usable])
    if len(parts) > max_pcm:
        del parts[: len(parts) - max_pcm]
    return build_wav_header(len(parts)) + bytes(parts)


def make_test_wav(duration_sec: float = 0.5, freq: float = 440.0) -> bytes:
    rate = 16000
    count = max(160, int(rate * duration_sec))
    samples = array("h", (int(12000 * math.sin(2.0 * math.pi * freq * i / rate)) for i in range(count)))
    if sys.byteorder != "little":
        samples.byteswap()
    pcm = samples.tobytes()
    return build_wav_header(len(pcm), rate) + pcm


def clean_transcript(text: str) -> str:
    collapsed = " ".join(text.strip().split())
    if collapsed.lower() in _SILENCE_MARKERS:
        return ""
    return collapsed[:240]


async def post_model(client: httpx.AsyncClient, url: str, *, seconds: int, **kwargs) -> httpx.Response:
    """Bound elapsed time and decoded bytes even for a slow streaming provider."""
    async with asyncio.timeout(seconds):
        async with client.stream("POST", url, follow_redirects=False, **kwargs) as response:
            if response.status_code != 200:
                return httpx.Response(response.status_code)
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > 1_048_576:
                    raise ValueError("model response exceeds limit")
                data.extend(chunk)
            return httpx.Response(
                200, content=bytes(data),
                headers={"content-type": response.headers.get("content-type", "")},
            )


def checked_output(text: str, settings: MediaSettings) -> str:
    text.encode("utf-8")
    if any(key and key in text for key in (settings.audio_api_key, settings.llm_api_key)):
        raise ValueError("sensitive model output")
    return text


def _transcript_payload(response: httpx.Response) -> str:
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
        raise ValueError("invalid transcription response")
    return payload["text"]


def _extract_chat_content(payload: object) -> str:
    if not isinstance(payload, dict):
        return ""
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    msg = choices[0].get("message") if isinstance(choices[0], dict) else None
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    return ""


def _extract_gemini_content(payload: object) -> str:
    if not isinstance(payload, dict):
        return ""
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return ""
    content = candidates[0].get("content") if isinstance(candidates[0], dict) else None
    parts = content.get("parts") if isinstance(content, dict) else None
    if not isinstance(parts, list):
        return ""
    return " ".join(
        part.get("text", "")
        for part in parts
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    )


class LocalAudioTranscriber(Protocol):
    """Reserved interface for pluggable local ASR engines (SenseVoice, faster-whisper, custom)."""

    async def transcribe(self, wav_bytes: bytes, settings: MediaSettings) -> tuple[str, str]: ...


_LOCAL_TRANSCRIBERS: dict[str, LocalAudioTranscriber] = {}


def register_local_transcriber(engine: str, backend: LocalAudioTranscriber) -> None:
    if engine not in LOCAL_ASR_ENGINES:
        raise ValueError("invalid local_asr_engine")
    _LOCAL_TRANSCRIBERS[engine] = backend


def unregister_local_transcriber(engine: str) -> None:
    _LOCAL_TRANSCRIBERS.pop(engine, None)


def get_local_transcriber(engine: str) -> LocalAudioTranscriber | None:
    return _LOCAL_TRANSCRIBERS.get(engine)


def list_local_transcribers() -> list[str]:
    return sorted(_LOCAL_TRANSCRIBERS)


async def transcribe_local_audio(wav_bytes: bytes, settings: MediaSettings) -> tuple[str, str]:
    """Dispatch a WAV clip to the registered local ASR backend if installed."""
    backend = get_local_transcriber(settings.local_asr_engine)
    if backend is None:
        return "local_unavailable", ""
    try:
        async with asyncio.timeout(20):
            status, raw_text = await backend.transcribe(wav_bytes, settings)
        cleaned = clean_transcript(checked_output(raw_text, settings))
    except TimeoutError:
        return "timeout", ""
    except Exception:
        return "http_error", ""
    if status == "ok" and not cleaned:
        return "empty", ""
    return status, cleaned


async def transcribe_audio(
    wav_bytes: bytes,
    settings: MediaSettings,
    *,
    client: httpx.AsyncClient | None = None,
) -> tuple[str, str]:
    """Transcribe a WAV clip using the configured external audio API."""
    if not audio_api_configured(settings):
        return "config_incomplete", ""
    model = settings.audio_api_model.strip()
    provider = settings.audio_api_provider
    try:
        endpoint = str(service_url(_audio_api_endpoint(provider, settings.audio_api_base_url, model)))
    except ValueError:
        return "config_incomplete", ""
    key = settings.audio_api_key.strip()

    instruction = settings.audio_api_prompt.strip() or _TRANSCRIBE_PROMPT
    own_client = client is None
    active_client = client or httpx.AsyncClient(
        timeout=20.0, follow_redirects=False, trust_env=not _is_loopback_url(endpoint),
    )
    try:
        if provider == "openai_transcriptions":
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            data: dict[str, str] = {"model": model}
            if settings.audio_api_language:
                data["language"] = settings.audio_api_language
            if settings.audio_api_prompt:
                data["prompt"] = settings.audio_api_prompt
            response = await post_model(
                active_client, endpoint, seconds=20,
                headers=headers,
                data=data,
                files={"file": ("clip.wav", wav_bytes, "audio/wav")},
            )
            if response.status_code in (401, 403):
                return "auth_error", ""
            if response.status_code != 200:
                return "http_error", ""
            ctype = response.headers.get("content-type", "").lower()
            if "json" in ctype:
                raw_text = _transcript_payload(response)
            else:
                raw_text = response.text
        elif provider == "deepseek_asr":
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            response = await post_model(
                active_client, endpoint, seconds=20,
                headers=headers,
                files={"file": ("clip.wav", wav_bytes, "audio/wav")},
            )
            if response.status_code in (401, 403):
                return "auth_error", ""
            if response.status_code != 200:
                return "http_error", ""
            raw_text = _transcript_payload(response)
        elif provider == "openai_audio_chat":
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            b64 = base64.b64encode(wav_bytes).decode("ascii")
            body = {
                "model": model,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": instruction},
                            {"type": "input_audio", "input_audio": {"data": b64, "format": "wav"}},
                        ],
                    }
                ],
                "temperature": 0,
            }
            response = await post_model(
                active_client, endpoint, seconds=20,
                headers=headers,
                json=body,
            )
            if response.status_code in (401, 403):
                return "auth_error", ""
            if response.status_code != 200:
                return "http_error", ""
            raw_text = _extract_chat_content(response.json())
        elif provider == "gemini_native":
            b64 = base64.b64encode(wav_bytes).decode("ascii")
            body = {
                "contents": [
                    {
                        "parts": [
                            {"text": instruction},
                            {"inline_data": {"mime_type": "audio/wav", "data": b64}},
                        ]
                    }
                ]
            }
            response = await post_model(
                active_client, endpoint, seconds=20,
                headers={"x-goog-api-key": key},
                json=body,
            )
            if response.status_code in (401, 403):
                return "auth_error", ""
            if response.status_code != 200:
                return "http_error", ""
            raw_text = _extract_gemini_content(response.json())
        else:
            return "config_incomplete", ""
        checked_output(raw_text, settings)
    except (httpx.TimeoutException, TimeoutError):
        return "timeout", ""
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError):
        return "http_error", ""
    finally:
        if own_client:
            await active_client.aclose()

    cleaned = clean_transcript(raw_text)
    if not cleaned:
        return "empty", ""
    return "ok", cleaned
