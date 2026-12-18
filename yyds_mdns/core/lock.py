# -*- coding:utf-8 -*-

"""
Multi-worker process lock to prevent duplicate mDNS broadcasts.
"""

import hashlib
import os
import re
import sys
import tempfile
from typing import Any, Optional

fcntl: Optional[Any]
try:
    import fcntl as _fcntl

    fcntl = _fcntl
except ImportError:
    fcntl = None

msvcrt: Optional[Any]
try:
    import msvcrt as _msvcrt

    msvcrt = _msvcrt
except ImportError:
    msvcrt = None


def _short_key_hash(key: str) -> str:
    """Deterministic FIPS-safe 8-char hex hash to prevent filename collisions and length overflows."""
    data = key.encode("utf-8", errors="replace")
    try:
        return hashlib.md5(data, usedforsecurity=False).hexdigest()[:8]
    except TypeError:
        return hashlib.md5(data).hexdigest()[:8]


def _get_user_scope() -> str:
    """Return user-scoped token to avoid cross-user /tmp permission collisions."""
    if hasattr(os, "geteuid"):
        return str(os.geteuid())
    user = os.environ.get("USERNAME") or os.environ.get("USER") or "default"
    sanitized = "".join(c if c.isascii() and c.isalnum() else "_" for c in user).strip(
        "_"
    )
    if not sanitized or sanitized != user:
        return f"{sanitized or 'u'}_{_short_key_hash(user)}"
    return sanitized


class WorkerLock:
    """
    Lightweight cross-process lock.
    Ensures that under multi-worker deployment (e.g. uvicorn --workers 4),
    only the primary worker registers the mDNS service.

    Safety guarantees:
    - Scoped per OS user to avoid multi-user /tmp EACCES permission collisions.
    - Uses ASCII prefix + hash suffix to prevent collisions (e.g. `my.app` vs `my_app`) and 255B path limits.
    - Does not unlink the lockfile after unlock, avoiding the POSIX flock+unlink inode race.
    - Seeks to byte 0 before Windows msvcrt unlock so byte-range lock releases cleanly.
    - Tracks owner PID so forked children close inherited FDs without unlocking parent's flock.
    """

    def __init__(self, key: str):
        safe_prefix = re.sub(r"[^a-zA-Z0-9_-]+", "_", key).strip("_")[:48] or "svc"
        key_hash = _short_key_hash(key)
        user_scope = _get_user_scope()
        self.lock_file_path = os.path.join(
            tempfile.gettempdir(),
            f"yyds_mdns_{user_scope}_{safe_prefix}_{key_hash}.lock",
        )
        self._fd: Optional[int] = None
        self._is_locked = False
        self._owner_pid: Optional[int] = None

    def _reset_if_forked(self) -> None:
        """If inherited across os.fork(), close duplicated FD without releasing parent's flock."""
        if self._owner_pid is not None and self._owner_pid != os.getpid():
            if self._fd is not None:
                try:
                    os.close(self._fd)
                except OSError:
                    pass
            self._fd = None
            self._is_locked = False
            self._owner_pid = None

    def acquire(self) -> bool:
        """
        Attempt non-blocking lock acquisition.
        Returns True if acquired, False if already held by another worker/process.
        """
        self._reset_if_forked()
        if self._is_locked and self._owner_pid == os.getpid():
            return True

        fd: Optional[int] = None
        open_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(self.lock_file_path, open_flags, 0o600)
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            elif sys.platform == "win32" and msvcrt is not None:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

            # Truncate and write current PID into lock file for diagnostics
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                os.ftruncate(fd, 0)
                os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
            except OSError:
                pass

            self._fd = fd
            self._is_locked = True
            self._owner_pid = os.getpid()
            return True
        except (OSError, IOError):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            self._fd = None
            self._is_locked = False
            self._owner_pid = None
            return False

    def release(self) -> None:
        """Release lock and clean up file descriptor safely (fork-aware)."""
        if not self._is_locked or self._fd is None:
            return

        is_owner = self._owner_pid == os.getpid()
        if is_owner:
            try:
                if fcntl is not None:
                    fcntl.flock(self._fd, fcntl.LOCK_UN)
                elif sys.platform == "win32" and msvcrt is not None:
                    os.lseek(self._fd, 0, os.SEEK_SET)
                    msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass

        try:
            os.close(self._fd)
        except OSError:
            pass
        self._fd = None
        self._is_locked = False
        self._owner_pid = None

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.release()
