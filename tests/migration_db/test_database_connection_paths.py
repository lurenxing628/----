"""数据库路径只准备一次，正常连接和首次入口拒绝行为保持一致；各类连接把 DATE 列按存储原文交出；
固定 JSON 文件的写入与严格读取口径对称。"""

from __future__ import annotations

import os
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import pytest

from core.infrastructure import database
from core.infrastructure.safe_files import UnsafeFixedFileError, read_fixed_json, write_fixed_json
from core.models.batch import parse_stored_due_date
from core.models.enums import DueState
from data.repositories.sqlite_rows import raw_table_select_sql
from tests._support.sqlite_connection import open_readonly_immutable, open_test_connection


@contextmanager
def _count_path_preparation(monkeypatch, target: Path):
    counts = {"target_stat": 0, "other_stat": 0, "makedirs": 0}
    original_stat = os.stat
    original_makedirs = os.makedirs

    def counted_stat(path, *args, **kwargs):
        counts["target_stat" if os.path.abspath(os.fspath(path)) == str(target) else "other_stat"] += 1
        return original_stat(path, *args, **kwargs)

    def counted_makedirs(path, *args, **kwargs):
        counts["makedirs"] += 1
        return original_makedirs(path, *args, **kwargs)

    with monkeypatch.context() as scope:
        scope.setattr(os, "stat", counted_stat)
        scope.setattr(os, "makedirs", counted_makedirs)
        yield counts


