"""The audit log: an append-only, tamper-evident record of everything asked of the lab.

Every request, every safety decision, every human approval and every outcome
is written as one JSON line.  Each record carries the SHA-256 of the previous
one, so removing or editing a line breaks the chain and
``labmux audit verify`` reports where.

A hash chain alone cannot show that records were cut off the *end* of the
file, and it does not stop someone who can rewrite the whole file.  For that
the log can write *anchors* - the sequence number and hash of its newest
record - to a second file, which should live somewhere the account running
labmux cannot quietly rewrite (another volume, a write-once share, a printer).
Verification against the anchors then detects truncation and wholesale
replacement.  The log is tamper-*evident*, never tamper-proof.

The writer keeps the chain whole through the things that go wrong in
practice.  A record is part of the chain only once its line is on disk: a
write that fails (a full disk, an I/O error) takes back whatever part of the
line got through, and the next record continues from the last good one.  No
value can make a record unwritable: text that cannot be encoded (unpaired
surrogates) is written escaped, objects as their ``repr``.  And before every
record the writer checks that the file is still as it left it; if another
program has appended to it, cut it, replaced it or removed it, the writer
takes up the chain where the file now ends and says so in an
``audit.resumed`` record - or refuses to write, if the file no longer ends in
a valid record.  One lab is operated by one process (see
:mod:`labmux.safety.lock`), so this should never happen; it is defence in
depth.

The log supports traceability practices (who asked for what, when, with which
parameters, who approved it, what happened); it does not by itself make an
installation compliant with any regulation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

from labmux.errors import AuditError, ConfigurationError
from labmux.safety.lock import private_dir, private_file

__all__ = ["AuditLog", "AuditVerification", "verify_audit_file"]

log = logging.getLogger(__name__)

_GENESIS = "0" * 64


def _canonical(record: dict[str, Any]) -> bytes:
    return json.dumps(
        record, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def _digest(record: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(record)).hexdigest()


#: Containers nested deeper than this are not followed (nothing legitimate is).
_MAX_DEPTH = 64
#: Whole numbers of more bits than this are described, not written out.
_MAX_INT_BITS = 1024


def _text(value: str) -> str:
    """``value`` as text that UTF-8 can encode: unpaired surrogates become ``\\udXXX`` escapes."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    return value


def _described(value: Any) -> str:
    try:
        return _text(repr(value))
    except Exception:  # a repr that raises must not cost the record
        return f"<{type(value).__name__} without a usable repr>"


def _key(key: Any) -> str:
    if isinstance(key, str):
        return _text(key)
    try:
        return _text(str(key))
    except Exception:
        return _described(key)


