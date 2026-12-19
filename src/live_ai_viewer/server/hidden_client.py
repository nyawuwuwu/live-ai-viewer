from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path

if sys.platform == "win32":
    import msvcrt

    import win32api
    import win32con
    import win32event
    import win32file
    import win32job
    import win32pipe
    import win32process
    import win32security

_TAIL_BYTES = 64 * 1024
_MAX_LINE_BYTES = 256 * 1024


def _emit_line(on_line: Callable[[bytes], None] | None, line: bytes) -> None:
    if on_line is not None and line:
        with contextlib.suppress(Exception):
            on_line(line)


class _LineSplitter:
    def __init__(self, on_line: Callable[[bytes], None] | None) -> None:
        self._on_line = on_line
        self._buf = bytearray()
        self._oversized = False

    def feed(self, chunk: bytes) -> None:
        if self._on_line is None or not chunk:
            return
        start = 0
        while (nl := chunk.find(b"\n", start)) != -1:
            part = chunk[start:nl]
            if self._oversized:
                self._oversized = False
                self._buf.clear()
            else:
                if len(self._buf) + len(part) <= _MAX_LINE_BYTES:
                    self._buf.extend(part)
                    _emit_line(self._on_line, bytes(self._buf))
                self._buf.clear()
            start = nl + 1
        tail = chunk[start:]
        if tail and not self._oversized:
            if len(self._buf) + len(tail) > _MAX_LINE_BYTES:
                self._buf.clear()
                self._oversized = True
            else:
                self._buf.extend(tail)

    def flush(self) -> None:
        if self._on_line is not None and self._buf and not self._oversized:
            _emit_line(self._on_line, bytes(self._buf))
        self._buf.clear()
        self._oversized = False


