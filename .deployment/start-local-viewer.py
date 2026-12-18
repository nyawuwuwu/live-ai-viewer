"""Start the checked-out Windows workbench. Never put a bearer in a command line."""
import argparse
import asyncio
import os
import secrets
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
PORT = 8765


def main():
    from live_ai_viewer.server.companion import sync_workspace_mcp_configs
    from live_ai_viewer.server.watch import Desktop
    from live_ai_viewer.server_cli import _serve_api, add_server_parsers

    sync_workspace_mcp_configs(ROOT)

    with socket.socket() as check:
        try:
            check.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            check.bind(("127.0.0.1", PORT))
        except OSError:
            print("8765 端口已占用。工作台已启动时，请回到原窗口按回车。")
            return 2
    os.chdir(ROOT)
    os.environ["LIVE_AI_VIEWER_API_TOKEN"] = secrets.token_urlsafe(40)
    os.environ.pop("LIVE_AI_VIEWER_AGENT_TOKEN", None)
    parser = argparse.ArgumentParser()
    add_server_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["ui", "--host", "127.0.0.1", "--port", str(PORT),
                              "--data-dir", str(ROOT / ".runtime/data")])
    try:
        return asyncio.run(_serve_api(args, desktop=Desktop(ROOT, PORT)))
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"启动失败（{type(exc).__name__}）。请核对 .runtime 的本机私有权限及端口。")
        return 2
    finally:
        os.environ.pop("LIVE_AI_VIEWER_API_TOKEN", None)


if __name__ == "__main__":
    raise SystemExit(main())
