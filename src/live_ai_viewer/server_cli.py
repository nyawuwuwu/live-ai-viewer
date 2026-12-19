"""Local desktop workbench server bootstrap and private data-directory verification."""

from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import stat
import sys
from pathlib import Path


def _default_data_directory() -> Path:
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        parent = (
            Path(local)
            if local and Path(local).is_absolute()
            else Path.home() / "AppData" / "Local"
        )
        return parent / "live-ai-viewer" / "data"
    return Path("data")


def add_server_parsers(sub: argparse._SubParsersAction) -> None:
    ui = sub.add_parser("ui", help="start the local desktop AI audience workbench")
    ui.add_argument("--host", choices=("127.0.0.1", "::1"), default="127.0.0.1")
    ui.add_argument("--port", type=int, default=8765)
    ui.add_argument("--data-dir", type=Path)


def _data_directory(path: Path) -> Path:
    """Refuse an unsafe existing state location before opening local state files."""
    from .server.private_state import assert_local_state_location, assert_private_state_path

    assert_local_state_location(path)
    if path.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(path):
        raise ValueError("select a private local data directory")
    if os.name == "nt":
        if path.exists():
            assert_private_state_path(path, directory=True)
        absolute_parent = path.absolute().parent
        while not absolute_parent.exists() and absolute_parent.parent != absolute_parent:
            absolute_parent = absolute_parent.parent
        assert_private_state_path(
            absolute_parent, directory=True, creates_subdirectories=not path.exists()
        )
    if os.name == "nt":
        path.mkdir(exist_ok=True, parents=True)
    else:
        path.mkdir(mode=0o700, exist_ok=True, parents=True)
    root = path.resolve(strict=True)
    meta = root.stat()
    if not stat.S_ISDIR(meta.st_mode) or (
        os.name == "posix" and (meta.st_uid != os.getuid() or meta.st_mode & 0o077)
    ):
        raise ValueError("select a private local data directory")
    assert_private_state_path(root, directory=True)
    for name in ("memory.sqlite", "audit.sqlite", "watch-limits.sqlite"):
        for suffix in ("", "-wal", "-shm", "-journal"):
            target = root / (name + suffix)
            try:
                record = target.lstat()
            except FileNotFoundError:
                continue
            if (
                not stat.S_ISREG(record.st_mode)
                or record.st_nlink != 1
                or (os.name == "posix" and (record.st_uid != os.getuid() or record.st_mode & 0o022))
            ):
                raise ValueError("use ordinary private local SQLite database files")
            assert_private_state_path(target, directory=False)
    return root


def ensure_private_runtime_dirs(root: Path) -> Path:
    """Create missing .runtime and .runtime/data with private ACLs; never weaken existing ones."""
    from .server.private_state import (
        assert_local_state_location,
        assert_private_state_path,
        create_private_directory,
    )

    runtime = root / ".runtime"
    data = runtime / "data"
    assert_local_state_location(runtime)
    if runtime.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(runtime):
        raise ValueError("select a private local runtime directory")
    if not runtime.exists():
        create_private_directory(runtime)
    assert_private_state_path(runtime, directory=True, creates_subdirectories=True)
    if data.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(data):
        raise ValueError("select a private local data directory")
    if not data.exists():
        create_private_directory(data)
    return _data_directory(data)


async def run_desktop_ui(
    *,
    root: Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    data_dir: Path | None = None,
    operator_token: str | None = None,
) -> int:
    import uvicorn

    from .server.http_api import create_desktop_app, valid_token
    from .server.watch import Desktop

    if host not in {"127.0.0.1", "::1"} or not 1 <= port <= 65535:
        raise ValueError("invalid local binding")
    owner = operator_token or os.environ.get("LIVE_AI_VIEWER_API_TOKEN") or secrets.token_urlsafe(40)
    if not valid_token(owner):
        raise ValueError("configure a valid local operator token before serving")
    if data_dir is None:
        verified_data_dir = ensure_private_runtime_dirs(root)
    else:
        verified_data_dir = _data_directory(data_dir)
    desktop = Desktop(root, port)
    app = create_desktop_app(
        desktop,
        operator_token=owner,
        data_dir=verified_data_dir,
        host=host,
        port=port,
        mount_ui=True,
    )
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=host,
            port=port,
            proxy_headers=False,
            forwarded_allow_ips="",
            access_log=False,
            server_header=False,
            log_level="warning",
        )
    )
    literal_host = "[::1]" if host == "::1" else host
    print(f"Local desktop workbench: http://{literal_host}:{port}/ui/", flush=True)
    if os.name == "nt":
        await desktop.run(server)
    else:
        await server.serve()
    return 0


def serve_from_args(args: argparse.Namespace) -> int:
    try:
        root = Path.cwd().resolve()
        return asyncio.run(
            run_desktop_ui(
                root=root,
                host=args.host,
                port=args.port,
                data_dir=args.data_dir,
            )
        )
    except KeyboardInterrupt:
        return 0
    except (ValueError, OSError, RuntimeError, ImportError):
        print(
            "server: could not start; check the server extra, private data directory and loopback port",
            file=sys.stderr,
        )
        return 2
