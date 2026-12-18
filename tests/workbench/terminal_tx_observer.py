"""One ordered log of a connection's SQL and the current thread's standard-library JSON calls.

``observe_transactions`` traces every statement the connection executes (``set_trace_callback``) and profiles the
current thread (``sys.setprofile``) for the JSON entry points every encoder and decoder of this codebase reaches
(``core.shared.strict_json`` included), plus any named product functions whose calls a test counts. Both hooks are
removed before the block exits, so assertions run unobserved. ``write_transactions`` cuts the log at every
``BEGIN IMMEDIATE`` up to its ``COMMIT`` or ``ROLLBACK``, each with the SQL, JSON calls and counted calls inside it.
``observe_adoption_encodings`` / ``assert_adoption_write_pre_encoded`` pin an official adoption's write lock to the
inserts of what was encoded before it.
"""

import json
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Dict, Iterator, List, Mapping, Tuple

from core.services.workbench.history_entries import writer as history_writer
from core.shared.local_datetime import us_to_iso
from data.repositories import schedule_repo

_JSON_CODES = {
    json.dumps.__code__: "json.dumps",
    json.loads.__code__: "json.loads",
    json.JSONEncoder.encode.__code__: "JSONEncoder.encode",
    json.JSONEncoder.iterencode.__code__: "JSONEncoder.iterencode",
    json.JSONDecoder.decode.__code__: "JSONDecoder.decode",
    json.JSONDecoder.raw_decode.__code__: "JSONDecoder.raw_decode",
}
_SQL, _JSON, _CALL = "sql", "json", "call"


@dataclass
class WriteTransaction:
    statements: List[str] = field(default_factory=list)
    json_calls: List[str] = field(default_factory=list)
    calls: List[str] = field(default_factory=list)
    end: str = ""

    def runs(self, prefix: str, *words: str) -> bool:
        return any(sql.lstrip().startswith(prefix) and all(word in sql for word in words) for sql in self.statements)


@dataclass
class TransactionJsonLog:
    events: List[Tuple[str, str]] = field(default_factory=list)

    def write_transactions(self) -> List[WriteTransaction]:
        transactions: List[WriteTransaction] = []
        current = None
        for kind, value in self.events:
            if kind == _SQL and value == "BEGIN IMMEDIATE":
                assert current is None, "nested BEGIN IMMEDIATE"
                current = WriteTransaction()
            elif current is not None and kind == _SQL and value in ("COMMIT", "ROLLBACK"):
                current.end = value
                transactions.append(current)
                current = None
            elif current is not None and kind == _SQL:
                current.statements.append(value)
            elif current is not None and kind == _JSON:
                current.json_calls.append(value)
            elif current is not None and kind == _CALL:
                current.calls.append(value)
        assert current is None, "a write transaction never ended"
        return transactions

    def json_calls_outside_write_transactions(self) -> List[str]:
        calls, inside = [], False
        for kind, value in self.events:
            if kind == _SQL and value == "BEGIN IMMEDIATE":
                inside = True
            elif kind == _SQL and value in ("COMMIT", "ROLLBACK"):
                inside = False
            elif kind == _JSON and not inside:
                calls.append(value)
        return calls

    def calls(self, name: str) -> int:
        return sum(1 for kind, value in self.events if kind == _CALL and value == name)


@contextmanager
def observe_transactions(conn, *, counted: Tuple[Callable, ...] = ()) -> Iterator[TransactionJsonLog]:
    log = TransactionJsonLog()
    events = log.events
    codes: Dict[object, Tuple[str, str]] = {code: (_JSON, name) for code, name in _JSON_CODES.items()}
    codes.update({function.__code__: (_CALL, function.__name__) for function in counted})

    def profile(frame, event, _arg):
        if event == "call":
            hit = codes.get(frame.f_code)
            if hit is not None:
                events.append(hit)

    previous = sys.getprofile()
    conn.set_trace_callback(lambda sql: events.append((_SQL, sql)))
    sys.setprofile(profile)
    try:
        yield log
    finally:
        sys.setprofile(previous)
        conn.set_trace_callback(None)


_ADOPTION_TIME_KEYS = {"accepted_at", "started_at", "finished_at", "adopted_at", "committed_at_utc", "schedule_time"}


