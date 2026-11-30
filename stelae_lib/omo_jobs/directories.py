"""Directory selections and the corresponding private runner profiles."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Final, TypedDict

from stelae_lib.config_overlays import config_home, state_home

ALIAS_PATTERN: Final = r"^[a-z][a-z0-9-]{0,31}$"
_ALIAS_BYTES: Final = 16_384


class DirectoryScope(TypedDict):
    cwd: str
    device: int
    inode: int


def is_alias(selection: str) -> bool:
    return re.fullmatch(ALIAS_PATTERN, selection) is not None


def state_root() -> Path:
    """Accept an existing readable Stelae state root, but not an alterable one."""
    from .mailbox import Refusal

    root = state_home()
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise Refusal("unsafe_local_state")
    return root


def _alias_path(alias: str) -> str | None:
    from .mailbox import Refusal, private_dir

    try:
        base = private_dir(state_root() / "omo-local")
        private_dir(base / alias)
    except FileNotFoundError:
        pass
    else:
        # Enrolled scratch aliases take precedence over the optional overlay.
        return None
    aliases = config_home() / "omo-workspaces.json"
    try:
        fd = os.open(aliases, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise Refusal("unknown_workspace") from None
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.ELOOP}:
            raise Refusal("unsafe_alias_config") from None
        raise
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > _ALIAS_BYTES):
            raise Refusal("unsafe_alias_config")
        raw = stream.read(_ALIAS_BYTES + 1)
    if len(raw) > _ALIAS_BYTES:
        raise Refusal("unsafe_alias_config")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise Refusal("unsafe_alias_config") from None
    if not isinstance(data, dict) or not isinstance(data.get(alias), str):
        raise Refusal("unknown_workspace")
    return data[alias]


def directory(selection: str) -> Path | None:
    """Resolve a directory or return None for an enrolled scratch alias."""
    from .mailbox import Refusal

    path = _alias_path(selection) if is_alias(selection) else selection
    if path is None:
        return None
    if "\0" in path or not (path.startswith(("/", "~/")) or path == "~"):
        raise Refusal("invalid_directory")
    try:
        target = Path(path).expanduser().resolve(strict=True)
        if target.is_dir():
            return target
    except (OSError, RuntimeError, UnicodeError):
        raise Refusal("invalid_directory") from None
    raise Refusal("invalid_directory")


def profile(target: Path, *, create: bool = False) -> Path:
    from .mailbox import mailbox, private_dir

    base = private_dir(state_root() / "omo-directories", create=create)
    key = hashlib.sha256(os.fsencode(target)).hexdigest()
    root = private_dir(base / key, create=create)
    for name in ("workspace", "home", "agent"):
        private_dir(root / name, create=create)
    if create:
        # Every submitter verifies initialization under the same SQLite write lock.
        with mailbox(root, initialize=True):
            pass
    return root


def directory_scope(cwd: Path) -> DirectoryScope:
    from .mailbox import Refusal

    try:
        info = cwd.stat()
    except OSError:
        raise Refusal("invalid_directory") from None
    if not stat.S_ISDIR(info.st_mode):
        raise Refusal("invalid_directory")
    return DirectoryScope(cwd=str(cwd), device=info.st_dev, inode=info.st_ino)


def scope(selection: str) -> DirectoryScope:
    from .mailbox import workspace

    target = directory(selection)
    return directory_scope(target if target is not None else workspace(selection) / "workspace")
