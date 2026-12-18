"""Desktop watch media settings, frame-diff & WAV helpers, and external audio API client."""
from __future__ import annotations

import base64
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
from urllib.parse import quote, urlsplit

import httpx

from .private_state import PrivateStateError, assert_private_state_path

AUDIO_MODES = ("off", "direct", "api", "local")
AUDIO_API_PROVIDERS = ("openai_transcriptions", "openai_audio_chat", "gemini_native", "deepseek_asr")
LLM_API_PROVIDERS = ("openai_chat", "gemini_native", "anthropic_messages")
LOCAL_ASR_ENGINES = ("sensevoice", "faster_whisper", "custom")
LOCAL_ASR_DEVICES = ("cuda", "cpu", "auto")
CODEX_EFFORTS = ("", "low", "medium", "high", "xhigh")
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


def mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 6:
        return "***"
    return f"{key[:3]}***{key[-4:]}"


def _valid_int(value: object, lo: int, hi: int) -> int:
    if type(value) is not int or not lo <= value <= hi:
        raise ValueError("invalid integer setting")
    return value


def _valid_float(value: object, lo: float, hi: float) -> float:
    if type(value) not in (int, float) or not math.isfinite(float(value)):
        raise ValueError("invalid float setting")
    num = float(value)
    if not lo <= num <= hi:
        raise ValueError("float setting out of range")
    return round(num, 4)