def test_existing_database_prepared_once_preserves_connection_behavior(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "existing.db"
    original = sqlite3.connect(str(target))
    try:
        original.executescript("CREATE TABLE Dates (day DATE);INSERT INTO Dates VALUES ('2026-10-14'), ('2026-02-30');")
    finally:
        original.close()

    with _count_path_preparation(monkeypatch, target) as counts:
        conn = database.get_connection(str(target))
        try:
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            rows = conn.execute("SELECT day FROM Dates ORDER BY rowid").fetchall()
            assert isinstance(rows[0], sqlite3.Row)
            assert rows[0]["day"] == "2026-10-14"
            assert rows[1]["day"] == "2026-02-30"
        finally:
            conn.close()
    assert counts == {"target_stat": 1, "other_stat": 0, "makedirs": 0}


_STORED_BATCH_DATES = [
    ("B-DAY", "2026-10-01", "2026-09-28"),
    ("B-NULL", None, None),
    ("B-OPEN", "9999-12-31", "2026-10-01"),
    ("B-SLASH", "2026/10/01", "2026-02-30"),
]
_STORED_CALENDAR_DATES = ["2026-09-31", "2026-10-01"]


def _stored_date_columns(conn):
    """Batches 交期/齐套日、WorkCalendar 与 OperatorCalendar 日期列经产品整行读取语句读回的原值。"""
    return {
        "Batches": [
            (row["batch_id"], row["due_date"], row["ready_date"])
            for row in conn.execute(raw_table_select_sql("Batches") + " ORDER BY batch_id")
        ],
        "WorkCalendar": [row["date"] for row in conn.execute(raw_table_select_sql("WorkCalendar") + " ORDER BY date")],
        "OperatorCalendar": [row["date"] for row in conn.execute('SELECT * FROM "OperatorCalendar" ORDER BY date')],
    }


def test_every_connection_reads_date_columns_as_stored_text_and_due_dates_keep_four_meanings(db_path, tmp_path) -> None:
    """产品读写连接、只读快照连接与测试连接读 DATE 列都只给存储原文（规范日期、旧写法与 NULL 一样原样）；
    交期原文经 ``parse_stored_due_date`` 分出未填、无效、未指定（``9999-12-31``）与具体交期四种语义。"""
    conn = database.get_connection(db_path)
    try:
        conn.execute("INSERT INTO Parts(part_no, part_name) VALUES ('P1', '零件')")
        conn.executemany(
            "INSERT INTO Batches(batch_id, part_no, quantity, due_date, ready_date) VALUES (?, 'P1', 1, ?, ?)",
            _STORED_BATCH_DATES,
        )
        conn.execute("INSERT INTO Operators(operator_id, name) VALUES ('O1', '甲')")
        for day in _STORED_CALENDAR_DATES:
            conn.execute(
                "INSERT INTO WorkCalendar(date, day_type, efficiency_bp, allow_normal, allow_urgent, periods_json) "
                "VALUES (?, 'holiday', 10000, 'no', 'no', '[]')",
                (day,),
            )
            conn.execute(
                "INSERT INTO OperatorCalendar(operator_id, date, day_type, efficiency_bp, allow_normal, "
                "allow_urgent, periods_json) VALUES ('O1', ?, 'holiday', 10000, 'no', 'no', '[]')",
                (day,),
            )
        conn.commit()
        product = _stored_date_columns(conn)
    finally:
        conn.close()
    snapshot_copy = tmp_path / "snapshot_copy.db"
    shutil.copyfile(db_path, snapshot_copy)
    with open_readonly_immutable(str(snapshot_copy)) as snapshot_conn:
        snapshot = _stored_date_columns(snapshot_conn)
    test_conn = open_test_connection(db_path)
    try:
        through_test = _stored_date_columns(test_conn)
    finally:
        test_conn.close()

    expected = {
        "Batches": _STORED_BATCH_DATES,
        "WorkCalendar": _STORED_CALENDAR_DATES,
        "OperatorCalendar": _STORED_CALENDAR_DATES,
    }
    assert product == snapshot == through_test == expected
    assert {type(value) for rows in product["Batches"] for value in rows[1:]} == {str, type(None)}

    dues = {batch_id: parse_stored_due_date(due) for batch_id, due, _ready in product["Batches"]}
    assert dues == {
        "B-DAY": ("2026-10-01", datetime(2026, 10, 2), DueState.SPECIFIED.value, None),
        "B-NULL": (None, None, DueState.INVALID.value, "due_date_missing"),
        "B-OPEN": ("9999-12-31", None, DueState.UNSPECIFIED.value, None),
        "B-SLASH": (None, None, DueState.INVALID.value, "due_date_invalid"),
    }


def test_fresh_relative_and_memory_database_connections(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    nested = tmp_path / "fresh" / "nested" / "app.db"
    for target in (str(nested), "relative.db", ":memory:"):
        conn = database.get_connection(target)
        try:
            conn.execute("CREATE TABLE ValuesForConnection (value TEXT)")
            conn.execute("INSERT INTO ValuesForConnection VALUES ('stored')")
            conn.commit()
            assert conn.execute("SELECT value FROM ValuesForConnection").fetchone()["value"] == "stored"
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        finally:
            conn.close()
    assert nested.is_file()
    reopened = database.get_connection("relative.db")
    try:
        assert reopened.execute("SELECT value FROM ValuesForConnection").fetchone()["value"] == "stored"
    finally:
        reopened.close()


def test_sqlite_connect_error_is_preserved_without_rechecking_path(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "existing.db"
    target.touch()
    failure = sqlite3.OperationalError("unable to open database file")

    def fail_connect(*args, **kwargs):
        assert kwargs["uri"] is True
        assert args[0].endswith("?mode=rw")
        raise failure

    monkeypatch.setattr(database.sqlite3, "connect", fail_connect)
    with _count_path_preparation(monkeypatch, target) as counts:
        with pytest.raises(sqlite3.OperationalError) as caught:
            database.get_connection(str(target))
    assert caught.value is failure
    assert counts == {"target_stat": 1, "other_stat": 0, "makedirs": 0}


def test_database_first_entry_opens_symlinked_file_and_rejects_nonregular_target(tmp_path: Path) -> None:
    if os.name != "nt":
        regular = tmp_path / "regular.db"
        regular.touch()
        alias = tmp_path / "alias.db"
        alias.symlink_to(regular)
        conn = database.get_connection(str(alias))
        try:
            conn.execute("CREATE TABLE ThroughAlias (value TEXT)")
            conn.commit()
        finally:
            conn.close()
        assert alias.is_symlink() and regular.stat().st_size > 0
    occupied = tmp_path / "directory.db"
    occupied.mkdir()
    with pytest.raises(UnsafeFixedFileError, match="非普通固定文件"):
        database.get_connection(str(occupied))


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
def test_fixed_json_write_rejects_non_finite_numbers_and_keeps_previous_file(tmp_path: Path, number) -> None:
    target = tmp_path / "contract.json"
    write_fixed_json(target, {"port": 5000, "ratio": 1.5, "名称": "主契约"})
    previous = target.read_bytes()
    with pytest.raises(ValueError, match="Out of range float values are not JSON compliant"):
        write_fixed_json(target, {"port": 5000, "ratio": number})
    assert target.read_bytes() == previous
    assert read_fixed_json(target) == {"port": 5000, "ratio": 1.5, "名称": "主契约"}
