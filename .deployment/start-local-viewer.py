"""Start the checked-out Windows workbench. Never put a bearer in a command line."""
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
    from live_ai_viewer.server_cli import ensure_private_runtime_dirs, run_desktop_ui

    sync_workspace_mcp_configs(ROOT)

    with socket.socket() as check:
        try:
            check.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            check.bind(("127.0.0.1", PORT))
        except OSError:
            print("8765 端口已占用。工作台已启动时，请回到原窗口按回车。")
            return 2

    os.chdir(ROOT)
    token = secrets.token_urlsafe(40)
    try:
        data_dir = ensure_private_runtime_dirs(ROOT)
        return asyncio.run(
            run_desktop_ui(
                root=ROOT,
                host="127.0.0.1",
                port=PORT,
                data_dir=data_dir,
                operator_token=token,
            )
        )
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"启动失败（{type(exc).__name__}）。请核对 .runtime 的本机私有权限及端口。")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
