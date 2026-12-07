"""One lab, one process: the lock on a lab's state directory.

The emergency-stop latch, the device locks, the rate limits, the pending
approvals and the head of the audit chain live in the memory of the process
that runs the lab.  A second process on the same lab - an operator's script,
a second chat client that starts a server of its own - would have its own
copy of each: it would not see a stop that the first one latched, could
command a device that the first one is in the middle of using, and would
fork the audit chain.  So the lab takes an exclusive lock on a file in its
state directory when it starts and keeps it until it is closed, and a second
process is refused with a message that says who holds the lab.  Everything
else has to talk to that process (its console, its MCP endpoint).

The lock is advisory (``flock`` on POSIX, ``msvcrt.locking`` on Windows): it
keeps labmux processes apart, not a program that ignores it.  It belongs to
the open file, so it is released when the process ends, however it ends, and
a lock file left behind by a crash holds nobody up.  The file itself is never
removed - removing it would let two processes lock two different files of the
same name.

The Windows branch runs in the CI's Windows job; it has not been run on a lab computer.

The state directory holds what decides whether the lab may act - the
emergency-stop latch, the audit log, this lock and, written by the command
line, the console's address and operator token.  Whoever can write there can
replace them.  So it is created private (:func:`private_dir`: ``0700``), the
files in it are created ``0600`` (:func:`private_file`), and a directory that
already exists and that others can write is reported (:func:`exposure`) - it
is left as it is, because it is the operator's.  The modes are POSIX ones;
on Windows the directory inherits the permissions of where it is created.
"""

from __future__ import annotations

import contextlib
import errno
import os
import stat
import sys
from pathlib import Path

from labmux.errors import ConfigurationError

__all__ = ["ProcessLock", "exposure", "private_dir", "private_file"]


def private_dir(path: str | os.PathLike[str]) -> Path:
    """Create the directory ``path`` (and missing parents) for state only this account may change.

    Every directory this creates - ``path`` and each missing parent - gets
    mode ``0700``, whatever the process's umask (POSIX).  A directory that
    exists, ``path`` or a parent, is not changed (see :func:`exposure`) -
    also one that another process creates in the meantime.  Raises
    :class:`OSError` as ``pathlib.Path.mkdir(parents=True, exist_ok=True)``
    does on POSIX: :class:`FileExistsError` if ``path`` exists but is not a
    directory, :class:`NotADirectoryError` if a parent is not one - the
    latter on Windows too, which reports it as a path that cannot be found.
    """
    directory = Path(path)
    missing: list[Path] = []
    current = directory
    while not os.path.lexists(current) and current.parent != current:
        missing.append(current)
        current = current.parent
    for created in reversed(missing):  # from the top down
        try:
            os.mkdir(created, 0o700)
        except FileExistsError:
            continue  # somebody else's, made in the meantime: left as it is (checked below)
        except FileNotFoundError:
            # Windows says "path not found" when a parent is a file; say what is wrong, as POSIX does.
            if os.path.lexists(created.parent) and not os.path.isdir(created.parent):
                raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(created)) from None
            raise
        if os.name == "posix":
            os.chmod(created, 0o700)  # the mode itself, not what the umask leaves of it
    if not directory.is_dir():
        raise FileExistsError(errno.EEXIST, "exists and is not a directory", str(directory))
    return directory


def private_file(path: str | os.PathLike[str], flags: int = os.O_WRONLY | os.O_TRUNC) -> int:
    """Open ``path`` for writing, creating it with mode ``0600``; returns the file descriptor.

    ``O_CREAT`` is added to ``flags``.  A file that exists keeps its mode.
    Its directory is not created: use :func:`private_dir` first.
    """
    return os.open(path, flags | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)


def exposure(path: str | os.PathLike[str]) -> str | None:
    """Who else can write the state directory ``path``, as a warning; ``None`` if nobody (or not POSIX).

    Whoever can write the directory can replace the emergency-stop state,
    the audit log and the console's address with its token.
    """
    if os.name != "posix":
        return None
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return None
    if not mode & (stat.S_IWGRP | stat.S_IWOTH):
        return None
    if mode & stat.S_IWOTH:
        who = "anyone on this computer"
    else:
        who = f"anyone in group {_group_name(path)}"
    return (
        f"The lab's state directory {path} can be written by others: {who} can replace the "
        "emergency-stop state and the console address (and the audit log and the lock kept there). "
        f"Make it private: chmod 700 '{path}'."
    )


def _group_name(path: str | os.PathLike[str]) -> str:
    gid = os.stat(path).st_gid
    try:
        import grp

        return grp.getgrgid(gid).gr_name
    except (ImportError, KeyError):
        return str(gid)


#: Where the lock sits in the file on Windows, whose locks keep other
#: processes from reading the locked bytes: past the text that names the holder.
_WINDOWS_LOCK_OFFSET = 4096


class ProcessLock:
    """An exclusive lock on ``path``, held by at most one process (and one object) at a time.

    The file holds the process id of whoever has the lock, so that a refusal
    can say who that is.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self) -> None:
        """Take the lock, or raise :class:`~labmux.errors.ConfigurationError` saying who has it.

        Does not wait.  Taking a lock that this object already holds does nothing.
        """
        if self._fd is not None:
            return
        try:
            private_dir(self.path.parent)
            fd = private_file(self.path, os.O_RDWR)
        except OSError as exc:
            raise ConfigurationError(
                f"cannot use the lab's state directory {self.path.parent}: {type(exc).__name__}: {exc}",
                hint="The lab keeps its emergency-stop latch and its lock there; the account that "
                "runs labmux must be able to create and write files in it.",
            ) from exc
        try:
            _lock(fd)
        except OSError as exc:
            holder = _read_pid(fd)
            os.close(fd)
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK):
                raise ConfigurationError(
                    f"cannot lock {self.path}: {type(exc).__name__}: {exc}",
                    hint="The state directory must be on a file system that supports file locks "
                    "(a local disk rather than a network share).",
                ) from exc
            who = f"pid {holder}" if holder else "its pid could not be read"
            if holder == os.getpid():
                who += ", which is this process: a Lab object that was started and not closed"
            raise ConfigurationError(
                f"this lab is already being operated by another labmux process ({who}; lock file {self.path})",
                hint="One lab is operated by one process: its emergency stop, its device locks and "
                "its audit log live there. Talk to that process - its console, or its MCP endpoint - "
                "instead of opening the lab a second time, or stop it first.",
            ) from None
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass  # the lock is what counts; the pid is for the message of whoever is refused
        self._fd = fd

    def release(self) -> None:
        """Give the lock back.  Does nothing if it is not held."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        with contextlib.suppress(OSError):
            os.ftruncate(fd, 0)  # nobody holds it now: leave no stale pid behind
        with contextlib.suppress(OSError):
            _unlock(fd)
        with contextlib.suppress(OSError):
            os.close(fd)


def _read_pid(fd: int) -> int | None:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        text = os.read(fd, 32).decode("ascii", "replace").strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


if sys.platform == "win32":
    import msvcrt

    def _lock(fd: int) -> None:
        os.lseek(fd, _WINDOWS_LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, _WINDOWS_LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)