def _valid_url(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid url")
    if any(ch in "\r\n\t\x00" for ch in value):
        raise ValueError("invalid url")
    trimmed = value.strip()
    if not trimmed:
        return ""
    if len(trimmed) > 512 or any(ch.isspace() for ch in trimmed):
        raise ValueError("invalid url")
    parsed = urlsplit(trimmed)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError("invalid url")
    return trimmed.rstrip("/")


def _valid_single_line(value: object, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid text")
    if any(ord(ch) < 32 for ch in value):
        raise ValueError("invalid text")
    trimmed = value.strip()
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
    audio_mode: str = "direct"
    audio_interval_sec: int = 6
    audio_silence_rms: float = 0.008
    reply_cooldown_sec: int = 60
    hide_cli: bool = True
    codex_model: str = ""
    codex_effort: str = ""
    agy_model: str = "gemini-4-hydrogen-high"
    agy_effort: str = "high"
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
        if type(self.hide_cli) is not bool:
            raise ValueError("invalid hide_cli")
        codex_model = _valid_cli_model(self.codex_model)
        if self.codex_effort not in CODEX_EFFORTS:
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
        )

    def public_dict(self) -> dict[str, object]:
        data = asdict(self)
        key = str(data.pop("audio_api_key", ""))
        data["audio_api_has_key"] = bool(key)
        data["audio_api_key_hint"] = mask_key(key)
        llm_key = str(data.pop("llm_api_key", ""))
        data["llm_api_has_key"] = bool(llm_key)
        data["llm_api_key_hint"] = mask_key(llm_key)
        return data


def llm_api_configured(settings: MediaSettings) -> bool:
    if not settings.llm_api_model.strip():
        return False
    base = settings.llm_api_base_url.strip().rstrip("/")
    if not base:
        if settings.llm_api_provider == "gemini_native":
            base = _DEFAULT_GEMINI_BASE
        elif settings.llm_api_provider == "anthropic_messages":
            base = _DEFAULT_ANTHROPIC_BASE
        else:
            base = _DEFAULT_OPENAI_BASE
    return bool(settings.llm_api_key.strip()) or _is_loopback_url(base)


_SETTING_FIELDS = frozenset(MediaSettings.__dataclass_fields__)
_ALLOWED_PATCH_KEYS = _SETTING_FIELDS | {"clear_audio_api_key", "clear_llm_api_key"}


class MediaSettingsStore:
    """Thread-safe private store for desktop watch media and CLI visibility settings."""

    def __init__(self, root: Path) -> None:
        self.path = Path(root) / ".runtime/data/watch-media-settings.json"
        self._lock = threading.Lock()
        self._memory = MediaSettings()
        self._loaded = False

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
        except (OSError, ValueError, UnicodeDecodeError):
            return
        if not isinstance(raw, dict):
            return
        filtered = {k: v for k, v in raw.items() if k in _SETTING_FIELDS}
        try:
            self._memory = MediaSettings(**filtered).validate()
            self._loaded = True
        except (TypeError, ValueError):
            return

    def _save_locked(self) -> None:
        if not self._can_access_disk(create=True):
            return
        temp = self.path.parent / f"watch-media-{secrets.token_hex(8)}.new"
        try:
            with temp.open("x", encoding="utf-8") as handle:
                json.dump(asdict(self._memory), handle, ensure_ascii=True, separators=(",", ":"))
            temp.replace(self.path)
            assert_private_state_path(self.path, directory=False)
        except (PrivateStateError, OSError, ValueError):
            with suppress(OSError):
                temp.unlink(missing_ok=True)

    def get(self) -> MediaSettings:
        with self._lock:
            if not self._loaded:
                self._load_locked()
            return replace(self._memory)

    def public_dict(self) -> dict[str, object]:
        return self.get().public_dict()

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
            validated = MediaSettings(**current).validate()
            self._memory = validated
            self._loaded = True
            self._save_locked()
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


def _is_loopback_url(url: str) -> bool:
    if not url:
        return False
    host = (urlsplit(url).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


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
    status, raw_text = await backend.transcribe(wav_bytes, settings)
    cleaned = clean_transcript(raw_text)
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
    model = settings.audio_api_model.strip()
    provider = settings.audio_api_provider
    base = settings.audio_api_base_url.strip().rstrip("/")
    if not base:
        if provider == "gemini_native":
            base = _DEFAULT_GEMINI_BASE
        elif provider == "deepseek_asr":
            base = _DEFAULT_DEEPSEEK_BASE
        else:
            base = _DEFAULT_OPENAI_BASE
    key = settings.audio_api_key.strip()
    if provider != "deepseek_asr" and not model:
        return "config_incomplete", ""
    if not key and (provider in {"gemini_native", "deepseek_asr"} or not _is_loopback_url(base)):
        return "config_incomplete", ""

    instruction = settings.audio_api_prompt.strip() or _TRANSCRIBE_PROMPT
    own_client = client is None
    active_client = client or httpx.AsyncClient(timeout=20.0, follow_redirects=False)
    try:
        if provider == "openai_transcriptions":
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            data: dict[str, str] = {"model": model}
            if settings.audio_api_language:
                data["language"] = settings.audio_api_language
            if settings.audio_api_prompt:
                data["prompt"] = settings.audio_api_prompt
            response = await active_client.post(
                f"{base}/audio/transcriptions",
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
                raw_text = str(response.json().get("text", ""))
            else:
                raw_text = response.text
        elif provider == "deepseek_asr":
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            endpoint = base if base.endswith("/tools/asr") else f"{base}/tools/asr"
            response = await active_client.post(
                endpoint,
                headers=headers,
                files={"file": ("clip.wav", wav_bytes, "audio/wav")},
            )
            if response.status_code in (401, 403):
                return "auth_error", ""
            if response.status_code != 200:
                return "http_error", ""
            raw_text = str(response.json().get("text", ""))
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
            response = await active_client.post(
                f"{base}/chat/completions",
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
            response = await active_client.post(
                f"{base}/v1beta/models/{quote(model, safe='')}:generateContent",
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
    except httpx.TimeoutException:
        return "timeout", ""
    except (httpx.HTTPError, ValueError):
        return "http_error", ""
    finally:
        if own_client:
            await active_client.aclose()

    cleaned = clean_transcript(raw_text)
    if not cleaned:
        return "empty", ""
    return "ok", cleaned
