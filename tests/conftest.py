"""Provide private Windows test directories without changing any existing ACL."""
import importlib.util
import sys

import pytest

if sys.platform == "win32" and importlib.util.find_spec("win32security") is not None:
    @pytest.fixture
    def tmp_path(tmp_path):
        # Python's 0700 temp folders use OWNER RIGHTS, whereas the application
        # requires an explicit current-user SID on the state directory and parent.
        from live_ai_viewer.server.private_state import create_private_directory

        parent = tmp_path / "private"
        create_private_directory(parent)
        work = parent / "work"
        work.mkdir()
        return work
