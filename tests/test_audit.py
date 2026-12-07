"""The audit log: append-only and tamper-evident."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import make_lab
from labmux import CallContext
from labmux.audit import AuditLog, verify_audit_file
from labmux.errors import ConfigurationError

pytestmark = pytest.mark.anyio


def test_records_are_chained(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    first = log.record("a", value=1)
    second = log.record("b", value={"nested": [1, 2]}, skipped=None)
    log.close()
    assert second["prev"] == first["hash"]
    assert "skipped" not in second
    assert (first["seq"], second["seq"]) == (1, 2)
    check = verify_audit_file(path)
    assert check.ok and check.records == 2


def test_the_chain_continues_across_restarts(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    log.record("a")
    log.close()
    log = AuditLog(path)
    record = log.record("b")
    log.close()
    assert record["seq"] == 2
    assert verify_audit_file(path).ok


@pytest.mark.parametrize("tamper", ["edit", "delete", "reorder", "truncate_hash"])
def test_tampering_is_detected(tmp_path: Path, tamper: str) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    for n in range(5):
        log.record("command.succeeded", n=n)
    log.close()
    lines = path.read_text().splitlines()
    if tamper == "edit":
        record = json.loads(lines[2])
        record["n"] = 99
        lines[2] = json.dumps(record, sort_keys=True)
    elif tamper == "delete":
        del lines[2]
    elif tamper == "reorder":
        lines[1], lines[2] = lines[2], lines[1]
    else:
        record = json.loads(lines[2])
        del record["hash"]
        lines[2] = json.dumps(record)
    path.write_text("\n".join(lines) + "\n")
    check = verify_audit_file(path)
    assert not check.ok
    assert check.line in (2, 3)
    assert check.problem


def test_a_log_with_a_corrupt_tail_is_not_silently_extended(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    path.write_text("this is not json\n")
    with pytest.raises(ConfigurationError, match="does not end in a valid record"):
        AuditLog(path)


async def test_the_lab_writes_a_complete_trail(tmp_path: Path) -> None:
    from conftest import Approver

    lab = make_lab(state_dir=tmp_path, audit=AuditLog(tmp_path / "audit.jsonl", fsync=False))
    async with lab:
        ctx = CallContext(
            actor="claude",
            source="chat",
            session_id="s-1",
            approver=Approver(True),
            approver_trust="operator",
        )
        await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
    records = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert [r["event"] for r in records] == [
        "lab.started",
        "command.requested",
        "approval.requested",
        "approval.granted",
        "command.started",
        "command.succeeded",
        "lab.stopped",
    ]
    requested = records[1]
    assert requested["actor"] == "claude"
    assert requested["source"] == "chat"
    assert requested["session"] == "s-1"
    assert requested["params"] == {"speed_rpm": 300, "duration_s": None}
    assert requested["risk"] == "moderate"
    assert records[3]["approver"] == "pat"
    assert verify_audit_file(tmp_path / "audit.jsonl").ok


# ------------------------------------------------- strict JSON


def test_non_finite_numbers_are_written_as_strings(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    log.record(
        "reading", value=float("nan"), bounds=[float("inf"), float("-inf")], nested={"x": float("nan")}
    )
    log.close()
    text = path.read_text()
    assert "NaN" in text and "Infinity" in text
    record = json.loads(text, parse_constant=lambda name: pytest.fail(f"bare {name} in the log"))
    assert record["value"] == "NaN"
    assert record["bounds"] == ["Infinity", "-Infinity"]
    assert record["nested"] == {"x": "NaN"}
    assert verify_audit_file(path).ok


# ------------------------------------------------- anchors


def _write(path: Path, anchors: Path, count: int, every: int = 10) -> AuditLog:
    log = AuditLog(path, anchor_path=anchors, anchor_every=every)
    for n in range(count):
        log.record("tick", n=n)
    return log


def test_anchors_are_written_periodically_and_on_close(tmp_path: Path) -> None:
    path, anchors = tmp_path / "audit.jsonl", tmp_path / "audit.anchors.jsonl"
    log = _write(path, anchors, 25)
    # The first record of a new log is anchored at once (a log with records always has anchors),
    # then every 10 records after the last anchor.
    assert [json.loads(line)["seq"] for line in anchors.read_text().splitlines()] == [1, 11, 21]
    assert log.head["seq"] == 25
    log.close()
    lines = [json.loads(line) for line in anchors.read_text().splitlines()]
    assert [a["seq"] for a in lines] == [1, 11, 21, 25]
    assert lines[-1]["hash"] == log.head["hash"]
    result = verify_audit_file(path, anchors=anchors)
    assert result.ok and result.records == 25 and result.anchors == 4
    assert result.head == log.head
    log.close()  # closing twice writes nothing more
    assert len(anchors.read_text().splitlines()) == 4


def test_anchors_continue_after_a_restart(tmp_path: Path) -> None:
    path, anchors = tmp_path / "audit.jsonl", tmp_path / "anchors.jsonl"
    _write(path, anchors, 12).close()
    again = _write(path, anchors, 12)
    again.close()
    assert [json.loads(line)["seq"] for line in anchors.read_text().splitlines()] == [1, 11, 12, 22, 24]
    assert verify_audit_file(path, anchors=anchors).ok


def test_a_shortened_log_passes_the_chain_check_but_not_the_anchors(tmp_path: Path) -> None:
    path, anchors = tmp_path / "audit.jsonl", tmp_path / "anchors.jsonl"
    _write(path, anchors, 25).close()
    lines = path.read_text().splitlines()
    path.write_text("\n".join(lines[:15]) + "\n")
    assert verify_audit_file(path).ok  # the chain alone cannot see a missing tail
    result = verify_audit_file(path, anchors=anchors)
    assert not result.ok
    assert "records were removed from the end" in (result.problem or "")
    assert result.anchors == 2  # the anchors at 1 and 11 still matched


def test_a_rewritten_log_does_not_match_its_anchors(tmp_path: Path) -> None:
    path, anchors = tmp_path / "audit.jsonl", tmp_path / "anchors.jsonl"
    _write(path, anchors, 25).close()
    path.unlink()
    forged = AuditLog(path)
    for n in range(25):
        forged.record("tick", n=n, forged=True)
    forged.close()
    assert verify_audit_file(path).ok  # a freshly forged chain is self-consistent
    result = verify_audit_file(path, anchors=anchors)
    assert not result.ok and "the log was rewritten" in (result.problem or "")


def test_a_missing_or_damaged_anchor_file_is_a_failure(tmp_path: Path) -> None:
    path, anchors = tmp_path / "audit.jsonl", tmp_path / "anchors.jsonl"
    _write(path, anchors, 12).close()
    assert "cannot read the anchor file" in (verify_audit_file(path, anchors=tmp_path / "nope").problem or "")
    anchors.write_text("not json\n")
    assert "not a valid anchor" in (verify_audit_file(path, anchors=anchors).problem or "")


def test_an_unwritable_anchor_file_does_not_stop_the_log(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    blocked = tmp_path / "file-not-dir"
    blocked.write_text("")
    log = AuditLog(path, anchor_path=blocked / "anchors.jsonl", anchor_every=2)
    for n in range(5):
        log.record("tick", n=n)
    log.close()
    assert verify_audit_file(path).records == 5
