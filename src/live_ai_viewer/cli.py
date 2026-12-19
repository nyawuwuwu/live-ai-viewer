"""Command-line entry point for the desktop live AI audience workbench."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from .server_cli import add_server_parsers, serve_from_args


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="live-ai-viewer")
    sub = parser.add_subparsers(dest="command", required=True)
    add_server_parsers(sub)
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    return serve_from_args(args)


if __name__ == "__main__":
    raise SystemExit(main())
