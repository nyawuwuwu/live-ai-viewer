"""Verify private local state and create new private directories without changing existing ACLs."""

from __future__ import annotations

import os
import re
import secrets
import stat
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path, PurePath
from typing import Any

_IS_WINDOWS = sys.platform == "win32"
_SYSTEM = "S-1-5-18"
_ADMINISTRATORS = "S-1-5-32-544"

# Win32 ACCESS_ALLOWED/DENIED_ACE_TYPE and ACE_HEADER inheritance flags.
_ALLOW = 0
_DENY = 1
_OBJECT_INHERIT = 0x01
_CONTAINER_INHERIT = 0x02
_NO_PROPAGATE = 0x04
_INHERIT_ONLY = 0x08
_MAX_ACES = 512

_ACE = tuple[int, int, int, str]


class PrivateStateError(ValueError):
    """The selected path could not be verified without changing permissions."""


def _allows_private_use(
    *,
    current_user: str,
    owner: str,
    aces: Sequence[_ACE] | None,
    directory: bool,
    creates_subdirectories: bool = False,
) -> bool:
    """Conservative policy over the owner and a snapshot of the effective DACL."""
    approved = {current_user, _SYSTEM, _ADMINISTRATORS}
    if not current_user.startswith("S-1-") or owner not in approved or not aces:
        return False
    if len(aces) > _MAX_ACES:
        return False
    actor_allow = inherits_files = inherits_dirs = False
    for kind, flags, mask, sid in aces:
        if kind not in {_ALLOW, _DENY} or not sid.startswith("S-1-"):
            return False
        if not 0 <= flags <= 0xFF or not -(2**31) <= mask < (2**32):
            return False
        if kind == _DENY or mask == 0:
            continue
        applies = not flags & _INHERIT_ONLY
        reaches_file = bool(directory and flags & _OBJECT_INHERIT)
        reaches_dir = bool(directory and flags & _CONTAINER_INHERIT)
        # Inherit-only on a directory still matters for protected files created
        # later. A deny ACE never justifies a broad allow; reject rather than
        # predicting access from ACE order, group membership or conditions.
        if (applies or reaches_file or reaches_dir) and sid not in approved:
            return False
        if sid == current_user:
            actor_allow |= applies
            inherits_files |= reaches_file and (
                not creates_subdirectories or not flags & _NO_PROPAGATE
            )
            inherits_dirs |= reaches_dir and not flags & _NO_PROPAGATE
    # Prevent a newly created file falling back to an unchecked process-default
    # DACL. Some access is enough here; Windows independently enforces actual
    # permission to open, create or modify the object.
    return (
        actor_allow
        and (not directory or inherits_files)
        and (not creates_subdirectories or inherits_dirs)
    )


@contextmanager
def _closed_handle(handle: Any) -> Iterator[Any]:
    try:
        yield handle
    finally:
        # pywin32 PyHANDLE's public method is spelled Close (not file.close).
        handle.Close()


def _has_local_drive_letter(path: PurePath) -> bool:
    return re.fullmatch(r"[A-Za-z]:\\", path.anchor) is not None


def _checked_windows_location(path: Path) -> Path:
    import win32file

    if path.drive and not path.is_absolute():
        raise ValueError("drive-relative state pathname")
    absolute = path.absolute()
    if ".." in absolute.parts or not _has_local_drive_letter(absolute):
        raise ValueError("expected a local drive letter")
    if win32file.GetDriveType(absolute.anchor) != win32file.DRIVE_FIXED:
        raise ValueError("not a local fixed volume")

    # Inspect one component at a time, so even a named ancestor reparse point
    # cannot route a later metadata check to a sync or network destination.
    prefix = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        prefix /= part
        try:
            attrs = prefix.lstat().st_file_attributes
        except FileNotFoundError:
            break
        if attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("reparse state pathname")
    return absolute


def assert_local_state_location(path: Path) -> None:
    """Windows preflight before reading metadata or creating a directory."""
    if _IS_WINDOWS:
        try:
            _checked_windows_location(path)
        except Exception:
            raise PrivateStateError("state requires a local fixed Windows drive") from None


