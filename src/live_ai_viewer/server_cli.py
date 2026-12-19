"""Local API host and stdio agent proxy; neither command mounts a platform writer."""

from __future__ import annotations

import argparse
import asyncio
import os
import stat
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from .config import AppConfig, RulesConfig, load_config, load_rules

if TYPE_CHECKING:
    from .server.service import ViewerService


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
    for command, help_text in (
        ("serve-api", "start the local mock API without a user interface"),
        ("ui", "serve the local operator console and the same mock API"),
    ):
        api = sub.add_parser(command, help=help_text)
        api.add_argument("--config", type=Path)
        source = api.add_mutually_exclusive_group()
        source.add_argument(
            "--events",
            type=Path,
            help="preload a trusted local mock JSONL fixture once; never connects to a real room",
        )
        source.add_argument(
            "--observe-fixture",
            type=Path,
            help="run one trusted local synthetic JSONL observation (fake, proposal-only)",
        )
        api.add_argument("--rules", type=Path)
        api.add_argument(
            "--reload-config",
            action="store_true",
            help="permit owner-only safety-rule tightening from private POSIX --config/--rules",
        )
        api.add_argument("--host", choices=("127.0.0.1", "::1"))
        api.add_argument("--port", type=int)
        api.add_argument("--data-dir", type=Path)
    lab = sub.add_parser(
        "ui-mock-mao-lab", help="serve the separate local in-memory CNY-MAO mock lab"
    )
    lab.add_argument("--port", type=int, default=8783)
    mcp = sub.add_parser(
        "serve-mcp", help="launch a stdio agent proxy to the local running control plane"
    )
    mcp.add_argument(
        "--api-origin",
        default="http://127.0.0.1:8765",
        help="literal loopback URL; no credentials or query strings",
    )


async def _prime_mock_fixture(service: ViewerService, path: Path, room: str) -> int:
    from .platforms.mock.adapter import MockPlatformAdapter

    adapter = MockPlatformAdapter(path)
    try:
        await adapter.connect(room)  # validates the entire bounded file before exposing rows
        count = 0
        async for observation in adapter.events():
            count += int(service.ingest_mock_event(observation))
        return count
    finally:
        await adapter.disconnect()


def _data_directory(path: Path) -> Path:
    """Refuse an unsafe existing state location before opening either SQLite file."""
    from .server.private_state import assert_local_state_location, assert_private_state_path

    assert_local_state_location(path)
    if path.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(path):
        raise ValueError("select a private local data directory")
    if os.name == "nt":
        # Check the named object before resolve() could follow a junction, and
        # check the destination parent before creating a missing directory.
        if path.exists():
            assert_private_state_path(path, directory=True)
        absolute_parent = path.absolute().parent
        while not absolute_parent.exists() and absolute_parent.parent != absolute_parent:
            absolute_parent = absolute_parent.parent
        assert_private_state_path(
            absolute_parent, directory=True, creates_subdirectories=not path.exists()
        )
    # Windows 0700 may produce OWNER RIGHTS. Use the verified parent's user
    # ACL, then check the actual child before opening any data files.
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
    for name in ("memory.sqlite", "audit.sqlite"):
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


