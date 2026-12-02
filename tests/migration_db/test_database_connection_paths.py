"""数据库路径只准备一次，正常连接和首次入口拒绝行为保持一致；固定 JSON 文件的写入与严格读取口径对称。"""

from __future__ import annotations

import datetime
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from core.infrastructure import database
from core.infrastructure.safe_files import UnsafeFixedFileError, read_fixed_json, write_fixed_json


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
        original.executescript(
            "CREATE TABLE Dates (day DATE);"
            "INSERT INTO Dates VALUES ('2026-10-14'), ('2026-02-30');"
        )
    finally:
        original.close()

    with _count_path_preparation(monkeypatch, target) as counts:
        conn = database.get_connection(str(target))
        try:
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            rows = conn.execute("SELECT day FROM Dates ORDER BY rowid").fetchall()
            assert isinstance(rows[0], sqlite3.Row)
            assert rows[0]["day"] == datetime.date(2026, 10, 14)
            assert rows[1]["day"] == "2026-02-30"
        finally:
            conn.close()
    assert counts == {"target_stat": 1, "other_stat": 0, "makedirs": 0}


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
