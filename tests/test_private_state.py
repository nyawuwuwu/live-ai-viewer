"""Portable Windows ACL policy tests; no platform permissions are changed."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import PureWindowsPath
from types import SimpleNamespace

import pytest

from live_ai_viewer.server import private_state
from live_ai_viewer.server_cli import _data_directory, ensure_private_runtime_dirs

_USER = "S-1-5-21-1-2-3-1001"
_SYSTEM = "S-1-5-18"
_ADMIN = "S-1-5-32-544"
_OTHER = "S-1-5-32-545"
_WORLD = "S-1-1-0"
_FULL = 0x1F01FF
_VALID = [(0, 3, _FULL, _USER), (0, 3, _FULL, _SYSTEM), (0, 3, _FULL, _ADMIN)]


def test_create_exclusive_private_directory(tmp_path):
    path = tmp_path / "fresh"
    private_state.create_private_directory(path)
    private_state.assert_private_state_path(path, directory=True, creates_subdirectories=True)
    marker = path / "marker"
    marker.write_bytes(b"unchanged")
    private_state.assert_private_state_path(marker, directory=False)
    with pytest.raises((FileExistsError, private_state.PrivateStateError)):
        private_state.create_private_directory(path)
    assert marker.read_bytes() == b"unchanged"


def _check(aces, *, owner=_USER, directory=True, creates_subdirectories=False):
    return private_state._allows_private_use(
        current_user=_USER,
        owner=owner,
        aces=aces,
        directory=directory,
        creates_subdirectories=creates_subdirectories,
    )


def test_private_owner_system_and_admin_aces_and_harmless_deny():
    assert _check(_VALID)
    assert _check(_VALID, owner=_ADMIN, creates_subdirectories=True)
    assert _check([(1, 3, _FULL, _OTHER), *_VALID])
    assert _check([(0, 0, _FULL, _USER), (0, 9, _FULL, _USER)])


@pytest.mark.parametrize("aces", [None, [], [(0, 0, _FULL, _USER)], [(0, 3, 0, _USER)]])
def test_directory_needs_a_present_effective_and_file_inheritable_dacl(aces):
    assert not _check(aces)


@pytest.mark.parametrize("ancestor", [False, True])
def test_broad_allow_claims_rejected_even_if_inherit_only_or_countered_by_deny(ancestor):
    assert not _check([*_VALID, (0, 9, _FULL, _WORLD)], creates_subdirectories=ancestor)
    assert not _check([(1, 3, _FULL, _OTHER), (0, 3, _FULL, _OTHER), *_VALID])
    assert not _check([*_VALID, (0, 0, _FULL, _WORLD)], directory=False)
    assert _check([(0, 0, _FULL, _USER), (0, 8, _FULL, _WORLD)], directory=False)


def test_unapproved_owner_extended_ace_or_nonpropagating_ancestor_fails_closed():
    assert not _check(_VALID, owner=_OTHER)
    assert not _check([*_VALID, (5, 0, _FULL, _USER)])
    assert not _check([(0, 7, _FULL, _USER)], creates_subdirectories=True)
    assert not _check([(0, 3, _FULL, _ADMIN), (0, 3, _FULL, _SYSTEM)])
    assert _check([(0, 7, _FULL, _USER)])  # immediate files inherit


class _Handle:
    def __init__(self, kind, events):
        self.kind, self.events = kind, events

    def Close(self):
        self.events.append(self.kind + "-closed")


def _mock_native(monkeypatch, *, attrs=stat.FILE_ATTRIBUTE_DIRECTORY, entries=_VALID):
    events = []

    def create(path, desired, share, security, disposition, flags, template):
        assert (desired, share, disposition, flags) == (0x20080, 7, 3, 0x02200000)
        assert security is None and template is None
        events.append("opened")
        return _Handle("file", events)

    class _Dacl:
        def GetAceCount(self):
            return len(entries)

        def GetAce(self, i):
            kind, flags, mask, sid = entries[i]
            return (kind, flags), mask, sid

    def read_descriptor(handle, typ, flags):
        assert handle.kind == "file" and typ == 1 and flags == 5
        return SimpleNamespace(
            GetSecurityDescriptorOwner=lambda: _USER,
            GetSecurityDescriptorDacl=lambda: None if entries is None else _Dacl(),
        )

    monkeypatch.setattr(private_state, "_IS_WINDOWS", True)
    monkeypatch.setattr(private_state, "_checked_windows_location", lambda path: path.absolute())
    monkeypatch.setitem(
        sys.modules,
        "ntsecuritycon",
        SimpleNamespace(
            READ_CONTROL=0x20000,
            FILE_READ_ATTRIBUTES=128,
            TOKEN_QUERY=8,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "win32file",
        SimpleNamespace(
            DRIVE_FIXED=3,
            GetDriveType=lambda _: 3,
            CreateFile=create,
            GetFileInformationByHandle=lambda _: (attrs,),
            FILE_SHARE_READ=1,
            FILE_SHARE_WRITE=2,
            FILE_SHARE_DELETE=4,
            OPEN_EXISTING=3,
            FILE_FLAG_BACKUP_SEMANTICS=0x02000000,
            FILE_FLAG_OPEN_REPARSE_POINT=0x00200000,
        ),
    )
    monkeypatch.setitem(sys.modules, "win32api", SimpleNamespace(GetCurrentProcess=lambda: 10))
    monkeypatch.setitem(
        sys.modules,
        "win32security",
        SimpleNamespace(
            GetSecurityInfo=read_descriptor,
            SE_FILE_OBJECT=1,
            OWNER_SECURITY_INFORMATION=1,
            DACL_SECURITY_INFORMATION=4,
            ConvertSidToStringSid=lambda s: s,
            OpenProcessToken=lambda *_: _Handle("token", events),
            GetTokenInformation=lambda *_: (_USER, 0),
            TokenUser=1,
        ),
    )
    return events


def test_windows_verifier_uses_read_control_and_releases_handles(monkeypatch, tmp_path):
    events = _mock_native(monkeypatch)
    private_state.assert_private_state_path(tmp_path, directory=True)
    assert events == ["opened", "file-closed", "token-closed"]


def test_windows_reparse_or_untrusted_dacl_rejected_without_permission_changes(
    monkeypatch, tmp_path
):
    events = _mock_native(
        monkeypatch, attrs=stat.FILE_ATTRIBUTE_DIRECTORY | stat.FILE_ATTRIBUTE_REPARSE_POINT
    )
    with pytest.raises(private_state.PrivateStateError, match="private Windows state"):
        private_state.assert_private_state_path(tmp_path, directory=True)
    assert events == ["opened", "file-closed"]
    events = _mock_native(monkeypatch, entries=None)
    with pytest.raises(private_state.PrivateStateError):
        private_state.assert_private_state_path(tmp_path, directory=True)
    assert events == ["opened", "file-closed", "token-closed"]


def test_windows_missing_native_bindings_fail_without_leaking_path(monkeypatch, tmp_path):
    monkeypatch.setattr(private_state, "_IS_WINDOWS", True)
    monkeypatch.setitem(sys.modules, "win32api", None)
    with pytest.raises(private_state.PrivateStateError) as error:
        private_state.assert_private_state_path(tmp_path, directory=True)
    assert str(tmp_path) not in str(error.value)


def test_only_drive_letter_roots_can_pass_the_native_metadata_gate():
    assert private_state._has_local_drive_letter(PureWindowsPath("C:/profile/private"))
    assert not private_state._has_local_drive_letter(PureWindowsPath("//remote/share/private"))
    assert not private_state._has_local_drive_letter(PureWindowsPath("C:relative"))
    assert not private_state._has_local_drive_letter(PureWindowsPath("//?/C:/device/path"))


def test_state_startup_checks_existing_db_and_sidecars_before_opening(monkeypatch, tmp_path):
    root = tmp_path / "state"
    root.mkdir(0o700)
    tracked = ("memory.sqlite", "memory.sqlite-wal", "memory.sqlite-shm", "audit.sqlite-journal")
    for name in tracked:
        (root / name).touch(0o600)
    seen = []
    monkeypatch.setattr(
        private_state, "assert_private_state_path", lambda path, **_: seen.append(path)
    )
    monkeypatch.setattr(private_state, "assert_local_state_location", lambda _: None)
    assert _data_directory(root) == root
    expected = {root, *(root / name for name in tracked)}
    if os.name == "nt":
        expected.add(root.parent)
    assert set(seen) == expected


def test_fresh_clone_creates_private_runtime_and_data_dirs_even_under_normal_parent():
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory(prefix="live-ai-fresh-clone-") as raw:
        clone_root = Path(raw)
        data_dir = ensure_private_runtime_dirs(clone_root)
        runtime_dir = clone_root / ".runtime"
        assert data_dir == (runtime_dir / "data").resolve()
        private_state.assert_private_state_path(runtime_dir, directory=True, creates_subdirectories=True)
        private_state.assert_private_state_path(data_dir, directory=True, creates_subdirectories=True)
        # Re-running on an already initialized checkout stays idempotent.
        assert ensure_private_runtime_dirs(clone_root) == data_dir


def test_existing_unverified_runtime_dir_is_rejected_not_repaired(monkeypatch, tmp_path):
    runtime_dir = tmp_path / ".runtime"
    runtime_dir.mkdir()
    monkeypatch.setattr(
        private_state,
        "assert_private_state_path",
        lambda *_a, **_kw: (_ for _ in ()).throw(private_state.PrivateStateError("broad acl")),
    )
    with pytest.raises(private_state.PrivateStateError):
        ensure_private_runtime_dirs(tmp_path)
