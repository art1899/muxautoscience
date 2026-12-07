"""The emergency-stop latch.

Anyone - a model, a script, an operator - can engage it.  Only a human
operator can release it: the model-facing tools have no reset.  While it is
engaged the lab refuses every command that acts on hardware; reading state
still works, so that the situation can be assessed.

The latch is written to disk, so restarting the software does not release it.
The file is read to fail safe: only a file that says in so many words that the
stop is not engaged (``{"engaged": false}``) leaves it released.  A file that
cannot be read, is not JSON or says anything else means *engaged* - never a
traceback at start-up.  The file is kept whether the stop is engaged or not,
so a file that is missing where there should be one is an anomaly; the lab
then asks its audit log (see ``Lab``), because deleting a file must not be a
way to release a stop that only a person may release.  Releasing writes the
file first and the memory second: a release that cannot be saved does not
happen.  Engaging is never held up by the disk, and an engaged latch that
cannot be written as a new file - a full disk - is written over the old file
in place or, failing that, the old file is emptied, which reads as engaged.

.. important::
   This is a *software* stop.  It asks each instrument to go to its safe
   state over the same link that may be the thing that failed.  Every lab
   needs hardware emergency stops and instruments with their own interlocks;
   this latch is an addition to them, never a replacement.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import stat
import time
from pathlib import Path
from typing import Any

from labmux.errors import LabmuxError
from labmux.safety.lock import private_dir, private_file

__all__ = ["EmergencyStop", "utc_text"]

_UNREADABLE = "emergency-stop state file is unreadable"
#: The file the lab writes is a few hundred bytes; anything much larger is not it.
_MAX_FILE_BYTES = 64 * 1024


def _read_bounded(path: Path) -> bytes:
    """The bytes of ``path`` if it is a regular file of sensible size; else ``ValueError``.

    A named pipe would block the read forever, a device such as ``/dev/zero``
    would never end: either would hang the lab where it must come up stopped.
    ``FileNotFoundError`` if there is nothing at ``path``.
    """
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    with open(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a regular file")
        data = f.read(_MAX_FILE_BYTES + 1)
    if len(data) > _MAX_FILE_BYTES:
        raise ValueError("too large")
    return data


def utc_text(epoch: float) -> str:
    """Seconds since the epoch as an ISO 8601 UTC time a person (or a model) can read."""
    from datetime import UTC, datetime

    try:
        return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return ""


class EmergencyStop:
    """The latch, in memory and - given a ``state_file`` - on disk.

    :param state_file: where the latch is kept across restarts.  ``None``:
        in memory only.
    """

    def __init__(self, state_file: str | os.PathLike[str] | None = None) -> None:
        self._file = Path(state_file) if state_file is not None else None
        self.engaged = False
        self.reason = ""
        self.engaged_by = ""
        self.engaged_at: float | None = None
        #: Set when the latch could not be written to disk: it holds in memory
        #: only and would be lost on restart - unless :attr:`survives_restart`
        #: says that it was kept on disk without its reason.
        self.persist_error: str | None = None
        self._reason_lost = False
        #: The latch has a state file and it was not there when last looked for.
        self.file_missing = False
        self.load()

    def load(self) -> None:
        """Read the state file (again).  This can engage the latch, never release it.

        Called at construction, and by the lab once it holds the lock on its
        state directory - what was read before that may be out of date.
        """
        self.file_missing = False
        if self._file is None:
            return
        try:
            data = json.loads(_read_bounded(self._file))
        except FileNotFoundError:
            self.file_missing = True
            return
        except (OSError, ValueError):  # unreadable, not a file, too large, not UTF-8, not JSON
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("engaged"), bool):
            # A state file that cannot be understood must fail safe.
            data = {"engaged": True, "reason": _UNREADABLE}
        if not data["engaged"] or self.engaged:
            return  # what is latched in memory stays as it is
        at = data.get("engaged_at")
        try:
            at = float(at) if not isinstance(at, bool) and isinstance(at, (int, float)) else None
        except OverflowError:  # a whole number beyond floats
            at = None
        if at is not None and not math.isfinite(at):
            at = None
        # Bounded: what the file says is shown to operators and to the model, whoever wrote it.
        self.restore(str(data.get("reason", ""))[:500], str(data.get("engaged_by", ""))[:200], at)

    def restore(self, reason: str, actor: str, at: float | None) -> None:
        """Engage the latch as something that was found, not asked for just now.

        In memory only: :meth:`persist` writes it once the lab holds its
        state directory.
        """
        self.engaged = True
        self.reason = reason
        self.engaged_by = actor
        self.engaged_at = at

    def persist(self) -> None:
        """Write the state file as the latch is now, engaged or not.

        The lab calls this when it has taken its state directory, so that the
        file is always there.  Never raises: a failure is kept in
        :attr:`persist_error`.
        """
        try:
            self.persist_error = self._save()
        except Exception as exc:
            self.persist_error = f"{type(exc).__name__}: {exc}"

    def engage(self, reason: str, actor: str, *, persist: bool = True) -> bool:
        """Latch the stop.  Returns ``True`` if it was not engaged before.

        Never raises: if the latch cannot be written to disk (full or
        read-only disk, or anything else that goes wrong with the file) it
        still holds in memory, and the problem is kept in
        :attr:`persist_error` for the caller to report.  A stop must not be
        prevented by a failing disk.

        :param persist: ``False`` latches in memory only and leaves the file
            to a later :meth:`persist` - the emergency stop gets the stops of
            the devices under way before it waits for a disk.
        """
        newly = not self.engaged
        if newly:
            self.engaged = True
            self.reason = reason
            self.engaged_by = actor
            self.engaged_at = time.time()
        if persist and (newly or self.persist_error):
            try:
                self.persist_error = self._save()
            except Exception as exc:  # whatever it is, the latch holds in memory
                self.persist_error = f"{type(exc).__name__}: {exc}"
        return newly

    def reset(self) -> None:
        """Release the latch.  Callers must have established that a human asked for this.

        The state file is written first.  If that fails the latch stays
        engaged, in memory as on disk, and :class:`~labmux.errors.LabmuxError`
        is raised: a release that a restart would undo is not a release.
        """
        try:
            self._save({"engaged": False})
        except Exception as exc:
            raise LabmuxError(
                "the emergency stop could not be released, because its state file cannot be "
                f"written ({type(exc).__name__}: {exc}); it stays engaged",
                hint=f"Make {self._file} writable (disk full? permissions?), then reset again.",
            ) from exc
        self.engaged = False
        self.reason = ""
        self.engaged_by = ""
        self.engaged_at = None
        self.persist_error = None

    def to_dict(self) -> dict[str, Any]:
        """The state of the latch; ``"persistent": False`` if it has no file and lives in memory only."""
        out: dict[str, Any] = {"engaged": False}
        if self._file is None:
            out["persistent"] = False
        if not self.engaged:
            return out
        out |= {
            "engaged": True,
            "reason": self.reason,
            "engaged_by": self.engaged_by,
            "engaged_at": self.engaged_at,
        }
        if self.engaged_at is not None:
            # Seconds since the epoch are for programs; a reader gets the time and how long ago.
            out["engaged_at_utc"] = utc_text(self.engaged_at)
            out["engaged_s_ago"] = round(max(0.0, time.time() - self.engaged_at), 1)
        if self.persist_error and self.survives_restart:
            out["warning"] = f"the stop was saved to disk only in part: {self.persist_error}"
        elif self.persist_error:
            out["warning"] = (
                "the stop could not be saved to disk and will not survive a restart of "
                f"labmux: {self.persist_error}"
            )
        return out

    @property
    def survives_restart(self) -> bool:
        """Whether a restart of labmux would find the latch as it is now.

        ``False`` only while :attr:`persist_error` says the latch could not be
        saved at all.  An engaged latch saved only as an empty state file (see
        :meth:`_save`) survives a restart without its reason.
        """
        return self.persist_error is None or self._reason_lost

    def _save(self, state: dict[str, Any] | None = None) -> str | None:
        """Write ``state`` (default: the latch as it is) to the state file, replacing it whole.

        Returns ``None`` when it was saved whole.  An *engaged* latch whose
        file cannot be replaced - on a full disk the new file is what fails -
        is not given up: it is written over the existing file in place, which
        needs no new disk space; failing that, the existing file is cut to
        zero bytes, which :meth:`load` reads as engaged.  The latch then holds
        across a restart without its reason, and the returned text says so.
        Raises :class:`OSError` only when none of that worked.  A release is
        saved whole or not at all.
        """
        self._reason_lost = False
        if self._file is None:
            return None
        if state is None:
            state = {"engaged": False}
            if self.engaged:
                state = {
                    "engaged": True,
                    "reason": self.reason,
                    "engaged_by": self.engaged_by,
                    "engaged_at": self.engaged_at,
                }
        text = json.dumps(state)
        try:
            private_dir(self._file.parent)
            temporary = self._file.with_suffix(self._file.suffix + ".tmp")
            # Created 0600 in a 0700 directory: only this account may change the latch.  Created
            # afresh: one left behind by an earlier run would keep its mode (and could be a link).
            with contextlib.suppress(FileNotFoundError):
                temporary.unlink()
            with os.fdopen(private_file(temporary, os.O_WRONLY | os.O_EXCL), "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                with contextlib.suppress(OSError):
                    os.fsync(handle.fileno())
            os.replace(temporary, self._file)
        except OSError as exc:
            if state.get("engaged") is not True:
                raise
            return self._save_engaged_in_place(text, exc)
        self.file_missing = False
        return None

    def _save_engaged_in_place(self, text: str, cause: OSError) -> str | None:
        """Keep an engaged latch on disk when a new file cannot be written (see :meth:`_save`)."""
        assert self._file is not None
        data = text.encode("utf-8")
        with contextlib.suppress(OSError):
            # Not created and not truncated on opening: the blocks the file has are reused.
            fd = os.open(self._file, os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
            try:
                done = 0
                while done < len(data):
                    done += os.write(fd, data[done:])
                os.ftruncate(fd, len(data))
                with contextlib.suppress(OSError):
                    os.fsync(fd)
            finally:
                os.close(fd)
            self.file_missing = False
            return None
        try:
            os.truncate(self._file, 0)  # needs no space; read back as engaged (not understood)
        except OSError:
            raise cause from None
        self.file_missing = False
        self._reason_lost = True
        return (
            f"{type(cause).__name__}: {cause}; only an empty state file could be left, which a restart "
            "reads as engaged: the stop will hold across a restart of labmux, but its reason, who "
            "engaged it and when could not be saved"
        )