def _jsonable(value: Any, _path: tuple[int, ...] = ()) -> Any:
    """Coerce arbitrary values into strict JSON.  Never raises.

    Whatever is asked of the lab has to be recordable, or a single odd value
    would leave a gap in the log:

    * ``NaN`` and the infinities are not JSON; they are written as the
      strings ``"NaN"``, ``"Infinity"`` and ``"-Infinity"`` so that the fact
      is kept and every JSON parser can read the log;
    * text that UTF-8 cannot encode (unpaired surrogates, which a JSON parser
      accepts as ``\\ud83d``) is written with those characters as escapes;
    * objects are written as their ``repr``; containers that contain
      themselves, are nested absurdly deep, and whole numbers too large to
      print are described instead of followed.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    if isinstance(value, str):
        return _text(value)
    if value is None or isinstance(value, (bool, float)):
        return value
    if isinstance(value, int):
        if value.bit_length() > _MAX_INT_BITS:
            return f"<whole number of {value.bit_length()} bits>"
        return value
    if isinstance(value, (dict, list, tuple, set, frozenset)):
        if id(value) in _path:
            return f"<{type(value).__name__} that contains itself>"
        if len(_path) >= _MAX_DEPTH:
            return f"<{type(value).__name__} nested more than {_MAX_DEPTH} levels deep>"
        path = (*_path, id(value))
        if isinstance(value, dict):
            return {_key(k): _jsonable(v, path) for k, v in value.items()}
        return [_jsonable(v, path) for v in value]
    return _described(value)


class AuditLog:
    """Hash-chained JSON-lines audit log.

    :param path: file to append to; ``None`` keeps records in memory only
        (tests, throwaway simulations).
    :param fsync: force every record to disk before returning.  Slower, but a
        record of a command survives a power cut that happens right after it.
    :param keep: number of recent records held in memory for status displays.
    :param anchor_path: file that receives an anchor (sequence number and hash
        of the newest record) for the first record of a new log, every
        ``anchor_every`` records and when the log is closed - so a log with
        records has anchors, and one without them has lost them.  See the
        module documentation.  An anchor that cannot be
        written stops nothing: the record that was due for it stands, the
        failure is logged in one line (the traceback at debug level), kept in
        :attr:`anchor_problem` and passed to :attr:`on_anchor_problem` - the
        lab makes it one of its warnings.

    :meth:`record` raises when the record could not be written - the
    operating system's error, or :class:`~labmux.errors.AuditError` when the
    file is in a state that must not be appended to.  The record is then not
    part of the chain, and the next one continues from the last that is.
    """

    def __init__(
        self,
        path: str | os.PathLike[str] | None = None,
        *,
        fsync: bool = True,
        keep: int = 500,
        anchor_path: str | os.PathLike[str] | None = None,
        anchor_every: int = 100,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self.anchor_path = Path(anchor_path) if anchor_path is not None else None
        self._anchor_every = max(1, anchor_every)
        self._anchored = 0
        #: Why the most recent anchor could not be written ("audit anchors cannot
        #: be written to <file>: <error>"); ``None`` if it was, or none was due yet.
        self.anchor_problem: str | None = None
        #: Called with :attr:`anchor_problem` whenever an anchor cannot be
        #: written; :class:`~labmux.lab.Lab` adds it to its warnings.
        self.on_anchor_problem: Callable[[str], None] | None = None
        self._fsync = fsync
        self._recent: deque[dict[str, Any]] = deque(maxlen=keep)
        self._lock = threading.Lock()
        self._seq = 0
        self._prev = _GENESIS
        #: Unbuffered, so that a write that fails leaves nothing behind in
        #: memory that a later write would push out.
        self._file: IO[bytes] | None = None
        #: Device, inode and size of the file as this instance last saw it
        #: (``None``: no file).  Anything else means another writer.
        self._seen: tuple[int, int, int] | None = None
        #: Where a partial line begins that a failed write left behind and
        #: that could not be taken back at the time.
        self._torn: int | None = None
        if self.path is not None:
            # Read, never created here: a lab that is only built to be described
            # (``labmux devices``) neither makes its state directory nor needs to
            # be able to write there.  The first record creates what is missing.
            try:
                self._seen = self._stat()  # before reading: what is appended meanwhile is noticed
                head = _head_of(self.path)
            except OSError as exc:
                raise ConfigurationError(
                    f"cannot read the audit log {self.path}: {type(exc).__name__}: {exc}",
                    hint="The account that runs labmux must be able to read and write this file "
                    "and to create files in its directory.",
                ) from exc
            if head is None:
                raise ConfigurationError(
                    f"audit log {self.path} does not end in a valid record",
                    hint="Run 'labmux audit verify' on it; move it aside to start a new log.",
                )
            self._seq, self._prev = head
            self._anchored = self._seq

    def record(self, event: str, **fields: Any) -> dict[str, Any]:
        """Append one record and return it.

        The record counts - sequence number, chain, :attr:`head` - only once
        its line is on disk.  If writing fails, the error is raised, whatever
        part of the line reached the file is taken back, and the next record
        continues the chain.  The first record of a log creates its directory
        (``0700``, see :func:`labmux.safety.lock.private_dir`) and its file
        (``0600``) if they are not there.
        """
        with self._lock:
            if self.path is not None:
                self._check_file()
            return self._append(event, fields)

    def _append(self, event: str, fields: dict[str, Any]) -> dict[str, Any]:
        record: dict[str, Any] = {
            **{_key(k): _jsonable(v) for k, v in fields.items() if v is not None},
            # After the fields: no field can stand in for what the chain is made of.
            "seq": self._seq + 1,
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "mono": round(time.monotonic(), 6),
            "event": _text(event),
            "prev": self._prev,
        }
        record["hash"] = _digest(record)
        if self.path is not None:
            self._write(json.dumps(record, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n")
        self._seq, self._prev = record["seq"], record["hash"]
        self._recent.append(record)
        # The first record of a new log is anchored at once: a log with records always has an
        # anchor file, and one without it has lost it (see labmux audit verify).
        if self._seq - self._anchored >= self._anchor_every or self._anchored == 0:
            self._anchor()
        return record

    def _handle(self) -> IO[bytes]:
        if self._file is None:
            assert self.path is not None
            # Opened on first use, so that building a lab only to look at it
            # does not hold a file open - or create one.
            private_dir(self.path.parent)
            self._file = os.fdopen(private_file(self.path, os.O_WRONLY | os.O_APPEND), "ab", buffering=0)
        return self._file

    def _stat(self) -> tuple[int, int, int] | None:
        assert self.path is not None
        try:
            found = os.stat(self.path)
        except FileNotFoundError:
            return None
        return (found.st_dev, found.st_ino, found.st_size)

    def _write(self, line: str) -> None:
        """Put one line on disk, whole or not at all."""
        handle = self._handle()
        data = line.encode("utf-8")
        start = os.fstat(handle.fileno()).st_size
        try:
            sent = 0
            while sent < len(data):  # an unbuffered file may take a line in pieces
                sent += handle.write(data[sent:]) or 0
            if self._fsync:
                os.fsync(handle.fileno())
        except BaseException:
            try:
                os.ftruncate(handle.fileno(), start)
            except OSError:
                log.exception("could not remove a partial record from %s", self.path)
                self._torn = start  # removed before the next record, or nothing more is written
            raise
        found = os.fstat(handle.fileno())
        self._seen = (found.st_dev, found.st_ino, found.st_size)

    def _as_left(self) -> bool:
        """Whether the file at the log's path is the one this instance writes to, unchanged."""
        assert self.path is not None
        mine = os.fstat(self._handle().fileno())  # opening creates the file if there is none
        try:
            there = os.stat(self.path)
        except FileNotFoundError:
            return False  # removed, while this instance still held it open
        if (there.st_dev, there.st_ino) != (mine.st_dev, mine.st_ino):
            return False  # replaced
        if self._seen is None:
            return mine.st_size == 0  # there was no file: the new one must be empty
        return self._seen == (mine.st_dev, mine.st_ino, mine.st_size)

    def _check_file(self) -> None:
        """Before appending: is the file still as this instance left it?"""
        assert self.path is not None
        if self._torn is not None:
            try:
                os.ftruncate(self._handle().fileno(), self._torn)
            except OSError as exc:
                raise AuditError(
                    f"audit log {self.path} ends in a partial record that cannot be removed: {exc}",
                    hint="Nothing is written to the log until that works. Check the disk it is on.",
                ) from exc
            self._torn = None
        if self._as_left():
            return
        # Another writer: the file grew, shrank, was replaced or is gone.  Appending
        # to it with the head this instance remembers would fork the chain.
        if self._file is not None:
            self._file.close()  # it may no longer be the file at this path
            self._file = None
        head = _head_of(self.path)
        if head is None:
            raise AuditError(
                f"audit log {self.path} was changed by another program and no longer ends in a "
                "valid record; nothing was written to it",
                hint="Find out what else writes to this file (a second labmux process on the same "
                "lab?), run 'labmux audit verify' on it and move it aside to start a new log.",
            )
        expected = self.head
        log.error(
            "audit log %s was changed by another program (expected to continue after record %s, "
            "found record %s at its end); continuing after what is there",
            self.path,
            expected["seq"],
            head[0],
        )
        before = (self._seq, self._prev, self._anchored)
        self._seq, self._prev = head
        self._anchored = self._seq
        try:
            self._append(
                "audit.resumed",
                {
                    "reason": "the log file was not as this writer had left it: another program "
                    "appended to it, cut it, replaced it or removed it",
                    "expected": expected,
                    "found": self.head,
                    "pid": os.getpid(),
                },
            )
        except BaseException:
            # Not resumed: the next record finds the same difference and says so then.
            self._seq, self._prev, self._anchored = before
            raise

    def last(self, *events: str) -> dict[str, Any] | None:
        """The newest record whose event is one of ``events``, or ``None``.

        Read from the file if there is one - which includes what an earlier
        run wrote - else from the records held in memory.  Lines that are not
        valid records are passed over.  Raises :class:`OSError` if the file
        cannot be read.
        """
        if self.path is None:
            return next((r for r in reversed(self._recent) if r.get("event") in events), None)
        wanted = [name.encode("utf-8") for name in events]
        found: dict[str, Any] | None = None
        try:
            with self.path.open("rb") as handle:
                for line in handle:
                    if not any(name in line for name in wanted):
                        continue
                    try:
                        parsed = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(parsed, dict) and parsed.get("event") in events:
                        found = parsed
        except FileNotFoundError:
            return None
        return found

    @property
    def head(self) -> dict[str, Any]:
        """Sequence number and hash of the newest record.

        Noting this down somewhere else (a lab notebook, another system) is
        enough to prove later that the log was not shortened or replaced.
        """
        return {"seq": self._seq, "hash": self._prev}

    def _anchor(self) -> None:
        """Write the head to the anchor file.  Never raises: anchors are a bonus.

        A failure is one line in the log (the traceback only at debug level),
        :attr:`anchor_problem`, and a call of :attr:`on_anchor_problem`.
        """
        self._anchored = self._seq
        if self.anchor_path is None or self._seq == 0:
            return
        line = json.dumps({**self.head, "ts": datetime.now(UTC).isoformat(timespec="seconds")})
        try:
            private_dir(self.anchor_path.parent)
            fd = private_file(self.anchor_path, os.O_WRONLY | os.O_APPEND)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except Exception as exc:  # whatever it is: the record it was due for stands
            problem = f"audit anchors cannot be written to {self.anchor_path}: {type(exc).__name__}: {exc}"
            log.error("%s", problem)
            log.debug("the anchor that could not be written", exc_info=True)
            self.anchor_problem = problem
            if self.on_anchor_problem is not None:
                try:
                    self.on_anchor_problem(problem)
                except Exception:
                    log.debug("on_anchor_problem failed", exc_info=True)
            return
        self.anchor_problem = None

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        """The most recent records, oldest first."""
        items = list(self._recent)
        return items[-limit:] if limit > 0 else []

    def close(self) -> None:
        with self._lock:
            if self._seq > self._anchored:
                self._anchor()
            if self._file is not None:
                self._file.close()
                self._file = None


