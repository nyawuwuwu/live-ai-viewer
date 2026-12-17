"""Local API host and stdio agent proxy; neither command mounts a platform writer."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from .config import AppConfig, RulesConfig, load_config, load_rules

if TYPE_CHECKING:
    from .server.service import ViewerService


def add_server_parsers(sub: argparse._SubParsersAction) -> None:
    api = sub.add_parser("serve-api", help="start the local mock control plane (no senders)")
    api.add_argument("--config", type=Path)
    api.add_argument(
        "--events",
        type=Path,
        help="preload a trusted local mock JSONL fixture once; never connects to a real room",
    )
    api.add_argument("--rules", type=Path)
    api.add_argument("--host", choices=("127.0.0.1", "::1"))
    api.add_argument("--port", type=int)
    api.add_argument("--data-dir", type=Path, default=Path("data"))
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


async def _serve_api(args: argparse.Namespace) -> int:
    import uvicorn

    from .memory.store import MemoryStore
    from .safety.ledger import SQLiteLedger
    from .server.agent_proxy import valid_token
    from .server.http_api import create_http_app
    from .server.service import ViewerService
    from .server.webhook_pusher import WebhookPusher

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
    hook = WebhookPusher(cfg.server.agent_webhook_url)
    args.data_dir.mkdir(mode=0o700, exist_ok=True, parents=True)
    db = await MemoryStore.open(args.data_dir / "memory.sqlite")
    service = None
    try:
        service = ViewerService(
            room_id=cfg.target.room_id,
            owner_token=owner,
            rules=rules,
            ledger=SQLiteLedger(args.data_dir / "audit.sqlite"),
            memory=db,
            on_change=hook.offer,
        )
        if args.events is not None:
            await _prime_mock_fixture(service, args.events, cfg.target.room_id)
        app = create_http_app(
            service, operator_token=owner, agent_token=agent, host=host, port=port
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
        await server.serve()
        return 0
    finally:
        try:
            if service is not None:
                service.close()
        finally:
            await hook.close()
            await db.close()


def serve_from_args(args: argparse.Namespace) -> int:
    try:
        if args.command == "serve-api":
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