@contextmanager
def observe_adoption_encodings(conn, monkeypatch) -> Iterator[TransactionJsonLog]:
    """``observe_transactions`` over an official adoption, counting each Schedule instant encoding
    (``schedule_repo.stored_instants``) and each history entry document encoding by what it encodes: the entry's
    six-key times (``times_json``) or any other document (``entry_json``)."""
    real_canonical_json = history_writer.canonical_json
    with observe_transactions(conn, counted=(schedule_repo.stored_instants,)) as log, monkeypatch.context() as patch:
        def encoded(value):
            log.events.append((_CALL, "times_json" if value.keys() == _ADOPTION_TIME_KEYS else "entry_json"))
            return real_canonical_json(value)

        patch.setattr(history_writer, "canonical_json", encoded)
        yield log


def assert_adoption_write_pre_encoded(conn, log: TransactionJsonLog, adopted: Mapping, request_key: str) -> None:
    """Positive controls first, then the rule: every Schedule row's instants and the entry's objective were encoded
    once before the write lock, whose one committed transaction inserts the plan rows and history entry and encodes
    only the entry's six-key times. The stored instant columns agree with their microseconds, and the six times are
    the plan head's adoption and database schedule time and the receipt's database commit time."""
    (write,) = [tx for tx in log.write_transactions() if tx.runs("INSERT INTO Schedule (")]
    assert write.end == "COMMIT" and write.runs("INSERT INTO WorkbenchHistoryEntries")
    version = adopted["data"]["official_plan"]["version"]
    rows = conn.execute(
        "SELECT start_time, end_time, start_us, end_us, is_point_event FROM Schedule WHERE version=?", (version,)
    ).fetchall()
    assert rows and log.calls("stored_instants") == len(rows)
    assert log.calls("entry_json") == 1
    assert write.calls == ["times_json"]
    assert all(
        (row["start_time"], row["end_time"], row["is_point_event"])
        == (us_to_iso(row["start_us"]), us_to_iso(row["end_us"]), int(row["start_us"] == row["end_us"]))
        for row in rows
    )
    head = conn.execute("SELECT adopted_at, schedule_time FROM ScheduleHistory WHERE version=?", (version,)).fetchone()
    (committed_at_utc,) = conn.execute(
        "SELECT committed_at_utc FROM WorkbenchCommandReceipts WHERE request_key=?", (request_key,)
    ).fetchone()
    (times_json,) = conn.execute(
        "SELECT times_json FROM WorkbenchHistoryEntries WHERE request_key=?", (request_key,)
    ).fetchone()
    assert json.loads(times_json) == {
        "accepted_at": None, "started_at": None, "finished_at": None, "adopted_at": head["adopted_at"],
        "committed_at_utc": committed_at_utc, "schedule_time": head["schedule_time"],
    }


class StepClock:
    """A clock one millisecond later on every reading, counting its readings: two readings never agree."""

    def __init__(self, start: datetime) -> None:
        self.start, self.readings = start, 0

    def __call__(self) -> datetime:
        self.readings += 1
        return self.start + timedelta(milliseconds=self.readings)


def terminal_stamps(conn, run_ref: str) -> Tuple[str, str, str]:
    """The run's finish time as its job, its receipt and its history entry each stored it."""
    finished_at, recorded_at, times_json = conn.execute(
        "SELECT j.finished_at, r.recorded_at, h.times_json FROM WorkbenchRunJobs j "
        "JOIN WorkbenchRunReceipts r ON r.run_ref=j.run_ref "
        "JOIN WorkbenchHistoryEntries h ON h.entry_ref='run:' || j.run_ref WHERE j.run_ref=?",
        (run_ref,),
    ).fetchone()
    return finished_at, recorded_at, json.loads(times_json)["finished_at"]


def assert_terminal_writes_hold_no_json(log: TransactionJsonLog, *, ends: int) -> List[WriteTransaction]:
    """Positive controls first, then the rule: JSON ran outside the write transactions, exactly ``ends`` committed
    terminal transactions wrote a receipt, a terminal job state and a history entry, and no write transaction
    (claims included) called a JSON encoder or decoder. Returns the terminal transactions."""
    assert log.json_calls_outside_write_transactions(), "no JSON call observed outside the write transactions"
    transactions = log.write_transactions()
    terminal = [tx for tx in transactions if tx.runs("INSERT INTO WorkbenchRunReceipts")]
    assert len(terminal) == ends, [tx.statements for tx in transactions]
    for tx in terminal:
        assert tx.end == "COMMIT"
        assert tx.runs("UPDATE WorkbenchRunJobs SET state=", "finished_at=")
        assert tx.runs("UPDATE WorkbenchHistoryEntries")
    assert [tx.json_calls for tx in transactions] == [[] for _ in transactions]
    return terminal