def _head_of(path: Path) -> tuple[int, str] | None:
    """Sequence number and hash of the last record in ``path``.

    ``(0, genesis)`` for a file that is missing or empty; ``None`` if the
    file does not end in a valid record.
    """
    last = None
    try:
        with path.open("rb") as handle:
            for line in handle:
                if line.strip():
                    last = line
    except FileNotFoundError:
        return (0, _GENESIS)
    if last is None:
        return (0, _GENESIS)
    if not last.endswith(b"\n"):
        return None  # a record that was cut off, even if what is there happens to parse
    try:
        parsed = json.loads(last)
    except ValueError:  # not JSON, or not UTF-8
        return None
    if not isinstance(parsed, dict):
        return None
    seq, digest = parsed.get("seq"), parsed.get("hash")
    if isinstance(seq, bool) or not isinstance(seq, int) or not isinstance(digest, str):
        return None
    return (seq, digest)


class AuditVerification:
    """Outcome of checking a log's hash chain (and its anchors, if given)."""

    def __init__(
        self,
        records: int,
        problem: str | None = None,
        line: int | None = None,
        *,
        anchors: int = 0,
        head: dict[str, Any] | None = None,
    ) -> None:
        self.records = records
        self.problem = problem
        self.line = line
        #: Number of anchors the log was checked against.
        self.anchors = anchors
        #: ``{"seq", "hash"}`` of the last record, when the chain is intact.
        self.head = head

    @property
    def ok(self) -> bool:
        return self.problem is None

    def __repr__(self) -> str:
        if self.ok:
            return f"<AuditVerification ok, {self.records} records, {self.anchors} anchors>"
        where = f" at line {self.line}" if self.line is not None else ""
        return f"<AuditVerification FAILED{where}: {self.problem}>"


