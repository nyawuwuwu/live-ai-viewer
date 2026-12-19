"""Bound raw PCM awaiting ASR independently of the ten-second rolling preview."""

from .watch_media import MAX_WAV_SECONDS, build_wav_header

PCM_BYTES_PER_SECOND = 16_000 * 2
MAX_BACKLOG_SECONDS = 120


class ListenQueue:
    """FIFO of 16 kHz, mono, signed 16-bit PCM. All storage is session-local."""

    def __init__(self) -> None:
        self._pcm = bytearray()
        self._ready = 0
        self.dropped_bytes = 0

    def append(self, wav: bytes) -> None:
        # Caller validated the PCM WAV format. Keep only whole samples.
        end = len(wav) - ((len(wav) - 44) % 2)
        self._pcm.extend(memoryview(wav)[44:end])
        overflow = len(self._pcm) - PCM_BYTES_PER_SECOND * MAX_BACKLOG_SECONDS
        if overflow > 0:
            # A live viewer should catch up rather than retain unbounded stale audio.
            del self._pcm[:overflow]
            self._ready = max(0, self._ready - overflow)
            self.dropped_bytes += overflow

    def mark_ready(self) -> None:
        self._ready = len(self._pcm)

    def pop_ready(self) -> bytes | None:
        size = min(self._ready, PCM_BYTES_PER_SECOND * MAX_WAV_SECONDS)
        if not size:
            return None
        clip = build_wav_header(size) + self._pcm[:size]
        del self._pcm[:size]
        self._ready -= size
        return clip