async def _serve_api(args: argparse.Namespace, *, desktop=None) -> int:
    import uvicorn

    from .memory.store import MemoryStore
    from .safety.ledger import SQLiteLedger
    from .server.agent_proxy import valid_token
    from .server.http_api import create_http_app
    from .server.operator_console import MOCK_GIFT_CATALOG, OperatorConsole
    from .server.operator_routes import install_operator_routes
    from .server.private_state import assert_local_state_location
    from .server.service import ViewerService
    from .server.web_ui import mount_web_ui, read_default_persona
    from .server.webhook_pusher import WebhookPusher

    reader = None
    if args.reload_config:
        from .config_reload import ConfigReloader

        if args.config is None or args.rules is None or args.observe_fixture is not None:
            raise ValueError("rule reload requires --config and --rules without --observe-fixture")
        reader = ConfigReloader(args.config, args.rules)
        cfg, rules = reader.snapshot.app, reader.snapshot.rules
        if cfg.server.agent_webhook_url is not None:
            raise ValueError("rule reload does not allow webhook notifications")
    else:
        cfg = load_config(args.config) if args.config else AppConfig()
        rules = load_rules(args.rules) if args.rules else RulesConfig()
    if cfg.target.platform != "mock" or rules.execution_mode == "live":
        raise ValueError("the local control plane permits mock proposal/dry run only")
    host = args.host or cfg.server.host
    if host == "localhost":
        host = "127.0.0.1"
    port = args.port if args.port is not None else cfg.server.port
    if host not in {"127.0.0.1", "::1"} or not 1 <= port <= 65535:
        raise ValueError("invalid local binding")
    owner = os.environ.get(cfg.server.api_token_env)
    agent = os.environ.get("LIVE_AI_VIEWER_AGENT_TOKEN")
    if not valid_token(owner) or agent is not None and (not valid_token(agent) or agent == owner):
        raise ValueError("configure distinct local operator/agent token(s) before serving")
    if reader is not None and any(
        secret in model.model_dump_json()
        for secret in (owner, agent)
        if secret
        for model in (cfg, rules)
    ):
        raise ValueError("rule reload files must not contain role token values")
    fixture = args.observe_fixture
    read_only_bridge = cfg.runtime.mode == "agent_bridge"
    if read_only_bridge and fixture is None:
        raise ValueError("agent_bridge requires an explicit --observe-fixture")
    if fixture is not None:
        if (
            cfg.runtime.mode not in {"standalone", "agent_bridge"}
            or cfg.llm.provider != "fake"
            or cfg.llm.base_url is not None
            or cfg.perception.mode != "text_only"
            or cfg.perception.vision_enabled
            or rules.execution_mode != "proposal_only"
            or (agent is not None) != read_only_bridge
            or cfg.server.agent_webhook_url is not None
        ):
            raise ValueError("mock observation requires local proposal-only rules and matching role")
        assert_local_state_location(fixture)
    hook = WebhookPusher(cfg.server.agent_webhook_url)
    data_dir = _data_directory(args.data_dir or _default_data_directory())
    db = None if read_only_bridge else await MemoryStore.open(data_dir / "memory.sqlite")
    service = None
    try:
        ledger = None if read_only_bridge else SQLiteLedger(data_dir / "audit.sqlite")
        service = ViewerService(
            room_id=cfg.target.room_id,
            owner_token=owner,
            rules=rules,
            ledger=ledger,
            memory=db,
            gift_catalog=None if read_only_bridge else MOCK_GIFT_CATALOG,
            on_change=hook.offer,
            _standalone_observer=fixture is not None and not read_only_bridge,
            _read_only_bridge=read_only_bridge,
        )
        if args.events is not None:
            await _prime_mock_fixture(service, args.events, cfg.target.room_id)
        console = OperatorConsole(
            service,
            data_dir=data_dir,
            default_persona_text=read_default_persona(),
            initial_perception=cfg.perception,
            sensitive_values=tuple(value for value in (owner, agent) if value),
        )
        app = create_http_app(
            service,
            operator_token=owner,
            agent_token=agent,
            host=host,
            port=port,
            watch_token=desktop.agent if desktop else None,
        )
        reload_hook = None
        if reader is not None:
            from .server.rule_reload import OwnerRuleReload

            reload_hook = OwnerRuleReload(reader, service)
        install_operator_routes(
            app, console, operator_token=owner, rule_reload=reload_hook,
            mount_manual_battery_note=args.command == "ui" and fixture is None,
            on_persona_saved=(
                (lambda saved: desktop.watch.sync_persona(
                    {k: saved[k] for k in ("name", "instructions") if k in saved}
                ))
                if desktop is not None
                else None
            ),
        )
        if args.command == "ui":
            mount_web_ui(app)
            if desktop:
                desktop.mount(app, owner, service, console)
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
        def show_console() -> None:
            if args.command == "ui":
                literal_host = "[::1]" if host == "::1" else host
                print(f"Local operator console: http://{literal_host}:{port}/ui/", flush=True)

        if fixture is None:
            show_console()
            if desktop:
                await desktop.run(server)
            else:
                await server.serve()
        elif read_only_bridge:
            from .server.fixture_bridge import serve_with_read_only_fixture

            assert agent is not None
            await serve_with_read_only_fixture(
                server, service, fixture, owner_token=owner, agent_token=agent, on_ready=show_console
            )
        else:
            from .server.fixture_host import serve_with_fixture

            assert ledger is not None
            await serve_with_fixture(
                server, service, ledger, fixture, cfg, owner_token=owner, on_ready=show_console
            )
        return 0
    finally:
        try:
            if service is not None:
                service.close()
        finally:
            await hook.close()
            if db is not None:
                await db.close()


def serve_from_args(args: argparse.Namespace) -> int:
    if args.command == "ui-mock-mao-lab":
        try:
            from .server.mock_mao_lab import serve_mock_mao_lab

            return asyncio.run(serve_mock_mao_lab(args.port))
        except (ValueError, OSError, RuntimeError, ImportError):
            print(
                "mock mao lab: could not start; check rebuilt UI assets, the dedicated local token and port",
                file=sys.stderr,
            )
            return 2
    try:
        if args.command in {"serve-api", "ui"}:
            return asyncio.run(_serve_api(args))
        from .server.agent_proxy import AgentHTTPProxy
        from .server.mcp_server import create_mcp_server

        token = os.environ.get("LIVE_AI_VIEWER_AGENT_TOKEN")
        if not token:
            raise ValueError("configure the local agent token before starting stdio")
        create_mcp_server(AgentHTTPProxy(args.api_origin, token)).run(transport="stdio")
        return 0
    except (ValueError, OSError, RuntimeError, ImportError):
        print(
            "server: could not start; check the server extra, separate local tokens, loopback port and mock-only configuration",
            file=sys.stderr,
        )
        return 2
