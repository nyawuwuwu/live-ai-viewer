"""Local desktop watch sessions, agent permissions and optional CLI lifecycle."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
import time
from collections import Counter, deque
from contextlib import suppress
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, Request

from .companion import (
    AGY_PATH_HINT,
    CODEX_MODEL_PRESETS,
    Companion,
    agy_frame_path,
    agy_path_issue,
    discover_agy_models,
    ensure_agy_frame_directory,
    installed_cli,
    sync_workspace_mcp_configs,
)
from .http_api import _bounded_json, _error, _json_body, _while_connected
from .private_state import (
    assert_private_state_path,
    require_private_artifact,
    write_private_file_atomic,
)
from .watch_api_runner import (
    API_INPUT_UNAVAILABLE_HINT,
    api_input_unavailable,
    same_llm_settings,
    test_llm_api,
)
from .watch_audio_queue import PCM_BYTES_PER_SECOND, ListenQueue
from .watch_chat_limits import LOCAL_CHAT_MAX_LIMIT
from .watch_cli_catalog import cli_catalog
from .watch_delivery import (
    BudgetLimitError,
    BudgetParamError,
    BudgetStorageError,
    Delivery,
    is_midnight_guard,
    validate_gift_params,
)
from .watch_media import (
    MAX_WAV_BYTES,
    KeyDestinationChanged,
    MediaSettings,
    MediaSettingsStore,
    checked_output,
    concat_wavs,
    decode_thumb,
    llm_api_configured,
    make_test_wav,
    thumb_diff,
    transcribe_audio,
    transcribe_local_audio,
    wav_rms,
)
from .watch_model_catalog import api_catalog
from .watch_model_catalog import result as catalog_result
from .watch_owner_message import MAX_SEQUENCE, OwnerInbox
from .watch_personas import PersonaPresetStore, persona_version_tag
from .watch_sandbox import SandboxTurn, run_sandbox_turn
from .watch_sessions import scope_for

_BRIDGE_LEASE_SEC = 90
_STOP_CONFIRM_SEC = 9.0
_READER_EXIT_SEC = 7.0
MAX_JPEG = 307200
MAX_PREVIEW_JPEG_B64 = 160 * 1024
LOCAL_PREVIEW_TTL = 8
WALLET_SAMPLE_TTL = 15  # Five normal reader polls without a fresh visible balance.
WALLET_SIGHTING_TTL = 0.45  # Reader caps its optional display probe at 300 ms.
MAX_WAV = MAX_WAV_BYTES
INPUTS = {"page", "share", "login"}
STATES = {"opening", "login", "playing", "chat_only", "waiting", "offline", "verify", "stalled",
          "room_unverified", "error", "closed", "cleanup_unknown"}
ROOM_REJECTION_REASONS = {
    "route_unrecognized", "room_mismatch", "metadata_missing", "metadata_conflict",
    "navigation_changed", "document_unverified", "account_changed",
}


def _resolve_node_exe(root: Path) -> str | None:
    """Prefer the bundled portable Node runtime when present, else fall back to PATH."""
    bundled = Path(root) / "runtime" / "node" / "node.exe"
    try:
        if bundled.is_file() and not bundled.is_symlink() and bundled.resolve() == bundled.absolute():
            return str(bundled)
    except OSError:
        pass
    return shutil.which("node.exe")


def room_number(value: str) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError
    value = value.strip()
    if value.startswith("live.bilibili.com/"):
        value = "https://" + value
    if "://" in value:
        url = urlsplit(value)
        if url.scheme not in ("http", "https") or url.netloc.lower() != "live.bilibili.com":
            raise ValueError
        value = url.path.removeprefix("/").removesuffix("/")
    if not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) > 2**63 - 1:
        raise ValueError
    return value


def _reported_room_id(value: object) -> str:
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value) and int(value) <= 2**63 - 1:
        return value
    return ""


def _media(value: str, *, audio=False) -> str:
    limit = MAX_WAV if audio else MAX_JPEG
    if not isinstance(value, str) or len(value) > 4 * ((limit + 2) // 3):
        raise ValueError
    raw = base64.b64decode(value, validate=True)
    if len(raw) > limit:
        raise ValueError
    if audio:
        if (len(raw) <= 44 or raw[:4] != b"RIFF" or raw[8:16] != b"WAVEfmt "
                or raw[36:40] != b"data" or int.from_bytes(raw[24:28], "little") != 16000
                or raw[20:24] != b"\x01\x00\x01\x00" or raw[34:36] != b"\x10\x00"):
            raise ValueError
    elif len(raw) < 16 or not raw.startswith(b"\xff\xd8") or not raw.endswith(b"\xff\xd9"):
        raise ValueError
    return value


def _text(value: object, size: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > size:
        raise ValueError
    value.encode("utf-8")
    return value.strip()


class WatchStartSuperseded(RuntimeError):
    """An emergency stop invalidated an admitted but incomplete start."""


class WatchCleanupUnconfirmed(RuntimeError):
    """Previous reader cleanup still needs proof or manual intervention."""


class Watch:
    def __init__(self, root: Path):
        self.root = root
        self.ident = ""
        self.source = ""
        self.room = ""
        self.resolved_room = ""
        self.status = "idle"
        self.room_rejection_reason = ""
        self.task = None
        self.process = None
        self._reader_stop_requested = False
        self._reader_cleanup_unconfirmed = False
        self.start_admission_epoch = 0
        self.lock = asyncio.Lock()
        self.changed = asyncio.Event()
        self.last_ui = time.monotonic()
        self.last_input = 0.0
        self.last_frame = 0.0
        self.capture_epoch = ""
        self.waiting_for_share_frame = False
        self.waiting_for_page_input = False
        self._fresh_managed_after_revoke = False
        self.jpeg = self.wav = ""
        self._local_preview_jpeg = ""
        self._local_preview_at = 0.0
        self._video_frame_unavailable = False
        self._read_only_video = False
        self.agent_jpeg = ""
        self.agent_thumb: bytes | None = None
        self.agent_frame_at = 0.0
        self.agent_frame_version = 0
        self.last_diff: float | None = None
        self.audio_chunks: deque[tuple[float, bytes]] = deque(maxlen=8)
        self.last_audio = 0.0
        self.audio_rms = 0.0
        self.audio_version = 0
        self.speech: deque[dict[str, str]] = deque(maxlen=12)
        self.audio_api_status = "idle"
        self._asr_queue = ListenQueue()
        self._reader_overflow_samples = 0
        self._asr_timer: asyncio.TimerHandle | None = None
        self._audio_revoked = False
        self._preview_cloud_audio = False
        self._reader_audio_epoch = 0
        self._reader_observation_epoch = 0
        self._last_audio_api_at = 0.0
        self._audio_api_task: asyncio.Task | None = None
        self._cancelling_audio_tasks: set[asyncio.Task] = set()
        self.lines = deque(maxlen=24)
        self._line_entries: deque[tuple[int, str]] = deque(maxlen=24)
        self._speech_entries: deque[tuple[int, str]] = deque(maxlen=12)
        self.replies = deque(maxlen=30)
        self.started_at = 0.0
        self.last_stats = None
        self._older_replies = Counter()
        self._speech_count = 0
        self._session_batteries = 0
        self.version = 0
        self.note = ""
        self.owner_inbox = OwnerInbox()
        self.auth_mode: Literal["", "managed_cli", "managed_api", "external"] = ""
        self.persona = {}
        self.client = ""
        self._lease_generation = None
        self.stream_end_count = 0
        self.room_verification_epoch = 0
        self.last_read = 0.0
        self._sent_context: tuple[str, dict, str] | None = None
        self._last_watch_delivery = 0.0
        self._frame_file = agy_frame_path(root)
        self.turns = {}
        self.last_reply = 0
        self.paused = lambda: False
        self.outputs = Delivery(root)
        self.media = MediaSettingsStore(root)
        self.personas = PersonaPresetStore(root)
        self._persona_version_key = secrets.token_bytes(32)
        self.share_has_audio = False
        self.runner = Companion(root)
        self.pending = {}
        self._receipt_owner: asyncio.Task | None = None
        self._delivery_done = asyncio.Event()
        self._delivery_done.set()
        self.exact_room = False
        self.logged_in = True
        self._reader_account_changed = False
        self.battery_balance: int | None = None
        self._battery_balance_at = 0.0
        self._battery_balance_epoch: int | None = None
        self._wallet_sighting: tuple[str, tuple[int, str, str], float] | None = None
        self.chat_max_length = 0
        self._recent_self_chats: deque[tuple[float, str]] = deque(maxlen=16)
        self.writer_ready = False
        self.writer_status = ""

    def permissions(self, scan=False):
        self.outputs.scan_pending = scan
        self.turns.clear()
        if self.source == "page" and self.process and not self.process.stdin.is_closing():
            command = {"kind": "permissions", "revision": self.outputs.revision, "scan": scan}
            with suppress(OSError, RuntimeError):
                self.process.stdin.write(json.dumps(command).encode("ascii") + b"\n")
        self.signal()

    @property
    def cloud_audio_allowed(self) -> bool:
        # An external client's read grant is not permission to send the
        # preview's audio to a separate transcription service.
        return (not self._audio_revoked and (self.source != "page" or bool(self.history_scope()))
                and (self._preview_cloud_audio or self.auth_mode in {"managed_cli", "managed_api"}))

    def _listening_enabled(self, settings: MediaSettings) -> bool:
        return not self._audio_revoked and (
            settings.audio_mode == "local" or (settings.audio_mode == "api" and self.cloud_audio_allowed)
        )

    def send_media_config(self):
        if self.source in {"page", "share"} and self.process and not self.process.stdin.is_closing():
            command = {"kind": "media", "audioEpoch": self._reader_audio_epoch,
                       "observationEpoch": self._reader_observation_epoch,
                       "audio": (self.source == "page" and self.exact_room
                                 and self._listening_enabled(self.media.get()))}
            with suppress(OSError, RuntimeError):
                self.process.stdin.write(json.dumps(command).encode("ascii") + b"\n")

    def share_expired(self, now: float) -> bool:
        # Writer chat and late ASR results are not proof of a running capture.
        return self.source == "share" and now - (self.last_frame or self.started_at) >= 30

    def _input_room_verified(self) -> bool:
        return self.source != "page" or self.exact_room

    def _capture_ready_for_runner(self) -> bool:
        return (
            self.ready()
            and not self.waiting_for_share_frame
            and not self.waiting_for_page_input
        )

    def ready(self):
        if (not self.ident or self.lock.locked() or self.source == "login" or self.paused()
                or self._reader_stop_requested or self._reader_cleanup_unconfirmed
                or (self.source == "page" and not self.history_scope())):
            return False
        now = time.monotonic()
        return (self.status in {"playing", "chat_only"} and bool(self.last_input)
                and now - self.last_input < 30 and not self.share_expired(now))

    def can_write(self):
        # A shared tab proves capture liveness, not its Bilibili room. An
        # independently read chat window does not bind it to the shared tab.
        now = time.monotonic()
        return (self.source == "page" and bool(self.history_scope()) and self.logged_in
                and not self._reader_account_changed
                and self.status == "playing" and self.allowed and not self.paused()
                and not self._read_only_video and not self.waiting_for_page_input
                and not self.lock.locked() and now - self.last_input < 18)

    def _chat_lines(self, lines: list, now: float) -> list[str]:
        while self._recent_self_chats and now - self._recent_self_chats[0][0] > 25.0:
            self._recent_self_chats.popleft()
        recent = {msg for _, msg in self._recent_self_chats}
        visible = []
        for row in lines:
            if isinstance(row, dict) and set(row) == {"line", "ownText"}:
                # Only the reader's verified own-account DOM rows carry this field.
                # A nickname, suffix, or identical text from anybody else is not proof.
                line = _text(row["line"], 500)
                if _text(row["ownText"], 500) in recent:
                    continue
            else:
                line = _text(row, 500)
            visible.append(line)
        return visible

    def _has_output_state(self) -> bool:
        d = self.outputs
        return d.chat or d.gift or d.scan_pending or d.scanned

    def _apply_page_meta(self, item: dict) -> None:
        if "loggedIn" in item:
            self.logged_in = item["loggedIn"] is True and not self._reader_account_changed
            if not self.logged_in and self._has_output_state():
                self.outputs.disable()
                self.permissions()
        raw_max = item.get("chatMaxLength")
        if type(raw_max) is int and 0 <= raw_max <= 200:
            self.chat_max_length = raw_max

    def persona_version(self, source: str, persona: dict) -> str:
        return persona_version_tag(self._persona_version_key, source=source, persona=persona)

    def sync_persona(self, persona: dict) -> None:
        if self.allowed and isinstance(persona, dict) and persona:
            if self.persona != persona:
                self.turns.clear()
            self.persona = dict(persona)
            self.signal()

    async def submit(self, kind, **payload):
        if not self.can_write() or not self.process or self.pending:
            return "blocked"
        key = secrets.token_hex(12)
        request = dict(kind=kind, id=key, revision=self.outputs.revision,
                       deadline=int(time.time() * 1000) + 5500, **payload)
        waiter = asyncio.get_running_loop().create_future()
        self.pending[key] = waiter
        self._receipt_owner = asyncio.current_task()
        self._delivery_done.clear()
        try:
            self.process.stdin.write(json.dumps(request).encode("ascii") + b"\n")
            async with asyncio.timeout(7):
                await self.process.stdin.drain()
                return await waiter
        except (TimeoutError, OSError, RuntimeError):
            return "unknown"
        finally:
            self.pending.pop(key, None)
            self._receipt_owner = None
            self._delivery_done.set()

    def receive(self, item):
        if "localPreview" in item:
            # Separate child-IPC lane. It never goes through the verified image,
            # audio, history, agent liveness or delivery handling below.
            self._receive_local_preview(item)
            return
        if "receipt" in item:
            waiter = self.pending.get(item["receipt"])
            if waiter and not waiter.done():
                status = item.get("outcome")
                waiter.set_result(status if status in {"blocked", "submitted"} else "unknown")
            return
        if self._reader_stop_requested or self._reader_cleanup_unconfirmed:
            return  # only outstanding delivery receipts may still be drained
        if item.get("kind") == "wallet_sighting":
            self._receive_wallet_sighting(item)
            return
        if "menu" in item:
            d = self.outputs
            if ((d.gift or d.scan_pending) and type(item.get("revision")) is int
                    and item["revision"] == d.revision and self.can_write()):
                parsed_menu = []
                for i in item["menu"][:24]:
                    if type(i.get("unit")) is int and 0 < i["unit"] < 100000000:
                        entry = {"name": _text(i["name"], 32), "unit": i["unit"]}
                        if i.get("singleOnly") is True:
                            entry["single_only"] = True
                        parsed_menu.append(entry)
                d.menu = parsed_menu
                d.scanned, d.scan_pending = True, False
                self.signal()
            return
        if (item.get("status") in {"playing", "connected", "chat_only"}
                or item.get("writerStatus") == "ready"):
            # Legacy startup fixtures may omit epoch zero. After any settings
            # cutover, both plain text and JPEG require the new reader epoch.
            epoch = item.get("observationEpoch", 0)
            if type(epoch) is not int or epoch != self._reader_observation_epoch:
                return
        if self.source == "share":
            # Only the explicit /watch/frame upload supplies a shared picture or
            # audio. This child pipe is exclusively the optional chat reader.
            if item.get("writer") is not True or not self.room:
                return
            writer_status = item.get("writerStatus", "")
            if writer_status not in {
                "opening", "ready", "login", "verify", "offline", "error", "closed", "cleanup_unknown",
            }:
                raise ValueError
            self.exact_room = item.get("targetRoom") == self.room and item.get("exactRoom") is True
            self.writer_ready = (
                writer_status == "ready" and item.get("writerReady") is True and self.exact_room
            )
            self.writer_status = writer_status
            if not self.writer_ready:
                if self.outputs.chat or self.outputs.gift:
                    self.outputs.disable()
                    self.permissions()
                self._drop_auxiliary_chat()
                self.signal()
                return
            self._apply_page_meta(item)
            lines = item.get("lines", [])
            if not isinstance(lines, list) or len(lines) > 40:
                raise ValueError
            now = time.monotonic()
            new = self._chat_lines(lines, now)
            if new:
                self.lines.extend(new)
                self.version += 1
                self._line_entries.extend((self.version, line) for line in new)
                self.last_input = now
            self.signal()
            return
        if "writer" not in item:
            self.ingest(item, from_reader=True)

    def _wallet_context(self, item: dict) -> tuple[int, str, str] | None:
        if (self.source != "page" or not self.ident or not self.exact_room or not self.logged_in
                or self._reader_stop_requested or self._reader_cleanup_unconfirmed
                or self.lock.locked() or self.paused() or self.status not in {"playing", "chat_only"}):
            return None
        epoch = item.get("observationEpoch")
        if type(epoch) is not int or epoch != self._reader_observation_epoch:
            return None
        canonical = _reported_room_id(item.get("resolvedRoomId"))
        short_raw = item.get("resolvedShortId", "")
        short = _reported_room_id(short_raw)
        if (not canonical or canonical != self.resolved_room or self.room not in (canonical, short)
                or (short_raw != "" and (not short or short == canonical))):
            return None
        return epoch, canonical, short

    def _receive_wallet_sighting(self, item: dict) -> None:
        # Optional one-shot already-authorized Reader IPC. This must never
        # update liveness, media, chat, models or gift state.
        pending = self._wallet_sighting
        if (not pending or item.keys() != {"kind", "readId", "observationEpoch", "resolvedRoomId",
                                          "resolvedShortId", "batteryBalance"}
                or item.get("readId") != pending[0]):
            return
        self._wallet_sighting = None
        now = time.monotonic()
        context = self._wallet_context(item)
        amount = item.get("batteryBalance")
        if (context is None or context != pending[1] or now > pending[2]
                or type(amount) is not int or not 0 <= amount < 2**31):
            return
        self.battery_balance = amount
        self._battery_balance_at = now
        self._battery_balance_epoch = context[0]

    def _receive_local_preview(self, item: dict) -> None:
        if (self.source != "page" or not self.ident or self.paused() or self.lock.locked()
                or self.status in {"closed", "error", "cleanup_unknown", "stopping"}
                or item.keys() != {"observationEpoch", "localPreview"}
                or type(item.get("observationEpoch")) is not int
                or item["observationEpoch"] != self._reader_observation_epoch):
            return
        preview = item["localPreview"]
        if not isinstance(preview, dict) or preview.keys() != {"room", "jpeg"} or preview["room"] != self.room:
            return
        # Apply the normal transition out of a proved room (including cancel
        # and output revocation) separately from the picture destined for UI.
        self.ingest({"status": "room_unverified", "exactRoom": False, "roomRejection": "metadata_missing"})
        jpeg = preview["jpeg"]
        if not isinstance(jpeg, str) or not jpeg or len(jpeg) > MAX_PREVIEW_JPEG_B64:
            return
        with suppress(ValueError):
            self._local_preview_jpeg = _media(jpeg)
            self._local_preview_at = time.monotonic()

    def _drop_auxiliary_chat(self) -> None:
        # Clear only the independently selected web chat. The operator's
        # consented tab frame/audio remains available for local responses.
        if self.lines:
            self.room_verification_epoch += 1
            self.lines.clear()
            self._line_entries.clear()
            self.turns.clear()
            self.last_input = max(self.last_frame, self.last_audio)

    def _write_frame_file(self, jpeg_b64: str) -> str:
        if (self.auth_mode != "managed_cli" or self.runner.kind != "agy" or self.source == "login"
                or self.runner._cli_stream_end_count != self.stream_end_count
                or not jpeg_b64 or (self.source == "page" and not self.history_scope())):
            return ""
        try:
            raw = base64.b64decode(jpeg_b64, validate=True)
            ensure_agy_frame_directory(self.root)
            write_private_file_atomic(self._frame_file, raw)
            return self._frame_file.absolute().as_posix()
        except (OSError, ValueError, RuntimeError):
            self._clear_frame_file()
            return ""

    def _clear_frame_file(self) -> None:
        # Never provision a directory to clear a frame. Do not traverse an
        # unchecked ancestor or touch the ordinary human-readable workspace.
        frame = self._frame_file
        with suppress(OSError, ValueError, RuntimeError):
            require_private_artifact(frame.parent.parent, directory=True)
            require_private_artifact(frame.parent, directory=True)
            require_private_artifact(frame, directory=False)
            frame.unlink()

    def signal(self):
        self.changed.set()
        self.changed = asyncio.Event()

    @property
    def allowed(self) -> bool:
        return bool(self.auth_mode)

    def authorize(
        self, allowed: bool, persona=None, *, mode: Literal["managed_cli", "managed_api", "external"] = "external"
    ):
        if allowed and mode not in ("managed_cli", "managed_api", "external"):
            raise ValueError("invalid_auth_mode")
        if allowed and self.allowed and self.auth_mode != mode:
            raise RuntimeError("revoke_before_switch")
        if not allowed and self.allowed:
            self._fresh_managed_after_revoke = True
        previous_revoke, previous_cloud = self._audio_revoked, self.cloud_audio_allowed
        self.auth_mode = mode if allowed else ""
        self._audio_revoked = not allowed
        if not allowed:
            self._preview_cloud_audio = False
        if previous_revoke != self._audio_revoked or previous_cloud != self.cloud_audio_allowed:
            self._reader_audio_epoch += 1
        if (self.source == "share" and self.cloud_audio_allowed and not previous_cloud
                and self.media.get().audio_mode == "api"):
            # A delayed upload sampled in local-only preview cannot be sent to
            # the newly authorized transcriber under its old capture token.
            self.renew_capture_epoch()
        if not allowed:
            self.owner_inbox.end("run_ended")
            self.outputs.disable()
            self.permissions()
            self.clear_audio()
            self.runner.stop(receipt_owner=self._receipt_owner)
            self._clear_frame_file()
        self.send_media_config()
        self.client = ""
        self._lease_generation = None
        self.last_read = 0.0
        self._sent_context = None
        self._last_watch_delivery = 0.0
        self.turns.clear()
        self.persona = persona or {}
        self.signal()

    def renew_capture_epoch(self) -> None:
        # This gate belongs to the selected tab, not to the viewer lease.
        self.capture_epoch = secrets.token_urlsafe(18) if self.source == "share" else ""

    def advance_observation_epoch(self) -> bool | None:
        """Fence the menu wiped by Reader; return any matching scan request."""
        self._reader_observation_epoch += 1
        self._clear_battery_balance()
        d = self.outputs
        if self.source == "page" and (d.gift or d.scanned or d.scan_pending):
            rescan = d.gift or d.scan_pending
            d.invalidate_menu()
            d.revision += 1
            self.turns.clear()
            return rescan
        return None

    def managed_start_scope(self) -> tuple[str, str, int | str, int]:
        epoch = self.capture_epoch if self.source == "share" else self._reader_observation_epoch
        return self.source, self.ident, epoch, self.stream_end_count

    def prepare_managed_client(self) -> tuple[str, str, int | str, int] | None:
        # A fresh grant must not give a new run previously observed input, even
        # when the named client is unchanged (its external account may not be).
        # Automatic child recovery stays within one still-authorized run.
        if self.source not in {"page", "share"}:
            return None
        if self._fresh_managed_after_revoke:
            self._fresh_managed_after_revoke = False
            local_preview = self.jpeg if self._input_room_verified() else ""
            self.renew_capture_epoch()
            had_outputs = self._has_output_state()
            if had_outputs:
                self.outputs.disable()
            self.advance_observation_epoch()
            self._reader_audio_epoch += 1
            self.waiting_for_share_frame = self.source == "share"
            self.waiting_for_page_input = self.source == "page"
            self.clear_input(preserve_heartbeat=True)
            self.jpeg = local_preview  # owner-only, never an agent observation
            self.send_media_config()
            if had_outputs:
                self.permissions()
        if self.waiting_for_share_frame or self.waiting_for_page_input:
            return self.managed_start_scope()
        return None

    def managed_start_ready(self) -> bool:
        if not self.ready():
            return False
        if self.source == "share":
            return not self.waiting_for_share_frame and bool(self.agent_jpeg)
        if self.source != "page" or not (self.agent_jpeg or self._line_entries or self._speech_entries):
            return False
        self.waiting_for_page_input = False
        return True

    def _audio_task_finished(self, task: asyncio.Task) -> None:
        self._cancelling_audio_tasks.discard(task)
        if not task.cancelled():
            # Do not log an abandoned transcriber exception or its private input.
            task.exception()

    def _unfinished_audio_tasks(self) -> set[asyncio.Task]:
        tasks = self._cancelling_audio_tasks.copy()
        if self._audio_api_task is not None:
            tasks.add(self._audio_api_task)
        return {task for task in tasks if not task.done()}

    def clear_audio(self):
        task, self._audio_api_task = self._audio_api_task, None
        if task is not None:
            if task.done():
                self._audio_task_finished(task)
            else:
                # Fence stale results immediately without losing the task that
                # still owns cleanup (including when settings have restarted ASR).
                self._cancelling_audio_tasks.add(task)
                task.add_done_callback(self._audio_task_finished)
                task.cancel()
        self.wav = ""
        self.audio_chunks.clear()
        if self._asr_timer is not None:
            self._asr_timer.cancel()
            self._asr_timer = None
        self._asr_queue = ListenQueue()
        self._reader_overflow_samples = 0
        self.speech.clear()
        self._speech_entries.clear()
        self.last_audio = 0.0
        self.audio_rms = 0.0
        self.audio_version = 0
        self.audio_api_status = "idle"
        self._last_audio_api_at = 0.0

    def _clear_battery_balance(self) -> None:
        self.battery_balance = None
        self._battery_balance_at = 0.0
        self._battery_balance_epoch = None
        self._wallet_sighting = None

    def clear_input(self, *, preserve_heartbeat: bool = False):
        self._clear_battery_balance()
        self.clear_audio()
        self._clear_local_preview()
        self._video_frame_unavailable = False
        # Some resets preserve the input heartbeat for the current room.
        # Retain its read-only classification until a fresh browser report.
        self.jpeg = self.agent_jpeg = ""
        self.agent_thumb = None
        self.agent_frame_at = 0.0
        self.agent_frame_version = 0
        self.last_diff = None
        self._clear_frame_file()
        self.lines.clear()
        self._line_entries.clear()
        self._recent_self_chats.clear()
        self._sent_context = None
        self._last_watch_delivery = 0.0
        if not preserve_heartbeat:
            self.last_frame = self.last_input = 0
        self.turns.clear()
        self.signal()

    def _clear_local_preview(self) -> None:
        self._local_preview_jpeg = ""
        self._local_preview_at = 0.0

    def _queue_audio(self, wav: bytes, now: float, ms: MediaSettings) -> None:
        self._asr_queue.append(wav)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay = ms.audio_interval_sec - (now - self._last_audio_api_at)
        if self._last_audio_api_at == 0 or delay <= 0:
            self._release_audio(self.ident, ms)
        elif self._asr_timer is None:
            # Release even the final partial interval if input becomes quiet.
            self._asr_timer = loop.call_later(delay, self._release_audio, self.ident, ms)

    def _release_audio(self, ident: str, ms: MediaSettings) -> None:
        if self._asr_timer is not None:
            self._asr_timer.cancel()
            self._asr_timer = None
        if (not ident or ident != self.ident or self.status != "playing" or not self._listening_enabled(ms)
                or self.paused() or not self._listening_enabled(self.media.get())
                or not self._input_room_verified()):
            self.clear_audio()
            return
        self._last_audio_api_at = time.monotonic()
        self._asr_queue.mark_ready()
        if self._audio_api_task is None or self._audio_api_task.done():
            self._audio_api_task = asyncio.create_task(self._drain_audio(ident, ms))

    async def _drain_audio(self, ident: str, ms: MediaSettings) -> None:
        while (self.ident == ident and self._listening_enabled(ms) and not self.paused()
               and self._input_room_verified() and self._audio_api_task is asyncio.current_task()):
            clip = self._asr_queue.pop_ready()
            if clip is None:
                return
            if wav_rms(clip) < ms.audio_silence_rms:
                self.audio_api_status = "silent"
                self.signal()
                continue
            self.audio_api_status = "listening"
            await self._run_audio_api(ident, clip, ms)

    async def _run_audio_api(self, ident: str, clip: bytes, settings: MediaSettings) -> None:
        if (self.ident != ident or self.paused() or not self._input_room_verified()
                or not self._listening_enabled(settings) or self._audio_api_task is not asyncio.current_task()):
            return
        try:
            if settings.audio_mode == "local":
                status, text = await transcribe_local_audio(clip, settings)
            else:
                status, text = await transcribe_audio(clip, settings)
        except Exception:
            # A third-party transcriber may include private audio or keys in errors.
            status, text = "http_error", ""
        if (self.ident != ident or self.source == "login" or not self._listening_enabled(settings) or self.paused()
                or not self._input_room_verified()
                or self._audio_api_task is not asyncio.current_task()):
            return
        self.audio_api_status = status
        if status == "ok" and text:
            if not self.speech or self.speech[-1]["text"] != text:
                self.speech.append({"text": text, "time": time.strftime("%H:%M:%S")})
                self._speech_count += 1
                self.version += 1
                self._speech_entries.append((self.version, text))
        self.signal()

    def _record_reader_overflow(self, item):
        # The browser reports a delta with a validated, current 16 kHz WAV,
        # never a cumulative counter or a metric from the optional chat reader.
        n = item.get("audioOverflowSamples")
        if (self.source != "page" or not self.exact_room or self.status != "playing"
                or type(n) is not int or not 0 < n <= 2**53 - 1
                or type(item.get("observationEpoch")) is not int
                or item["observationEpoch"] != self._reader_observation_epoch):
            return
        canonical = _reported_room_id(item.get("resolvedRoomId"))
        if not canonical or self.room not in (canonical, item.get("resolvedShortId")):
            return
        self._reader_overflow_samples += n

    def ingest(self, item, *, from_reader: bool = False):
        if self._reader_stop_requested or self._reader_cleanup_unconfirmed:
            return
        # An invalid, missing or off-session observation can never preserve a
        # balance. A stale IPC epoch is dropped by receive() before ingest().
        self._clear_battery_balance()
        status = item.get("status")
        if status not in STATES:
            raise ValueError
        if self.source == "login":
            self._clear_local_preview()
            self.status = "login" if status not in {"error", "closed"} else status
            return
        exact_room = item.get("exactRoom") is True and status != "room_unverified"
        page = self.source == "page"
        account_changed = (page and from_reader and status == "room_unverified"
                           and item.get("roomRejection") == "account_changed")
        if account_changed:
            # Only this fixed reason crosses the Reader pipe, never an account
            # identifier. Fresh room proof does not re-authorize this account.
            self._reader_account_changed = True
            self.logged_in = False
        seen_formal = self.resolved_room
        if page and exact_room and ("resolvedRoomId" in item or self.resolved_room):
            # Once bound, keep requiring canonical proof, including across
            # re-attestation. A reassigned alias is never an old room's history.
            candidate = _reported_room_id(item.get("resolvedRoomId"))
            short_id = _reported_room_id(item.get("resolvedShortId"))
            linked = candidate == self.room or bool(short_id and short_id == self.room)
            stale_alias = bool(candidate and candidate == seen_formal and not linked)
            if not candidate or ("resolvedShortId" in item and not short_id) or stale_alias:
                if status in {"playing", "chat_only"}:
                    return  # malformed observation, not a fresh heartbeat
                exact_room = False  # never drop a terminal event
            elif not linked or (seen_formal and candidate != seen_formal):
                if status in {"playing", "chat_only"}:
                    self.ingest({"status": "room_unverified", "roomRejection": "room_mismatch"})
                    return
                exact_room = False
            else:
                self.resolved_room = candidate
        # An admitted reader status or observation supersedes the owner-only
        # preview; malformed/stale packets leave already proven state untouched.
        self._clear_local_preview()
        formal_bound = page and exact_room and self.resolved_room != seen_formal
        upgraded_preview = formal_bound and self.exact_room
        room_changed = page and (exact_room != self.exact_room or formal_bound)
        if page and not exact_room and status in {"playing", "connected", "chat_only"}:
            status = "room_unverified"
        left_live = status != self.status and status not in {"playing", "connected"}
        if left_live and status in {"offline", "login", "verify", "error", "closed", "cleanup_unknown"}:
            self.stream_end_count += 1
            self.owner_inbox.cancel_pending("stream_ended")
            if self.auth_mode == "managed_cli":
                # Revoke reads and both output permissions synchronously, then
                # stop the old process tree without cancelling an owned receipt.
                self.authorize(False)
        if room_changed and not exact_room:
            self.owner_inbox.cancel_pending("room_unverified")
        if left_live or room_changed:
            # Drop frames, pending ASR and turns before switching room trust.
            self.clear_input()
        if page:
            self.exact_room = exact_room
            # Playback from the supplemental iframe is read-only. The prior
            # main-document writer predicate is intentionally not expanded.
            self._read_only_video = bool("readOnlyVideo" in item and item["readOnlyVideo"] is not False)
            self._video_frame_unavailable = bool(
                exact_room and status == "playing" and item.get("videoFrameUnavailable") is True
            )
            if room_changed:
                self.room_verification_epoch += 1
                if not exact_room or upgraded_preview:
                    self._reader_audio_epoch += 1
                self.send_media_config()
            if exact_room:
                self._apply_page_meta(item)
            else:
                self.chat_max_length = 0
            if ((not exact_room or upgraded_preview or status != "playing" or self._read_only_video)
                    and self._has_output_state()):
                self.outputs.disable()
                self.permissions()
        self.status = status
        self.room_rejection_reason = ""
        if page and status == "room_unverified":
            reason = item.get("roomRejection") if item.get("status") == "room_unverified" else None
            if reason == "account_changed" and not account_changed:
                reason = None
            self.room_rejection_reason = (
                reason if isinstance(reason, str) and reason in ROOM_REJECTION_REASONS else "document_unverified"
            )
        if not self._input_room_verified() or status not in {"playing", "connected", "chat_only"}:
            if self.runner.task and self.runner.phase == "running" and not self._capture_ready_for_runner():
                self.runner.mark_waiting_capture()
            return
        lines = item.get("lines", [])
        if not isinstance(lines, list) or len(lines) > 40:
            raise ValueError
        now = time.monotonic()
        new = self._chat_lines(lines, now)
        frame = item.get("jpeg") if status != "chat_only" else None
        thumb = decode_thumb(item.get("thumb")) if frame else None
        wav_b64 = item.get("wav") if status != "chat_only" else None
        if self.source == "page" and (type(item.get("audioEpoch")) is not int
                                     or item["audioEpoch"] != self._reader_audio_epoch):
            # Capture from before a mute/revoke or provider change is never reused.
            wav_b64 = None
        ms = self.media.get()
        should_bump = bool(new)
        accept_image = False

        if frame:
            jpeg = _media(frame)
            self.jpeg = jpeg
            self.last_frame = now
            self.last_input = now
            if self.agent_frame_at == 0.0:
                diff = 1.0
                accept_image = True
            else:
                if thumb is not None and self.agent_thumb is not None:
                    diff = thumb_diff(thumb, self.agent_thumb)
                else:
                    diff = 1.0 if jpeg != self.agent_jpeg else 0.0
                gap = ms.image_fast_sec if diff >= ms.frame_diff_threshold else ms.image_slow_sec
                accept_image = (now - self.agent_frame_at) >= gap
            self.last_diff = round(diff, 3)
            if accept_image:
                self.agent_jpeg = jpeg
                self.agent_thumb = thumb
                self.agent_frame_at = now
                should_bump = True

        if wav_b64 and self._listening_enabled(ms) and not self.paused():
            wav_valid = _media(wav_b64, audio=True)
            self._record_reader_overflow(item)
            raw_wav = base64.b64decode(wav_valid)
            rms = wav_rms(raw_wav)
            self.audio_rms = round(rms, 4)
            self.last_audio = now
            self.last_input = now
            self.audio_chunks.append((now, raw_wav))
            cutoff = now - (min(max(ms.audio_interval_sec, 3), 10) + 4)
            while self.audio_chunks and self.audio_chunks[0][0] < cutoff:
                self.audio_chunks.popleft()
            combined = concat_wavs(
                [chunk for _, chunk in self.audio_chunks],
                max_seconds=min(max(ms.audio_interval_sec, 3), 10),
            )
            self.wav = base64.b64encode(combined).decode("ascii")
            self._queue_audio(raw_wav, now, ms)
        elif ms.audio_mode == "off" and (self.wav or self._asr_timer or self._audio_api_task):
            self.clear_audio()

        # Wallet is UI-only, not a model trigger or budget input. Accept it
        # only after the rest of this foreground-room observation validated.
        if from_reader and page and exact_room and item.get("loggedIn") is True:
            context = self._wallet_context(item)
            raw = item.get("batteryBalance")
            if context is not None:
                if "walletReadId" in item:
                    read_id = item["walletReadId"]
                    if (raw is None and type(read_id) is str
                            and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", read_id)):
                        self._wallet_sighting = (read_id, context, now + WALLET_SIGHTING_TTL)
                elif type(raw) is int and 0 <= raw < 2**31:
                    # Inline observations from earlier Readers still require
                    # the same explicit current epoch and canonical evidence.
                    self.battery_balance = raw
                    self._battery_balance_at = now
                    self._battery_balance_epoch = context[0]

        if new:
            self.lines.extend(new)
            self.last_input = now
        if should_bump:
            self.version += 1
            if new:
                self._line_entries.extend((self.version, line) for line in new)
            if accept_image:
                self.agent_frame_version = self.version
            self.signal()
        if self.runner.task and self.runner.phase == "running" and not self._capture_ready_for_runner():
            self.runner.mark_waiting_capture()

    def _disable_gifts(self):
        if self.outputs.gift:
            self.outputs.gift = False
            self.outputs.revision += 1
            self.permissions()

    def budget(self):
        try:
            return self.outputs.settings()
        except (OSError, ValueError, sqlite3.Error):
            # Keep stop/revoke and local chat available even when SQLite is locked.
            self._disable_gifts()
            return dict(budget_unavailable=True, day="", once=0, daily=0, used=0)

    def output_options(self):
        caps = self.budget()
        receipt = None
        inaccessible = bool(caps.get("budget_unavailable"))
        if self.ident and self.source != "login" and not self.pending and not inaccessible:
            try:
                row = self.outputs.next_review()
                if row is not None:
                    self._disable_gifts()
                receipt = self.outputs.offer_review(row)
            except (OSError, ValueError, sqlite3.Error):
                inaccessible = True
                caps = {**caps, "budget_unavailable": True}
                self._disable_gifts()
        return {**self.outputs.options(caps), "review_receipt": receipt, "receipt_in_flight": bool(self.pending),
                "gift_review_required": bool(self.pending or receipt or inaccessible or self.outputs.needs_review)}

    def history_scope(self) -> str:
        # A typed alias can later resolve to another room. Only the reader's
        # bound formal identifier may name reusable history.
        return scope_for(self.source, _reported_room_id(self.resolved_room), verified=self.exact_room)

    def session_status(self, settings: MediaSettings | None = None) -> dict[str, bool]:
        scope = self.history_scope()
        if not scope:
            return {"codex": False, "agy": False, "api": False}
        cli = self.runner.sessions.status(scope)
        return {
            "codex": bool(cli.get("codex")),
            "agy": bool(cli.get("agy")),
            "api": bool(self.runner.api_memory.load(scope, settings or self.media.get())),
        }

    def owner_messages_available(self) -> bool:
        return bool(
            self.owner_inbox.run and self.allowed and self.runner.task
            and self.runner.phase == "running" and self._capture_ready_for_runner()
        )

    def _owner_input_client(self, generation) -> bool:
        # A caller with the ordinary external MCP token cannot consume this
        # inbox. API work stays in its owned runner task; CLI work must carry
        # the current private bridge generation, already verified by check().
        if self.auth_mode == "managed_api":
            return (self.runner.kind == "api" and self.runner.task is asyncio.current_task()
                    and (self.source != "page" or bool(self.history_scope())))
        return bool(self.auth_mode == "managed_cli" and generation
                    and generation == self.runner.bridge_generation)

    def _owner_gift_blocker(self, outputs: dict, now: float) -> str:
        if self.source != "page":
            return "read_only"
        if not self.logged_in:
            return "login_required"
        if not self.exact_room or not self.can_write():
            return "unverified"
        if outputs.get("budget_unavailable"):
            return "budget_unavailable"
        if self.pending:
            return "receipt_pending"
        if outputs.get("gift_review_required"):
            return "previous_unknown"
        if not self.outputs.gift:
            return "gift_off"
        if is_midnight_guard():
            return "midnight_guard"
        if now - self.outputs.last_gift < 60:
            return "cooldown"
        limit = min(outputs["once"], outputs["daily"] - outputs["used"])
        if limit <= 0:
            return "budget"
        if not self.outputs.scanned:
            return "scanning"
        if not outputs["menu"]:
            unfiltered = self.outputs.effective_menu()
            if unfiltered and not any(row["unit"] <= limit for row in unfiltered):
                return "budget"
            return "no_allowed_gift"
        if not any(row["unit"] <= limit for row in outputs["menu"]):
            return "budget"
        return ""

    def snapshot(self):
        now = time.monotonic()
        if self.battery_balance is not None and (
                not self.ident or self.lock.locked() or self.source != "page"
                or self._reader_stop_requested or self._reader_cleanup_unconfirmed
                or self._battery_balance_epoch != self._reader_observation_epoch
                or now - self._battery_balance_at > WALLET_SAMPLE_TTL):
            self._clear_battery_balance()
        outputs = self.output_options()
        receipt = self.owner_inbox.receipt(now)
        receipt["available"] = self.owner_messages_available()
        if self.owner_inbox.run:
            receipt["gift_blocker"] = self._owner_gift_blocker(outputs, now)
        trusted_input = self._input_room_verified()
        if now - self._local_preview_at > LOCAL_PREVIEW_TTL:
            self._clear_local_preview()
        local_preview = self._local_preview_jpeg if (
            self.source == "page" and self.status == "room_unverified" and not self.paused()
        ) else ""
        age = round(now - self.last_input) if trusted_input and self.last_input else None
        ms = self.media.get()
        audio_fresh = bool(
            trusted_input and ms.audio_mode != "off"
            and self.wav
            and now - self.last_audio <= max(ms.audio_interval_sec + 12, 18)
        )
        rejection = ""
        if self.source == "page":
            if self._reader_account_changed:
                rejection = "account_changed"
            elif self.status == "room_unverified":
                rejection = self.room_rejection_reason
        return dict(id=self.ident, source=self.source, room=self.room, status=self.status,
                    resolved_room=self.resolved_room if self.exact_room else "",
                    room_rejection_reason=rejection,
                    exact_room=self.exact_room, logged_in=self.logged_in, chat_max_length=self.chat_max_length,
                    battery_balance=self.battery_balance if (self.source == "page" and self.exact_room
                        and self.logged_in and not self.paused() and self.status in {"playing", "chat_only"}) else None,
                    writer_ready=self.writer_ready, writer_status=self.writer_status,
                    outputs=outputs, owner_message=receipt,
                    delivery_room_epoch=self.room_verification_epoch,
                    ready=self.ready(), can_write=self.can_write(),
                    runner=self.runner.snapshot(capture_ready=self._capture_ready_for_runner()),
                    sessions=self.session_status(ms), media=self.media.public_dict(ms),
                    capture_epoch=self.capture_epoch if self.source == "share" else "",
                    share_has_audio=self.share_has_audio if self.source == "share" else False,
                    auth_mode=self.auth_mode, external=self.auth_mode == "external" and bool(self.client),
                    allowed=self.allowed, version=self.version, age=age,
                    jpeg=self.jpeg if trusted_input and now - self.last_frame <= 12 else "",
                    local_preview_jpeg=local_preview,
                    video_frame_unavailable=self._video_frame_unavailable if self.source == "page" else False,
                    read_only_video=self._read_only_video if self.source == "page" else False,
                    audio=audio_fresh, audio_mode=ms.audio_mode, cloud_audio_allowed=self.cloud_audio_allowed,
                    audio_api_status=self.audio_api_status, audio_rms=self.audio_rms,
                    audio_dropped_ms=((self._asr_queue.dropped_bytes + self._reader_overflow_samples * 2)
                                      * 1000 // PCM_BYTES_PER_SECOND),
                    last_diff=self.last_diff if trusted_input else None,
                    speech=list(self.speech) if trusted_input else [],
                    agent_age=round(now - self.last_read) if self.last_read else None,
                    lines=list(self.lines) if trusted_input else [], replies=list(self.replies))

    def stats_snapshot(self):
        # Keep today's balance live even while reviewing a previous room.
        budget = self.budget()
        stats = self._session_stats() if self.started_at or not self.last_stats else self.last_stats
        return {**stats, "outputs": {**stats["outputs"], **budget}}

    def _session_stats(self):
        now = time.monotonic()
        counts = self._older_replies + Counter(r["delivery"] for r in self.replies)
        statuses = ("submitted", "local", "limited", "blocked", "unknown", "pending")
        return dict(
            active=bool(self.started_at), room=self.room, source=self.source, status=self.status,
            duration_sec=int(now - self.started_at) if self.started_at else 0,
            version=self.version, last_diff=self.last_diff, line_count=len(self.lines),
            speech_count=max(self._speech_count, len(self.speech)),
            reply_counts={"total": counts.total(), **{key: counts[key] for key in statuses}},
            replies=list(self.replies), session_batteries=self._session_batteries,
            outputs=dict(chat=self.outputs.chat, gift=self.outputs.gift,
                         gift_history=list(self.outputs.gift_history), whitelist=list(self.outputs.whitelist)),
            runner=self.runner.snapshot(capture_ready=self._capture_ready_for_runner()),
            agent_age=round(now - self.last_read) if self.last_read else None,
        )

    def finish_stats(self):
        if self.started_at:
            self.last_stats = dict(self._session_stats(), active=False, status="ended")
            self.started_at = 0.0

    def mcp_info(self):
        runtime = self.root / ".runtime"
        ready = False
        try:
            assert_private_state_path(runtime, directory=True)
            ready = (runtime / "watch-bridge.json").is_file()
        except (OSError, ValueError):
            pass
        runner = bool(self.runner.task)
        return dict(
            server_name="live_companion", python_path=Path(sys.executable).as_posix(),
            bridge_path=(self.root / ".deployment/watch-mcp.py").absolute().as_posix(),
            tools=["watch_live", "reply_to_live", "gift_to_live"],
            bridge_ready=ready, source=self.source, status=self.status,
            watch_active=bool(self.ident and self.source != "login" and self.started_at),
            watch_id=self.ident, watch_ready=self.ready(), allowed=self.allowed,
            auth_mode=self.auth_mode, external_connected=self.auth_mode == "external" and bool(self.client),
            runner_active=runner, runner_kind=self.runner.kind if runner else "",
            agent_age=round(time.monotonic() - self.last_read) if self.last_read else None,
        )

    async def start(self, data: dict, *, admission_epoch: int | None = None):
        source = data.get("source")
        if not isinstance(source, str) or source not in INPUTS:
            raise ValueError
        allow_cloud_audio = data.get("allow_cloud_audio", False)
        if type(allow_cloud_audio) is not bool or (source == "login" and allow_cloud_audio):
            raise ValueError
        if source == "page":
            room = room_number(data.get("room"))
        elif source == "share":
            raw_room = data.get("room")
            if raw_room is None:
                room = ""
            elif isinstance(raw_room, str):
                room = room_number(raw_room) if raw_room.strip() else ""
            else:
                raise ValueError
        else:
            room = ""
        if source == "share":
            raw_has_audio = data.get("has_audio", False)
            if type(raw_has_audio) is not bool:
                raise ValueError
            share_has_audio = raw_has_audio
        elif "has_audio" in data:
            raise ValueError
        else:
            share_has_audio = False
        note = data.get("note") or ""
        if note:
            note = _text(note, 300)
        async with self.lock:
            if admission_epoch is not None and admission_epoch != self.start_admission_epoch:
                raise WatchStartSuperseded
            if (self._reader_cleanup_unconfirmed or self.status == "cleanup_unknown"
                    or self.writer_status == "cleanup_unknown"):
                raise WatchCleanupUnconfirmed
            if self.ident or self.paused() or self.runner.task or self.task or self.process:
                raise RuntimeError
            self._reader_stop_requested = False
            self.runner = Companion(self.root)
            self.owner_inbox = OwnerInbox()
            self.source, self.room, self.resolved_room, self.note = source, room, "", note
            self.share_has_audio = share_has_audio
            self.ident = secrets.token_urlsafe(18)
            self._reader_observation_epoch = 0
            self.renew_capture_epoch()
            self.waiting_for_share_frame = False
            self.waiting_for_page_input = False
            self._fresh_managed_after_revoke = False
            self.started_at = time.monotonic() if source != "login" else 0.0
            self._older_replies.clear()
            self._speech_count = self._session_batteries = 0
            self.version = self.last_reply = 0
            self.replies.clear()
            self.outputs.reset()
            self.exact_room = False
            self.logged_in = True
            self._reader_account_changed = False
            self._clear_battery_balance()
            self.chat_max_length = 0
            self.writer_ready = False
            self.writer_status = "opening" if (source == "share" and room) else ""
            self._read_only_video = False
            self.clear_input()
            self.authorize(False)
            # Local preview may use local ASR. Remote transcription has a
            # separate fail-closed gate which also survives settings changes.
            self._audio_revoked = source == "login"
            self._preview_cloud_audio = allow_cloud_audio
            self.last_ui = time.monotonic()
            self.status = "opening"
            self.room_rejection_reason = ""
            if source != "share" or room:
                self.task = asyncio.create_task(self._worker())
            return self.ident

    def _command(self):
        node = _resolve_node_exe(self.root)
        if not node:
            raise FileNotFoundError
        profile = self.root / ".runtime/edge-watch"
        if profile.exists():
            assert_private_state_path(profile, directory=True)
        args = [node, str(self.root / ".deployment/reader/reader.mjs"),
                str(profile), self.room or "login"]
        if self.source == "share":
            args.append("writer")
        return args

    @staticmethod
    def _close_reader_stdin(proc) -> None:
        if proc is not None:
            with suppress(OSError, RuntimeError):
                proc.stdin.close()

    async def _worker(self):
        proc = None
        writer = self.source == "share"
        spawning = False
        eof = confirmed_close = rejected_close = False
        steady = {"opening", "ready", "playing", "chat_only", "waiting"}
        try:
            env = {k: v for k, v in os.environ.items() if k.upper() in {
                "SYSTEMROOT", "WINDIR", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP",
                "TMP", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "SYSTEMDRIVE",
                "PATH", "COMSPEC", "HOMEDRIVE", "HOMEPATH", "USERNAME", "USERDOMAIN",
            }}
            args = self._command()
            spawning = True
            try:
                proc = await asyncio.create_subprocess_exec(
                    *args, env=env, cwd=self.root, stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                    creationflags=0x08000000 if os.name == "nt" else 0, limit=2_000_000,
                )
            except Exception:
                spawning = False  # spawn failed without yielding an owned process
                raise
            spawning = False
            self.process = proc
            if self._reader_stop_requested:
                self._close_reader_stdin(proc)
            else:
                self.send_media_config()
            while raw := await proc.stdout.readline():
                item = json.loads(raw)
                if not isinstance(item, dict):
                    raise ValueError
                # Observe closure in the pipe of this exact process, including
                # while stopping. Shared-view writer and primary reader have
                # different control formats and cannot confirm one another.
                if writer and item.get("writer") is True:
                    status = item.get("writerStatus")
                    if status == "closed" and item.get("writerReady") is False and item.get("exactRoom") is False:
                        confirmed_close = True
                    elif status == "cleanup_unknown" or (confirmed_close and status in steady):
                        rejected_close = True
                elif not writer and "writer" not in item:
                    status = item.get("status")
                    if status == "closed":
                        confirmed_close = True
                    elif status == "cleanup_unknown" or (confirmed_close and status in steady):
                        rejected_close = True
                if rejected_close and not self._reader_cleanup_unconfirmed:
                    self._reader_cleanup_unconfirmed = True
                    self.authorize(False)
                self.receive(item)
            eof = True
            await asyncio.wait_for(proc.wait(), _READER_EXIT_SEC)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, AttributeError):
            pass
        finally:
            self._clear_battery_balance()
            if proc is not None and proc.returncode is None:
                self._close_reader_stdin(proc)
                try:
                    await asyncio.wait_for(proc.wait(), _READER_EXIT_SEC)
                except (TimeoutError, OSError, RuntimeError):
                    with suppress(OSError, RuntimeError):
                        proc.kill()
                    with suppress(TimeoutError, OSError, RuntimeError):
                        await asyncio.wait_for(proc.wait(), 2)
            reaped = proc is not None and proc.returncode is not None
            proven = eof and confirmed_close and not rejected_close and reaped
            if spawning or (proc is not None and not proven):
                self._reader_cleanup_unconfirmed = True
            if proc is None or reaped:
                self.process = None
            result = ("cleanup_unknown" if self._reader_cleanup_unconfirmed
                      else "closed" if proven and proc.returncode == 0 else "error")
            for waiter in self.pending.values():
                if not waiter.done():
                    waiter.set_result("unknown")
            if writer:
                self.writer_ready = False
                self.exact_room = False
                self.writer_status = result
                self._drop_auxiliary_chat()
                self.outputs.disable()
                self.permissions()
            if not writer or self._reader_stop_requested or self._reader_cleanup_unconfirmed:
                self.exact_room = False
                self.authorize(False)
                await self._delivery_done.wait()
                self.finish_stats()
                self.clear_input()
                if not self._reader_stop_requested or self._reader_cleanup_unconfirmed:
                    self.status = result
                self.signal()

    def safely_stopped(self) -> bool:
        return (
            self.status == "idle" and not self.ident and not self.client and not self.allowed
            and not self._reader_cleanup_unconfirmed
            and not self.outputs.chat and not self.outputs.gift
            and self.task is None and self.process is None
            and self.runner.task is None and self.runner.process is None
            and self._audio_revoked and not self._unfinished_audio_tasks() and self._asr_timer is None
            and not self.pending and self._delivery_done.is_set()
        )

    async def stop(self, ident=None) -> bool:
        """Return whether the stop matched; safely_stopped() confirms completion."""
        async with self.lock:
            if ident is not None and ident != self.ident:
                return False
            if ident is None:
                # Even an already idle emergency stop fences start requests
                # whose headers were admitted before it but body was delayed.
                self.start_admission_epoch += 1
            if self.safely_stopped():
                return True
            if not self._reader_stop_requested and (
                self.status == "cleanup_unknown" or self.writer_status == "cleanup_unknown"
            ):
                self._reader_cleanup_unconfirmed = True
            self._reader_stop_requested = True
            self.exact_room = False
            self.authorize(False)
            self.capture_epoch = ""
            self.status = "stopping"
            self._clear_battery_balance()
            # Wait for an owned platform receipt before closing the reader's
            # command pipe; after revoke no new command can enter.
            await self._delivery_done.wait()
            self.finish_stats()
            self.clear_input()
            self._close_reader_stdin(self.process)
            workers = {task for task in (self.task, self.runner.task) if task is not None}
            tasks = workers | self._unfinished_audio_tasks()
            if tasks:
                done, pending = await asyncio.wait(tasks, timeout=_STOP_CONFIRM_SEC)
                # Audio is deliberately cancelled. Unlike a Reader/runner
                # cancellation, completed ASR cancellation is proof of drainage.
                if any(task.cancelled() or task.exception() is not None for task in done & workers):
                    self._reader_cleanup_unconfirmed = True
                if pending:
                    # Keep the original task and process for a possible late
                    # closure confirmation. Don't let a retry prove an empty stop.
                    self.status = "cleanup_unknown"
                    self.signal()
                    return True
            self.task = None
            self.clear_input()
            if self._unfinished_audio_tasks():
                self.status = "cleanup_unknown"
                self.signal()
                return True
            if self._reader_cleanup_unconfirmed or self.process is not None or self.runner.process is not None:
                self._reader_cleanup_unconfirmed = True
                self.status = "cleanup_unknown"
                self.signal()
                return True
            self.ident = self.source = self.room = self.resolved_room = self.note = ""
            self.room_rejection_reason = ""
            self.writer_status = ""
            self.status = "idle"
            self.signal()
            return True

    def check(self, client, generation=None):
        now = time.monotonic()
        if (not self.allowed or self.paused() or not self.ident or self.source == "login"
                or (self.source == "page" and not _reported_room_id(self.resolved_room))):
            raise PermissionError
        # Check the operator's grant *before* touching the read lease, even
        # for the first reader or after a lease expires. HTTP always runs in
        # a different task from the in-process API companion.
        if self.auth_mode == "managed_api":
            if (generation is not None or self.runner.kind != "api" or self.runner.task is None
                    or self.runner.task is not asyncio.current_task()):
                raise PermissionError
        elif self.auth_mode == "managed_cli":
            if (self.runner._cli_stream_end_count != self.stream_end_count
                    or not isinstance(generation, str) or not generation or not generation.isascii()
                    or not secrets.compare_digest(self.runner.bridge_generation, generation)):
                raise PermissionError
        elif self.auth_mode != "external" or generation is not None or self.runner.task is not None:
            raise PermissionError
        if client == self.client and generation != self._lease_generation:
            raise PermissionError
        if client != self.client:
            # Only a new launcher-proven process can succeed a previous managed
            # bridge immediately. External clients and sibling bridges inside
            # the same CLI process still obey the normal 90-second lease.
            successor = (generation is not None and self._lease_generation is not None
                         and generation != self._lease_generation)
            if self.client and now - self.last_read < _BRIDGE_LEASE_SEC and not successor:
                raise PermissionError
            self.client = client
            self._lease_generation = generation
            self._sent_context = None
            self._last_watch_delivery = 0.0
            self.turns.clear()
        self.last_read = now

    def _agent_delta(
        self, after: int, now: float, ms: MediaSettings
    ) -> tuple[bool, list[str], list[str], bool, bool]:
        if (not self._input_room_verified() or not self.last_input
                or (self.source == "page" and not self.history_scope())
                or now - self.last_input > 30 or self.share_expired(now)):
            return (False, [], [], False, False)
        has_audio = bool(
            ms.audio_mode != "off"
            and self.wav
            and now - self.last_audio <= max(ms.audio_interval_sec + 12, 18)
        )
        vision_enabled = not (self.auth_mode == "managed_api" and not ms.llm_api_vision)
        include_image = bool(
            vision_enabled
            and self.agent_jpeg
            and (after == 0 or self.agent_frame_version > after)
            and (
                now - self.agent_frame_at <= max(ms.image_slow_sec + 15, 45)
                or now - self.last_frame <= 12
            )
        )
        if after == 0:
            lines = list(self.lines)[-16:]
            speech = [row["text"] for row in list(self.speech)[-8:]]
            has_delta = bool(lines or speech or include_image)
        else:
            if self.version <= after:
                return (False, [], [], False, has_audio)
            lines = [text for ver, text in self._line_entries if ver > after][-16:]
            speech = [text for ver, text in self._speech_entries if ver > after][-8:]
            has_delta = bool(lines or speech or include_image)
        return (has_delta, lines, speech, include_image, has_audio)

    def block_owner_quote(self, turn: str) -> None:
        # One contaminated decision must not publish or leave a handle that
        # can be used by another action from that decision.
        self.turns.pop(turn, None)
        self.owner_inbox.mark_blocked_echo()

    async def agent(self, data):
        client = _text(data.get("client"), 64)
        action = data.get("action")
        if action not in ("watch", "reply", "gift"):
            raise ValueError
        generation = data.get("managed_run")
        if "managed_run" in data and generation is None:
            raise PermissionError
        self.check(client, generation)
        now = time.monotonic()
        d = self.outputs
        if action in {"reply", "gift"}:
            if not self._input_room_verified():
                raise RuntimeError
            handle = _text(data.get("turn"), 64)
            turn = self.turns.get(handle)
            if not turn or now - turn[1] > 90:
                raise RuntimeError
            if action == "reply":
                if turn[0] <= self.last_reply:
                    raise RuntimeError
                text = _text(data.get("text"), LOCAL_CHAT_MAX_LIMIT)
                if self.owner_inbox.echo_matches(text, now):
                    self.block_owner_quote(handle)
                    raise ValueError
                self.last_reply = turn[0]
                ident = self.ident
                row = {"text": text, "time": time.strftime("%H:%M:%S"),
                       "version": turn[0], "delivery": "local"}
                if len(self.replies) == self.replies.maxlen:
                    self._older_replies[self.replies[0]["delivery"]] += 1
                self.replies.append(row)
                if not d.chat:
                    return {"saved": True, "sent": False}
                row["delivery"] = "pending"
                try:
                    cooldown = self.media.get().reply_cooldown_sec
                    max_len = min(40, self.chat_max_length) if self.chat_max_length > 0 else 40
                    result = (await self.submit("chat", text=text) if d.allow_text(text, cooldown_sec=cooldown, max_len=max_len)
                              else "limited")
                except asyncio.CancelledError:
                    # submit may have handed the command to the reader before cancellation.
                    row["delivery"] = "unknown"
                    if self.ident == ident and self.allowed:
                        self._recent_self_chats.append((time.monotonic(), text))
                    raise
                if result in {"submitted", "unknown"} and self.ident == ident and self.allowed:
                    self._recent_self_chats.append((time.monotonic(), text))
                row["delivery"] = result
                return {"saved": True, "delivery": result}
            if not self.can_write() or turn[0] <= d.last_gift_version or now - turn[1] > 45:
                raise RuntimeError
            if d.needs_review or self.pending:
                raise BudgetLimitError("gift_review_required")
            if not d.gift:
                raise BudgetLimitError("gift_off")
            if now - d.last_gift < 60:
                raise BudgetLimitError("cooldown")
            name, unit, quantity = _text(data.get("name"), 32), data.get("unit"), data.get("quantity")
            validate_gift_params(name, unit, quantity)
            if not any(i.get("name") == name and i.get("unit") == unit for i in turn[2]):
                raise BudgetLimitError("gift_unavailable")
            try:
                needs_review = d.next_review() is not None
            except (OSError, ValueError, sqlite3.Error):
                self._disable_gifts()
                raise BudgetStorageError from None
            if needs_review:
                self._disable_gifts()
                raise BudgetLimitError("gift_review_required")
            try:
                ticket = d.reserve(name, unit, quantity)
            except (BudgetParamError, BudgetLimitError):
                raise
            except (OSError, ValueError, sqlite3.Error):
                self._disable_gifts()
                raise BudgetStorageError from None
            d.last_gift_version = turn[0]
            d.last_gift = now
            result = "unknown"
            try:
                result = await self.submit("gift", name=name, unit=unit, quantity=quantity)
            finally:
                try:
                    d.settle(ticket, result)
                except (OSError, ValueError, sqlite3.Error):
                    # The durable pending reservation still counts towards both caps.
                    result = "unknown"
                d.record_gift(name, unit, quantity, result, ticket=ticket)
                if result != "blocked":
                    self._session_batteries += unit * quantity
                d.notice = f"{name} × {quantity} · {unit * quantity} 电池 · " + {
                    "blocked": "未点击，额度已释放", "submitted": "已点击，已占用额度，请以平台为准",
                    "unknown": "结果未知，保留额度并停用送礼",
                }[result]
                if result == "unknown":
                    # record_gift fenced this receipt with a new revision;
                    # publish it even when the owner already turned gifts off.
                    d.gift = False
                    self.permissions()
            return {"delivery": result}
        ms = self.media.get()
        after = data.get("after", 0)
        if "wait" in data and "wait_seconds" in data and data["wait"] != data["wait_seconds"]:
            raise ValueError
        delay = data["wait"] if "wait" in data else data.get("wait_seconds", 0)
        if (type(after) is not int or type(delay) is not int or after < 0 or not 0 <= delay <= 25):
            raise ValueError
        ident = self.ident
        if delay:
            deadline = time.monotonic() + delay
            if after > 0 and delay >= 10 and self._last_watch_delivery > 0:
                pace = max(5.0, min(float(ms.reply_cooldown_sec), 10.0))
                earliest = min(deadline, self._last_watch_delivery + pace)
            else:
                earliest = 0.0
            while True:
                if (
                    self.ident != ident
                    or self.client != client
                    or not self.allowed
                    or self.paused()
                ):
                    raise PermissionError
                if self.status not in {"playing", "connected", "chat_only"}:
                    break
                now_loop = time.monotonic()
                if (self._owner_input_client(generation) and self.ready()
                        and self.owner_inbox.pending(now_loop)):
                    break
                has_delta, *_ = self._agent_delta(after, now_loop, self.media.get())
                if has_delta and now_loop >= earliest:
                    break
                remaining = deadline - now_loop
                if remaining <= 0:
                    break
                wait_for = min(remaining, earliest - now_loop) if (has_delta and now_loop < earliest) else remaining
                waiter = self.changed.wait()
                try:
                    await asyncio.wait_for(waiter, wait_for)
                except TimeoutError:
                    if has_delta and time.monotonic() >= earliest:
                        break
                    if time.monotonic() >= deadline:
                        break
        if self.ident != ident or self.client != client:
            raise PermissionError
        self.check(client, generation)
        now = time.monotonic()
        ms = self.media.get()
        result = dict(status=self.status, version=self.version, source=self.source,
                      updated=False, untrusted_data=True)
        has_delta, lines, speech, include_image, has_audio = self._agent_delta(after, now, ms)
        owner_message = None
        if self._owner_input_client(generation) and self.ready():
            owner_message = self.owner_inbox.take(now, api=self.auth_mode == "managed_api")
        if owner_message is not None:
            self.version += 1
            result["version"] = self.version
            result["owner_message"] = {"text": owner_message.text}
            if self.auth_mode == "managed_api":
                result["owner_message"]["id"] = owner_message.ident
        if not has_delta and owner_message is None:
            return result
        frame_path = ""
        jpeg_out = ""
        if include_image:
            if self.auth_mode == "managed_cli" and self.runner.kind == "agy":
                frame_path = self._write_frame_file(self.agent_jpeg)
                # Never fall back to a less restricted transport on ACL failure.
            elif self.auth_mode == "managed_api" and not ms.llm_api_vision:
                jpeg_out = ""
            else:
                jpeg_out = self.agent_jpeg
        result.update(updated=True, lines=lines,
                      jpeg=jpeg_out,
                      audio_mode=ms.audio_mode,
                      reply_cooldown_sec=ms.reply_cooldown_sec,
                      has_audio=has_audio)
        if frame_path:
            result["frame_path"] = frame_path
        if after == 0 or self._sent_context != (client, self.persona, self.note):
            result["persona"] = self.persona
            result["note"] = self.note
            self._sent_context = (client, dict(self.persona), self.note)
        if speech:
            result["speech"] = speech
        self._last_watch_delivery = now
        # Reading a frame does not need the ledger or gift history unless tipping is on.
        caps = self.budget() if d.gift else None
        once_cap = caps["once"] if (caps and not caps.get("budget_unavailable")) else None
        menu = d.effective_menu(once_cap) if (d.gift and once_cap is not None) else []
        result["auto_chat"] = d.chat
        result["auto_gift"] = d.gift
        result["available_gifts"] = menu
        result["max_batteries"] = 0
        if caps and d.gift:
            result["max_batteries"] = max(0, min(caps["once"], caps["daily"] - caps["used"]))
        if self.chat_max_length > 0:
            result["chat_max_length"] = self.chat_max_length
        if self.version > self.last_reply or (d.gift and self.version > d.last_gift_version):
            turn = secrets.token_urlsafe(16)
            self.turns[turn] = (self.version, now, menu)
            while len(self.turns) > 16:
                self.turns.pop(next(iter(self.turns)))
            result["turn"] = turn
        self.runner.record_bridge_read(self, generation)
        return result


class Desktop:
    def __init__(self, root: Path, port: int):
        self.root = root
        self.port = port
        self.agent = secrets.token_urlsafe(36)
        self.ticket = ""
        self.deadline = 0.0
        self.watch = Watch(root)

    def issue(self):
        self.ticket = secrets.token_urlsafe(32)
        self.deadline = time.monotonic() + 60
        return f"http://127.0.0.1:{self.port}/ui/#open={self.ticket}"

    def mount(self, app: FastAPI, owner: str, console):
        watch = self.watch
        watch.paused = lambda: console.paused

        @app.post("/ui/unlock")
        async def unlock(request: Request):
            data = await _json_body(request, maximum=256)
            ticket = data.get("ticket")
            if (not self.ticket or type(ticket) is not str or not ticket.isascii()
                    or not secrets.compare_digest(ticket, self.ticket)
                    or time.monotonic() > self.deadline):
                return _error(401, "expired")
            self.ticket = ""
            return _bounded_json({"token": owner})

        @app.get("/ui/desktop")
        async def desktop():
            return _bounded_json({"desktop": True})

        @app.get("/v1/watch/state")
        async def state():
            watch.last_ui = time.monotonic()
            return _bounded_json(watch.snapshot(), maximum=700000)

        def reject_watch_secrets(text: str, settings: MediaSettings) -> None:
            console._reject_secrets(text)
            checked_output(text, settings)

        @app.get("/v1/watch/media")
        async def get_media():
            return _bounded_json(watch.media.public_dict())

        def project_preset(item: dict) -> dict:
            return {**item, "persona_version": watch.persona_version("preset", item)}

        @app.post("/v1/watch/sandbox/chat")
        async def sandbox_chat(request: Request):
            data = await _json_body(request, maximum=32768)
            try:
                turn = SandboxTurn.model_validate(data)
                settings = watch.media.get()
                if not secrets.compare_digest(turn.llm_config_version, watch.media.llm_config_version(settings)):
                    return _error(409, "llm_config_changed")
                persona = turn.resolve(lambda: console.persona(owner), watch.personas.list)
                if turn.persona_source in ("active", "preset"):
                    if turn.persona_version is None:
                        return _error(400, "invalid_sandbox_request")
                    if not secrets.compare_digest(
                        turn.persona_version, watch.persona_version(turn.persona_source, persona)
                    ):
                        return _error(409, "persona_changed")
                elif turn.persona_version is not None:
                    return _error(400, "invalid_sandbox_request")
                for text in turn.secret_texts(persona):
                    reject_watch_secrets(text, settings)
            except ValueError:
                return _error(400, "invalid_sandbox_request")
            except LookupError:
                return _error(404, "preset_not_found")
            # Bind the trial to the exact snapshot just checked, even if
            # another operator tab saves media settings before this await runs.
            result = await _while_connected(request, run_sandbox_turn(turn, persona, settings))
            return _bounded_json(result)

        @app.get("/v1/watch/stats")
        async def stats():
            return _bounded_json(watch.stats_snapshot(), maximum=131072)

        @app.get("/v1/watch/mcp-info")
        async def mcp_info():
            return _bounded_json(watch.mcp_info())

        @app.post("/v1/watch/mcp-sync")
        async def mcp_sync(request: Request):
            await _json_body(request, empty=True)
            files = sync_workspace_mcp_configs(self.root)
            if not files:
                return _error(500, "mcp_sync_failed")
            return _bounded_json({"synced": True, "files": files})

        @app.post("/v1/watch/media")
        async def update_media(request: Request):
            data = await _json_body(request, maximum=4096)
            previous = watch.media.get()
            try:
                updated = watch.media.update(data)
            except KeyDestinationChanged as exc:
                return _error(409, f"{exc.args[0]}_origin_changed")
            except OSError:
                return _error(503, "media_storage_unavailable")
            except ValueError:
                return _error(400, "invalid_media_settings")
            kind = watch.runner.kind
            api_changed = not same_llm_settings(previous, updated)
            active_cli_changed = (
                (kind == "codex" and (updated.codex_model, updated.codex_effort)
                 != (previous.codex_model, previous.codex_effort))
                or (kind == "agy" and (updated.agy_model, updated.agy_effort)
                    != (previous.agy_model, previous.agy_effort))
            )
            api_inputs_lost = (
                watch.auth_mode == "managed_api"
                and api_input_unavailable(watch.source, watch.room, updated, has_audio=watch.share_has_audio)
            )
            if watch.runner.task and (active_cli_changed or (kind == "api" and api_changed) or api_inputs_lost):
                # Stop the old client before using the replacement profile, or
                # if a text-only shared view has no supported input remaining.
                # Already delivered actions cannot be recalled.
                watch.owner_inbox.cancel_pending("settings_changed")
                watch.authorize(False)
                if api_inputs_lost:
                    watch.runner.detail = API_INPUT_UNAVAILABLE_HINT
            audio_changed = any(
                getattr(updated, key) != getattr(previous, key)
                for key in vars(updated) if key.startswith(("audio_", "local_asr_"))
            )
            share_cli_changed = watch.source == "share" and (
                (updated.codex_model, updated.codex_effort, updated.agy_model, updated.agy_effort)
                != (previous.codex_model, previous.codex_effort, previous.agy_model, previous.agy_effort)
            )
            model_changed = api_changed or active_cli_changed or share_cli_changed
            menu_scan = None
            if watch.ident and (model_changed or audio_changed):
                watch.owner_inbox.cancel_pending("settings_changed")
                # Invalidate packets sampled before this settings cutover, even
                # if the browser sends them later with the unchanged watch ID.
                watch.renew_capture_epoch()
                menu_scan = watch.advance_observation_epoch()
            if watch.ident and model_changed:
                if watch.source == "share":
                    watch.waiting_for_share_frame = True
                # The next provider must not inherit the live ring buffers either.
                # Keep the heartbeat so this does not end a still-active capture.
                watch.clear_input(preserve_heartbeat=True)
            if updated.audio_mode == "off" or audio_changed or model_changed:
                watch._reader_audio_epoch += 1
                watch.clear_audio()
                watch.signal()
            watch.send_media_config()
            if menu_scan is not None:
                # Reader handles the new media epoch first, then scans under
                # the new revision. Preserve authorizations and live receipts.
                watch.permissions(scan=menu_scan)
            return _bounded_json(watch.media.public_dict(updated))

        @app.post("/v1/watch/media/test")
        async def test_media(request: Request):
            await _json_body(request, empty=True)
            ms = watch.media.get()
            if ms.audio_mode == "local":
                status, text = await transcribe_local_audio(make_test_wav(), ms)
            else:
                status, text = await transcribe_audio(make_test_wav(), ms)
            return _bounded_json({"ok": status in {"ok", "empty"}, "status": status, "sample": text})

        @app.post("/v1/watch/llm/test")
        async def test_llm(request: Request):
            await _json_body(request, empty=True)
            ms = watch.media.get()
            status, sample = await test_llm_api(ms)
            return _bounded_json({"ok": status == "ok", "status": status, "sample": sample})

        # Operator-authenticated, on demand and independent of live authorization.
        # A local reader or CLI agent token cannot call these controls.
        pending_catalogs: set[str] = set()

        @app.post("/v1/watch/model-catalog/{source}")
        async def model_catalog(request: Request, source: str):
            if source not in {"api", "codex", "agy"}:
                return _error(404, "not_found")
            data = await _json_body(request, empty=source != "api", maximum=2048)
            if source in pending_catalogs:
                return _bounded_json(catalog_result("busy"))
            pending_catalogs.add(source)
            try:
                if source == "api":
                    saved = watch.media.get()
                    output = await _while_connected(request, api_catalog(saved, data))
                    current = watch.media.get()
                    if any(getattr(saved, key) != getattr(current, key) for key in
                           ("llm_api_provider", "llm_api_base_url", "llm_api_key", "allow_proxy_fake_ip")):
                        output = catalog_result("config_incomplete")
                else:
                    output = await _while_connected(request, cli_catalog(source, cwd=self.root))
                return _bounded_json(output, maximum=262144)
            finally:
                pending_catalogs.discard(source)

        @app.get("/v1/watch/cli-models")
        async def cli_models():
            agy_models, detected = await discover_agy_models()
            return _bounded_json({
                "codex": list(CODEX_MODEL_PRESETS),
                "agy": agy_models,
                "agy_detected": detected,
            })

        @app.get("/v1/watch/personas")
        async def list_custom_personas():
            return _bounded_json({"presets": [project_preset(p) for p in watch.personas.list()]}, maximum=262144)

        @app.post("/v1/watch/personas")
        async def save_custom_persona(request: Request):
            data = await _json_body(request, maximum=16384)
            if not isinstance(data, dict) or not set(data) <= {"id", "label", "name", "instructions"}:
                return _error(400, "invalid_persona_preset")
            try:
                settings = watch.media.get()
                for field in ("label", "name", "instructions"):
                    value = data.get(field)
                    if isinstance(value, str):
                        reject_watch_secrets(value, settings)
                saved = watch.personas.save(
                    preset_id=data.get("id") or "",
                    label=data.get("label") or "",
                    name=data.get("name"),
                    instructions=data.get("instructions"),
                )
            except ValueError:
                return _error(400, "invalid_persona_preset")
            except RuntimeError:
                return _error(409, "persona_preset_limit")
            except OSError:
                return _error(503, "persona_storage_unavailable")
            return _bounded_json(
                {"preset": project_preset(saved), "presets": [project_preset(p) for p in watch.personas.list()]},
                maximum=262144,
            )

        @app.delete("/v1/watch/personas/{preset_id}")
        async def delete_custom_persona(preset_id: str):
            try:
                deleted = watch.personas.delete(preset_id)
            except ValueError:
                return _error(400, "invalid_persona_preset")
            except OSError:
                return _error(503, "persona_storage_unavailable")
            return _bounded_json(
                {"deleted": deleted, "presets": [project_preset(p) for p in watch.personas.list()]},
                maximum=262144,
            )

        @app.post("/v1/watch/start")
        async def start(request: Request):
            admission_epoch = watch.start_admission_epoch
            try:
                ident = await watch.start(await _json_body(request), admission_epoch=admission_epoch)
                if watch.source == "share":
                    return _bounded_json({"id": ident, "capture_epoch": watch.capture_epoch})
                return _bounded_json({"id": ident})
            except ValueError:
                return _error(400, "invalid_watch_start")
            except WatchStartSuperseded:
                return _error(409, "stale_start")
            except WatchCleanupUnconfirmed:
                return _error(503, "stop_unconfirmed")
            except RuntimeError:
                return _error(409, "busy_or_paused")

        @app.post("/v1/watch/stop")
        async def stop(request: Request):
            data = await _json_body(request)
            if not await watch.stop(_text(data.get("id"), 64)):
                return _error(409, "stale")
            if not watch.safely_stopped():
                return _error(503, "stop_unconfirmed")
            return _bounded_json({"stopped": True})

        @app.post("/v1/watch/emergency-stop")
        async def emergency_stop(request: Request):
            await _json_body(request, empty=True)
            # stop(None) unconditionally revokes both permissions under the
            # lifecycle lock before draining pending receipts and workers.
            if not await watch.stop() or not watch.safely_stopped():
                return _error(503, "stop_unconfirmed")
            return _bounded_json({"stopped": True})

        def grant(*, mode):
            persona = console.persona(owner)
            watch.authorize(True, {k: persona[k] for k in ("name", "instructions")}, mode=mode)

        @app.post("/v1/watch/access")
        async def access(request: Request):
            data = await _json_body(request)
            allow = data.get("allow")
            if (not watch.ident or data.get("id") != watch.ident or type(allow) is not bool
                    or (allow and (not watch.ready() or watch.runner.task or watch.allowed))
                    or (not allow and watch.auth_mode not in ("", "external"))):
                return _error(409, "inactive")
            if allow:
                grant(mode="external")
            else:
                watch.authorize(False)
            return _bounded_json({"allowed": allow})

        @app.post("/v1/watch/client")
        async def launch_client(request: Request):
            data = await _json_body(request, maximum=256)
            kind = data.get("kind")
            if (set(data) not in ({"id", "kind"}, {"id", "kind", "room"})
                    or kind not in ("codex", "agy", "api", "stop")
                    or ("room" in data and (kind == "stop" or not isinstance(data["room"], str)))):
                return _error(400, "invalid_client")
            if not watch.ident or data.get("id") != watch.ident:
                return _error(409, "inactive")
            if kind == "stop":
                if watch.auth_mode == "external":
                    return _error(409, "external_grant_active")
                watch.authorize(False)
            else:
                # Recheck the requested room before readiness; otherwise an
                # unverified source looks indistinguishable from a busy session.
                if ((watch.source == "page" and not watch.history_scope())
                        or ("room" in data and (watch.source != "page" or data["room"] != watch.room))):
                    return _error(409, "room_unverified")
                if kind == "api" and api_input_unavailable(
                    watch.source, watch.room, watch.media.get(), has_audio=watch.share_has_audio
                ):
                    return _bounded_json({"error": "api_input_unavailable", "detail": API_INPUT_UNAVAILABLE_HINT},
                                         status_code=409)
                if kind == "agy" and agy_path_issue(self.root):
                    return _bounded_json({"error": "unsupported_agy_path", "detail": AGY_PATH_HINT},
                                         status_code=409)
                if not watch.ready() or watch.runner.task or watch.allowed:
                    return _error(409, "inactive_or_busy")
                if "room" in data:
                    available = (llm_api_configured(watch.media.get()) if kind == "api"
                                 else bool(installed_cli(kind)))
                    if not available:
                        return _error(409, "model_unavailable")
                grant(mode="managed_api" if kind == "api" else "managed_cli")
                try:
                    watch.runner.launch(kind, watch)
                except Exception:
                    watch.authorize(False)
                    return _error(503, "launch_failed")
            return _bounded_json(watch.runner.snapshot(capture_ready=watch._capture_ready_for_runner()))

        @app.post("/v1/watch/owner-message")
        async def owner_message(request: Request):
            data = await _json_body(request, maximum=4096)
            sequence, request_id = data.get("sequence"), data.get("request_id")
            if (set(data) != {"id", "room", "run", "sequence", "request_id", "text"}
                    or type(sequence) is not int or not 1 <= sequence <= MAX_SEQUENCE
                    or not isinstance(request_id, str)
                    or not re.fullmatch(r"[a-zA-Z0-9_-]{16,64}", request_id)):
                return _error(400, "invalid_owner_message")
            if (not watch.owner_messages_available() or data["id"] != watch.ident
                    or data["room"] != watch.room or data["run"] != watch.owner_inbox.run):
                return _error(409, "stale_owner_run")
            try:
                text = _text(data["text"], 300)
                if not text.isprintable():
                    raise ValueError
                reject_watch_secrets(text, watch.media.get())
            except ValueError:
                return _error(400, "invalid_owner_message")
            now = time.monotonic()
            outcome = watch.owner_inbox.accept(sequence, request_id, text, now)
            if outcome not in {"accepted", "already_accepted"}:
                return _error(409, outcome)
            if outcome == "accepted":
                watch.signal()
            return _bounded_json(watch.owner_inbox.receipt(now))

        @app.post("/v1/watch/session/reset")
        async def reset_session(request: Request):
            data = await _json_body(request, maximum=256)
            kind = data.get("kind", "all")
            if not set(data) <= {"id", "kind"} or "id" not in data or kind not in ("codex", "agy", "api", "all"):
                return _error(400, "invalid_session_reset")
            if not watch.ident or data.get("id") != watch.ident or watch.runner.task:
                return _error(409, "inactive_or_busy")
            scope = watch.history_scope()
            if watch.source == "page" and not scope:
                return _error(409, "room_history_unverified")
            if scope:
                cli_cleared = False
                try:
                    if kind == "all":
                        # Don't clear the CLI store if API history is already
                        # unreadable. Writes still each verify before commit.
                        watch.runner.api_memory.preflight_clear()
                    if kind in ("codex", "agy", "all"):
                        cli_cleared = watch.runner.sessions.clear(scope, kind)
                    if kind in ("api", "all"):
                        watch.runner.api_memory.clear(scope)
                except OSError:
                    if cli_cleared:
                        return _bounded_json({
                            "error": "history_storage_unavailable", "partial": True, "cleared": ["cli"],
                        }, status_code=503)
                    return _error(503, "history_storage_unavailable")
            return _bounded_json({"sessions": watch.session_status()})

        @app.post("/v1/watch/limits")
        async def limits(request: Request):
            data = await _json_body(request)
            if watch.pending or watch.lock.locked():
                return _error(409, "busy")
            try:
                watch.outputs.set_caps(data.get("once"), data.get("daily"))
            except BudgetParamError:
                return _error(400, "invalid_limits")
            except (OSError, ValueError, sqlite3.Error):
                watch._disable_gifts()
                return _error(503, "budget_unavailable")
            watch.permissions()
            return _bounded_json(watch.output_options())

        @app.post("/v1/watch/permissions")
        async def permissions(request: Request):
            data = await _json_body(request)
            d = watch.outputs
            chat, gift = data.get("chat"), data.get("gift")
            if (data.get("id") != watch.ident or not watch.ident
                    or type(data.get("revision")) is not int or data["revision"] != d.revision
                    or type(chat) is not bool or type(gift) is not bool):
                return _error(409, "stale")
            enabling = (chat and not d.chat) or (gift and not d.gift)
            if enabling and not watch.can_write():
                return _error(409, "unavailable")
            scan = gift and not d.gift
            confirmation = data.get("confirmation")
            if "confirmation" in data:
                # An owner is committing a non-persisted draft, not authorizing a
                # future automatic arm. Fence that confirmation to what they saw.
                if (not isinstance(confirmation, dict)
                        or set(confirmation) != {"room", "run", "room_epoch", "budget"}
                        or type(confirmation.get("room_epoch")) is not int):
                    return _error(400, "invalid_confirmation")
                if (not enabling or not watch.owner_messages_available()
                        or confirmation["room"] != watch.room
                        or confirmation["run"] != watch.owner_inbox.run
                        or confirmation["room_epoch"] != watch.room_verification_epoch):
                    return _error(409, "stale_confirmation")
                if (not scan and confirmation["budget"] is not None):
                    return _error(400, "invalid_confirmation")
            if scan:
                if watch.pending:
                    return _error(409, "gift_review_required")
                try:
                    if d.next_review() is not None:
                        return _error(409, "gift_review_required")
                except (OSError, ValueError, sqlite3.Error):
                    return _error(503, "budget_unavailable")
                caps = watch.budget()
                if caps.get("budget_unavailable"):
                    return _error(503, "budget_unavailable")
                if caps["once"] <= 0 or caps["used"] >= caps["daily"]:
                    return _error(409, "limit")
                if confirmation is not None:
                    quoted = confirmation["budget"]
                    checked = {key: caps[key] for key in ("once", "daily", "used", "day")}
                    if (not isinstance(quoted, dict) or set(quoted) != set(checked)
                            or any(type(quoted[k]) is not type(checked[k]) for k in checked)
                            or quoted != checked):
                        return _error(409, "stale_budget")
                d.invalidate_menu()
            d.chat, d.gift = chat, gift
            d.revision += 1
            watch.permissions(scan or (gift and not d.scanned))
            return _bounded_json(watch.output_options())

        @app.post("/v1/watch/permissions/revoke")
        async def revoke_permissions(request: Request):
            data = await _json_body(request, maximum=256)
            # Some callers include their last-seen revision. It is irrelevant
            # to a disarm: ignore it completely instead of rejecting a stale UI.
            fields = set(data) - {"id", "revision"}
            if not fields or fields - {"chat", "gift"} or any(data[k] is not False for k in fields):
                return _error(400, "invalid_revoke")
            if not watch.ident or data.get("id") != watch.ident:
                return _error(409, "stale")
            d = watch.outputs
            if "chat" in fields:
                d.chat = False
            if "gift" in fields:
                d.gift = False
            # Even a repeated disarm invalidates a stale arm already in flight.
            d.revision += 1
            watch.permissions(scan=d.gift and not d.scanned)
            return _bounded_json(watch.output_options())

        @app.post("/v1/watch/gift-review/ack")
        async def acknowledge_gift_review(request: Request):
            data = await _json_body(request, maximum=256)
            d = watch.outputs
            token = data.get("review_token")
            if (set(data) != {"id", "revision", "review_token"} or type(data.get("revision")) is not int
                    or not isinstance(token, str) or not 0 < len(token) <= 64):
                return _error(400, "invalid_gift_review")
            if not watch.ident or data["id"] != watch.ident or data["revision"] != d.revision:
                return _error(409, "stale")
            if watch.pending:
                return _error(409, "gift_review_required")
            # Acknowledge exactly one previously displayed row in RAM. Never
            # settle or retry a pending/unknown reservation, even after restart.
            try:
                error = d.acknowledge_review(token)
            except (OSError, ValueError, sqlite3.Error):
                return _error(503, "budget_unavailable")
            if error:
                return _error(409, error)
            watch.permissions()
            return _bounded_json(watch.output_options())

        @app.post("/v1/watch/rescan")
        async def rescan_gifts(request: Request):
            data = await _json_body(request, maximum=256)
            d = watch.outputs
            if not watch.ident or data.get("id") != watch.ident or not watch.can_write():
                return _error(409, "unavailable")
            d.invalidate_menu()
            d.revision += 1
            watch.permissions(scan=True)
            return _bounded_json(watch.output_options())

        @app.post("/v1/watch/gift-whitelist")
        async def update_whitelist(request: Request):
            data = await _json_body(request, maximum=4096)
            if set(data) - {"id", "revision", "names"} or "names" not in data:
                return _error(400, "invalid_whitelist")
            revision = data.get("revision", watch.outputs.revision)
            if (data.get("id") != watch.ident or not watch.ident
                    or type(revision) is not int or revision != watch.outputs.revision):
                return _error(409, "stale")
            try:
                watch.outputs.set_whitelist(data["names"])
            except ValueError:
                return _error(400, "invalid_whitelist")
            watch.permissions(scan=(watch.outputs.scan_pending or watch.outputs.gift) and not watch.outputs.scanned)
            return _bounded_json(watch.output_options())

        @app.get("/v1/watch/preflight")
        async def preflight():
            errors: list[str] = []

            def probe(name, lookup, fallback=False):
                # Discovery is informational. A missing package, broken optional
                # dependency or denied registry key must not hide unrelated checks.
                try:
                    return lookup()
                except Exception:
                    errors.append(name)
                    return fallback

            def edge_installed():
                return bool(shutil.which("msedge.exe") or any(
                    (Path(base) / "Microsoft/Edge/Application/msedge.exe").is_file()
                    for var in ("ProgramFiles(x86)", "ProgramFiles", "LocalAppData")
                    if (base := os.environ.get(var))
                ))

            ms = probe("media", watch.media.get, None)
            return _bounded_json({
                "node": probe("node", lambda: bool(_resolve_node_exe(self.root))),
                "playwright": probe("playwright", lambda: (
                    self.root / ".deployment/reader/node_modules/playwright-core").is_dir()),
                "edge": probe("edge", edge_installed),
                "codex": probe("codex", lambda: bool(installed_cli("codex"))),
                "agy": probe("agy", lambda: bool(installed_cli("agy"))),
                "agy_path_issue": probe("agy_path_issue", lambda: agy_path_issue(self.root), ""),
                "audio_mode": ms.audio_mode if ms else "off",
                "audio_ready": probe("audio_ready", lambda: ms.audio_ready) if ms else False,
                "llm_api_ready": probe("llm_api_ready", lambda: llm_api_configured(ms)) if ms else False,
                "llm_api_model": ms.llm_api_model if ms else "",
                "probe_errors": errors,  # field names only, no installation paths or exception text
            })

        @app.post("/v1/watch/frame")
        async def upload(request: Request):
            data = await _json_body(request, maximum=950000)
            if (watch.source != "share" or data.get("id") != watch.ident
                    or watch._reader_stop_requested or watch._reader_cleanup_unconfirmed
                    or watch.lock.locked() or not data.get("jpeg") or watch.paused()):
                return _error(409, "inactive")
            if not watch.capture_epoch or data.get("capture_epoch") != watch.capture_epoch:
                return _error(409, "stale_capture")
            watch.ingest({
                "status": "playing",
                "jpeg": data["jpeg"],
                "wav": data.get("wav"),
                "thumb": data.get("thumb"),
            })
            # The only transition that releases a pending cross-destination
            # launch. Ingest and this ACK both run after epoch verification.
            watch.waiting_for_share_frame = False
            return _bounded_json({"ok": True})

        @app.post("/v1/watch-agent/call")
        async def agent(request: Request):
            data = await _json_body(request)
            try:
                return _bounded_json(await _while_connected(request, watch.agent(data)),
                                     maximum=950000)
            except PermissionError:
                return _error(403, "watch_not_authorized")
            except BudgetStorageError:
                return _error(503, "budget_unavailable")
            except BudgetLimitError as exc:
                return _error(409, str(exc))  # fixed codes only, never a storage diagnostic
            except BudgetParamError:
                return _error(400, "invalid_gift")
            except ValueError:
                return _error(400, "invalid_request")
            except RuntimeError:
                return _error(409, "stale_turn")

    async def run(self, server):
        import msvcrt

        runtime = self.root / ".runtime"
        assert_private_state_path(runtime, directory=True)
        bridge = runtime / "watch-bridge.json"
        async def supervise():
            while not server.started:
                await asyncio.sleep(.05)
            temp_bridge = runtime / ("watch-" + secrets.token_hex(10) + ".new")
            with temp_bridge.open("x", encoding="ascii") as output:
                json.dump({"token": self.agent, "port": self.port}, output)
            temp_bridge.replace(bridge)
            try:
                assert_private_state_path(bridge, directory=False)
                print("工作台已启动。按回车重新打开页面，按 Ctrl+C 结束。", flush=True)
                reopen = True
                while not server.should_exit:
                    if reopen:
                        try:
                            os.startfile(self.issue())
                        except OSError:
                            print("请检查默认浏览器设置，再按回车。", flush=True)
                        reopen = False
                    if msvcrt.kbhit() and msvcrt.getwch() == "\r":
                        reopen = True
                    w = self.watch
                    if w.ident and w.status != "cleanup_unknown" and (w.paused() or w.share_expired(time.monotonic())):
                        await w.stop(w.ident)
                    await asyncio.sleep(.25)
            finally:
                bridge.unlink(missing_ok=True)

        async with asyncio.TaskGroup() as tasks:
            ui = tasks.create_task(supervise())
            try:
                await server.serve()
            finally:
                ui.cancel()
                await self.watch.stop()