def verify_audit_file(
    path: str | os.PathLike[str], *, anchors: str | os.PathLike[str] | None = None
) -> AuditVerification:
    """Check that no record of the log at ``path`` was altered, removed or reordered.

    With ``anchors`` (the log's anchor file) it also checks that every
    anchored record is still present with the same hash - which is what
    detects a log that was cut short or rewritten from scratch.
    """
    prev = _GENESIS
    expected_seq = None
    count = 0
    hashes: dict[int, str] = {}
    last_seq = 0
    with Path(path).open("r", encoding="utf-8") as handle:
        for number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                return AuditVerification(count, "line is not valid JSON", number)
            if not isinstance(record, dict) or "hash" not in record:
                return AuditVerification(count, "record has no hash", number)
            claimed = record.pop("hash")
            try:
                actual = _digest(record)
            except ValueError:
                return AuditVerification(count, "record contains a value that is not valid JSON", number)
            if actual != claimed:
                return AuditVerification(count, "record was modified (hash mismatch)", number)
            if record.get("prev") != prev:
                return AuditVerification(
                    count, "chain broken (a record before this one was removed or changed)", number
                )
            seq = record.get("seq")
            if not isinstance(seq, int) or isinstance(seq, bool):
                return AuditVerification(count, "record has no sequence number", number)
            if expected_seq is not None and seq != expected_seq:
                return AuditVerification(count, f"sequence jumps to {seq}, expected {expected_seq}", number)
            expected_seq = seq + 1
            prev = claimed
            count += 1
            hashes[seq] = claimed
            last_seq = seq
    head = {"seq": last_seq, "hash": prev}
    if anchors is None:
        return AuditVerification(count, head=head)
    try:
        lines = Path(anchors).read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return AuditVerification(count, f"cannot read the anchor file: {exc}", head=head)
    checked = 0
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            anchor = json.loads(line)
            seq, digest = int(anchor["seq"]), str(anchor["hash"])
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            return AuditVerification(
                count, f"anchor file line {number} is not a valid anchor", anchors=checked, head=head
            )
        if seq > last_seq:
            return AuditVerification(
                count,
                f"the log ends at record {last_seq}, but an anchor proves that record {seq} "
                "existed: records were removed from the end",
                anchors=checked,
                head=head,
            )
        if seq not in hashes:
            return AuditVerification(
                count, f"anchored record {seq} is missing from the log", anchors=checked, head=head
            )
        if hashes[seq] != digest:
            return AuditVerification(
                count,
                f"record {seq} does not match its anchor: the log was rewritten",
                anchors=checked,
                head=head,
            )
        checked += 1
    return AuditVerification(count, anchors=checked, head=head)