class HiddenClient:
    def __init__(self, cwd: Path, env: dict[str, str]) -> None:
        self.cwd = Path(cwd)
        self.env = {str(k): str(v) for k, v in env.items()}
        self._lock = threading.Lock()
        self._stopped = False
        self._job: object | None = None
        self._proc: asyncio.subprocess.Process | None = None

    async def run(
        self,
        argv: list[str],
        timeout: int | None,
        *,
        on_line: Callable[[bytes], None] | None = None,
        hide: bool = True,
    ) -> tuple[int, bytes]:
        if not argv:
            raise ValueError("argv must not be empty")
        if self._stopped:
            return 1, b""
        if sys.platform == "win32":
            return await self._run_win(argv, timeout, on_line=on_line, hide=hide)
        return await self._run_posix(argv, timeout, on_line=on_line)

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            proc = self._proc
            self._proc = None
        if sys.platform == "win32":
            self._close_job()
        elif proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()

    def _close_job(self) -> None:
        with self._lock:
            job = self._job
            self._job = None
        if job is not None:
            with contextlib.suppress(Exception):
                win32job.TerminateJobObject(job, 1)
            with contextlib.suppress(Exception):
                win32api.CloseHandle(job)

    async def _run_win(
        self,
        argv: list[str],
        timeout: int | None,
        *,
        on_line: Callable[[bytes], None] | None = None,
        hide: bool = True,
    ) -> tuple[int, bytes]:
        sa = win32security.SECURITY_ATTRIBUTES()
        sa.bInheritHandle = True
        nul_h = win32file.CreateFile(
            "NUL",
            win32con.GENERIC_READ,
            win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE,
            sa,
            win32con.OPEN_EXISTING,
            0,
            None,
        )
        r_h = w_h = job = h_proc = h_thread = None
        fd = -1
        try:
            r_h, w_h = win32pipe.CreatePipe(sa, 0)
            win32api.SetHandleInformation(r_h, win32con.HANDLE_FLAG_INHERIT, 0)
            launch_argv = (
                argv
                if hide
                else [
                    sys.executable,
                    "-I",
                    "-B",
                    "-X",
                    "utf8",
                    str(Path(__file__).with_name("cli_console.py")),
                    "--",
                    *argv,
                ]
            )
            si = win32process.STARTUPINFO()
            si.dwFlags = win32con.STARTF_USESTDHANDLES | win32con.STARTF_USESHOWWINDOW
            si.wShowWindow = win32con.SW_HIDE if hide else win32con.SW_SHOWNORMAL
            si.hStdInput = nul_h
            si.hStdOutput = w_h
            si.hStdError = w_h

            job = win32job.CreateJobObject(None, "")
            info = win32job.QueryInformationJobObject(
                job, win32job.JobObjectExtendedLimitInformation
            )
            info["BasicLimitInformation"]["LimitFlags"] |= (
                win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            )
            win32job.SetInformationJobObject(
                job, win32job.JobObjectExtendedLimitInformation, info
            )

            flags = (
                (win32con.CREATE_NO_WINDOW if hide else win32con.CREATE_NEW_CONSOLE)
                | win32con.CREATE_SUSPENDED
            )
            h_proc, h_thread, _, _ = win32process.CreateProcess(
                launch_argv[0],
                subprocess.list2cmdline(launch_argv),
                None,
                None,
                True,
                flags,
                self.env,
                os.fspath(self.cwd),
                si,
            )
            win32job.AssignProcessToJobObject(job, h_proc)
            with self._lock:
                if self._stopped:
                    return 1, b""
                self._job = job
                job = None
            win32process.ResumeThread(h_thread)
            fd = msvcrt.open_osfhandle(r_h.Detach(), os.O_RDONLY | os.O_BINARY)
            r_h = None
        finally:
            for handle in (h_thread, w_h, nul_h, job, r_h):
                if handle is not None:
                    with contextlib.suppress(Exception):
                        win32api.CloseHandle(handle)
            if fd == -1 and h_proc is not None:
                self._close_job()
                with contextlib.suppress(Exception):
                    win32process.TerminateProcess(h_proc, 1)
                with contextlib.suppress(Exception):
                    win32api.CloseHandle(h_proc)

        buf = bytearray()
        splitter = _LineSplitter(on_line)

        def _drain() -> None:
            with contextlib.suppress(OSError):
                while chunk := os.read(fd, 65536):
                    splitter.feed(chunk)
                    buf.extend(chunk)
                    if len(buf) > _TAIL_BYTES:
                        del buf[: len(buf) - _TAIL_BYTES]
            splitter.flush()

        def _wait() -> int:
            win32event.WaitForSingleObject(h_proc, win32event.INFINITE)
            return int(win32process.GetExitCodeProcess(h_proc))

        reader = asyncio.create_task(asyncio.to_thread(_drain))
        waiter = asyncio.create_task(asyncio.to_thread(_wait))
        try:
            if timeout is not None and timeout > 0:
                async with asyncio.timeout(timeout):
                    rc = await asyncio.shield(waiter)
                    # Descendants may still have the pipe open after the CLI exits.
                    self._close_job()
                    await asyncio.shield(reader)
            else:
                rc = await asyncio.shield(waiter)
                self._close_job()
                await asyncio.shield(reader)
            return rc, bytes(buf)
        finally:
            self._close_job()
            await asyncio.gather(reader, waiter, return_exceptions=True)
            with contextlib.suppress(OSError):
                os.close(fd)
            with contextlib.suppress(Exception):
                win32api.CloseHandle(h_proc)

    async def _run_posix(
        self,
        argv: list[str],
        timeout: int | None,
        *,
        on_line: Callable[[bytes], None] | None = None,
    ) -> tuple[int, bytes]:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=self.cwd,
            env=self.env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        with self._lock:
            self._proc = proc
        if self._stopped:
            self.stop()

        buf = bytearray()
        splitter = _LineSplitter(on_line)

        async def _drain() -> None:
            assert proc.stdout is not None
            while chunk := await proc.stdout.read(65536):
                splitter.feed(chunk)
                buf.extend(chunk)
                if len(buf) > _TAIL_BYTES:
                    del buf[: len(buf) - _TAIL_BYTES]
            splitter.flush()

        try:
            if timeout is not None and timeout > 0:
                async with asyncio.timeout(timeout):
                    _, rc = await asyncio.gather(_drain(), proc.wait())
            else:
                _, rc = await asyncio.gather(_drain(), proc.wait())
            return int(rc), bytes(buf)
        finally:
            with self._lock:
                if self._proc is proc:
                    self._proc = None
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