def _windows_acl(path: Path, *, directory: bool) -> tuple[str, str, list[_ACE] | None]:
    # These native bindings are optional for non-Windows installs only. On
    # Windows an import/open/descriptor failure must not fall back to st_mode.
    import ntsecuritycon
    import win32api
    import win32file
    import win32security

    absolute = _checked_windows_location(path)

    # Open only to inspect state. Pin the queried object to a native handle and
    # reject any reparse point so the final component isn't silently followed.
    with _closed_handle(
        win32file.CreateFile(
            str(absolute),
            ntsecuritycon.READ_CONTROL | ntsecuritycon.FILE_READ_ATTRIBUTES,
            win32file.FILE_SHARE_READ | win32file.FILE_SHARE_WRITE | win32file.FILE_SHARE_DELETE,
            None,
            win32file.OPEN_EXISTING,
            win32file.FILE_FLAG_BACKUP_SEMANTICS | win32file.FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
    ) as native:
        attrs = win32file.GetFileInformationByHandle(native)[0]
        if attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("reparse state path")
        if bool(attrs & stat.FILE_ATTRIBUTE_DIRECTORY) != directory:
            raise ValueError("unexpected state object kind")
        descriptor = win32security.GetSecurityInfo(
            native,
            win32security.SE_FILE_OBJECT,
            win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION,
        )
        owner = win32security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner())
        dacl = descriptor.GetSecurityDescriptorDacl()
        aces = None
        if dacl is not None:
            count = dacl.GetAceCount()
            if not 0 <= count <= _MAX_ACES:
                raise ValueError("invalid DACL size")
            aces = []
            for i in range(count):
                (kind, flags), mask, sid = dacl.GetAce(i)
                aces.append((kind, flags, mask, win32security.ConvertSidToStringSid(sid)))

    with _closed_handle(
        win32security.OpenProcessToken(
            win32api.GetCurrentProcess(),
            ntsecuritycon.TOKEN_QUERY,
        )
    ) as token:
        user = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        current_user = win32security.ConvertSidToStringSid(user)
    return current_user, owner, aces


def assert_private_state_path(
    path: Path,
    *,
    directory: bool,
    creates_subdirectories: bool = False,
) -> None:
    """Fail closed on unverified Windows paths; callers retain POSIX mode checks."""
    if not _IS_WINDOWS:
        return
    try:
        current_user, owner, aces = _windows_acl(path, directory=directory)
        allowed = _allows_private_use(
            current_user=current_user,
            owner=owner,
            aces=aces,
            directory=directory,
            creates_subdirectories=creates_subdirectories,
        )
        if allowed:
            return
    except Exception:
        # Native errors may embed paths/account details. Never echo them; no
        # broad fallback, chmod, or best-effort write is allowed.
        pass
    raise PrivateStateError(
        "private Windows state could not be verified; use a current-user local data directory"
    )


def create_private_directory(path: Path) -> None:
    """Exclusively create a new directory. Never repair an existing object."""
    if not _IS_WINDOWS:
        path.mkdir(mode=0o700)
        return
    assert_local_state_location(path)
    try:
        import ntsecuritycon
        import pywintypes
        import win32api
        import win32file
        import win32security

        with _closed_handle(win32security.OpenProcessToken(
            win32api.GetCurrentProcess(), ntsecuritycon.TOKEN_QUERY,
        )) as token:
            user = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
            sid = win32security.ConvertSidToStringSid(user)
        attrs = pywintypes.SECURITY_ATTRIBUTES()
        attrs.SECURITY_DESCRIPTOR = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
            f"D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{sid})",
            win32security.SDDL_REVISION_1,
        )
        win32file.CreateDirectory(str(path.absolute()), attrs)
    except Exception:
        raise PrivateStateError("private directory creation failed") from None
    assert_private_state_path(path, directory=True, creates_subdirectories=True)


def require_private_artifact(path: Path, *, directory: bool) -> None:
    """Accept only the expected local object; never follow links or fix permissions."""
    assert_local_state_location(path)
    if path.resolve(strict=True) != path.absolute():
        raise PrivateStateError("linked private state")
    meta = path.lstat()
    expected = stat.S_ISDIR(meta.st_mode) if directory else stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1
    if not expected or (not _IS_WINDOWS and (meta.st_uid != os.getuid() or meta.st_mode & 0o077)):
        raise PrivateStateError("unverified private state")
    assert_private_state_path(path, directory=directory)


def ensure_private_directory(path: Path) -> None:
    """Create only a missing child; an existing directory is verified, never repaired."""
    assert_local_state_location(path)
    try:
        path.lstat()
    except FileNotFoundError:
        if path.parent.resolve(strict=True) != path.parent.absolute():
            raise PrivateStateError("linked private state")
        create_private_directory(path)
    require_private_artifact(path, directory=True)


def write_private_file_atomic(path: Path, data: bytes) -> None:
    """Write through a new owner-only file and return only after validating publication."""
    require_private_artifact(path.parent, directory=True)
    try:
        path.lstat()
    except FileNotFoundError:
        pass
    else:
        require_private_artifact(path, directory=False)
    temp = path.with_name(f".{path.name}-{secrets.token_hex(12)}.tmp")
    owned = False
    try:
        with open(temp, "xb", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
            owned = True
            require_private_artifact(temp, directory=False)
            f.write(data)
        require_private_artifact(temp, directory=False)
        temp.replace(path)
        owned = False
        try:
            require_private_artifact(path, directory=False)
        except (OSError, ValueError, RuntimeError):
            with suppress(OSError):
                path.unlink(missing_ok=True)
            raise
    finally:
        if owned:
            with suppress(OSError):
                temp.unlink(missing_ok=True)
