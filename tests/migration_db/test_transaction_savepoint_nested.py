"""嵌套事务不提交外部事务，内层回滚不影响外层；锁忙、提交失败与回滚失败原样上报。"""

import logging
import sqlite3

import pytest

from core.infrastructure.transaction import TransactionManager


def test_transaction_inside_external_transaction_uses_savepoint_only(tmp_path):
    db_path = tmp_path / "tx_external.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, val TEXT NOT NULL)")
        conn.commit()
        conn.execute("BEGIN")
        with TransactionManager(conn).transaction():
            conn.execute("INSERT INTO t (val) VALUES ('inside_savepoint')")
        assert conn.in_transaction is True
        conn.rollback()
        rows = conn.execute("SELECT val FROM t").fetchall()
        assert rows == []
    finally:
        conn.close()


def test_transaction_rolls_back_nested_savepoint_without_affecting_outer(tmp_path):
    db_path = tmp_path / "tx_nested.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, val TEXT NOT NULL)")
        conn.commit()
        manager = TransactionManager(conn)
        with manager.transaction():
            conn.execute("INSERT INTO t (val) VALUES ('outer_ok')")
            try:
                with manager.transaction():
                    conn.execute("INSERT INTO t (val) VALUES ('inner_rollback')")
                    raise RuntimeError("inner boom")
            except RuntimeError:
                pass
            conn.execute("INSERT INTO t (val) VALUES ('outer_after')")

        rows = [row[0] for row in conn.execute("SELECT val FROM t ORDER BY id").fetchall()]
        assert rows == ["outer_ok", "outer_after"]
    finally:
        conn.close()


def _table(path):
    conn = sqlite3.connect(str(path), timeout=0)
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, val TEXT NOT NULL)")
    conn.commit()
    return conn


def _values(conn):
    return [row[0] for row in conn.execute("SELECT val FROM t ORDER BY id").fetchall()]


def test_owned_transaction_commits_or_rolls_back_cleanly(tmp_path):
    conn = _table(tmp_path / "tx_outcome.db")
    manager = TransactionManager(conn)
    try:
        with manager.transaction():
            conn.execute("INSERT INTO t (val) VALUES ('kept')")

        with pytest.raises(ValueError, match="domain failure"):
            with manager.transaction(begin_immediate=True):
                conn.execute("INSERT INTO t (val) VALUES ('discarded')")
                with pytest.raises(RuntimeError):
                    with manager.transaction():
                        conn.execute("INSERT INTO t (val) VALUES ('inner')")
                        raise RuntimeError("inner boom")
                raise ValueError("domain failure")
        assert not conn.in_transaction

        # 外部已开启的事务里只是 SAVEPOINT 层：内层失败只回滚到本层，不结束外部事务。
        conn.execute("BEGIN")
        with pytest.raises(ValueError):
            with manager.transaction():
                raise ValueError("inside caller transaction")
        assert conn.in_transaction
        conn.rollback()
        assert _values(conn) == ["kept"]
    finally:
        conn.close()


def test_successful_commit_reports_nothing_after_commit(tmp_path, caplog):
    conn = _table(tmp_path / "tx_quiet.db")
    try:
        caplog.set_level(logging.DEBUG, logger="core.infrastructure.transaction")
        with TransactionManager(conn).transaction():
            conn.execute("INSERT INTO t (val) VALUES ('saved')")
        assert caplog.records == [] and _values(conn) == ["saved"]
    finally:
        conn.close()


def test_busy_begin_and_failed_commit_surface_raw_sqlite_errors(tmp_path):
    path = tmp_path / "tx_busy.db"
    conn, holder = _table(path), sqlite3.connect(str(path), timeout=0)
    try:
        conn.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE child (parent_id INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.commit()
        holder.execute("BEGIN IMMEDIATE")
        entered = []
        # BEGIN IMMEDIATE 没拿到写锁：事务没有开启，原生锁错误原样交给调用方（排产认领据此重试）。
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            with TransactionManager(conn).transaction(begin_immediate=True) as outcome:
                entered.append(outcome)
        assert entered == [] and not conn.in_transaction
        holder.rollback()

        # COMMIT 阶段失败（延迟外键在提交时才检查）：原样上报。
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            with TransactionManager(conn).transaction(begin_immediate=True):
                conn.execute("INSERT INTO t (val) VALUES ('orphan')")
                conn.execute("INSERT INTO child (parent_id) VALUES (1)")
        assert not conn.in_transaction and _values(conn) == []
    finally:
        holder.close()
        conn.close()


class _RollbackFailure(sqlite3.Connection):
    """Rollbacks fail like a lost disk while ``failing`` is set."""

    failing = False

    def execute(self, sql, *args):
        if self.failing and sql.startswith("ROLLBACK TO SAVEPOINT"):
            raise sqlite3.OperationalError("disk I/O error")
        return super().execute(sql, *args)

    def rollback(self):
        if self.failing:
            raise sqlite3.OperationalError("disk I/O error")
        super().rollback()


def test_blocked_commit_whose_rollback_fails_keeps_the_whole_failure_chain(tmp_path, caplog):
    conn = sqlite3.connect(str(tmp_path / "tx_poison.db"), factory=_RollbackFailure)
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, val TEXT NOT NULL)")
    conn.commit()
    manager = TransactionManager(conn)
    caplog.set_level(logging.DEBUG, logger="core.infrastructure.transaction")
    try:
        with pytest.raises(RuntimeError, match="事务回滚失败，连接状态不可信") as failed:
            with manager.transaction():
                conn.execute("INSERT INTO t (val) VALUES ('outer')")
                conn.failing = True
                # 内层回滚失败：连接不可信；调用方吞掉这个错误后，外层也不能提交。
                with pytest.raises(RuntimeError):
                    with manager.transaction():
                        raise ValueError("inner failure")
        chain, error = [], failed.value
        while error is not None:
            chain.append(str(error))
            error = error.__cause__ or error.__context__
        # 外层回滚失败本身、阻止提交的原因和最初让连接不可信的内层回滚失败，都留在异常链上；每次回滚失败只包装一层。
        assert chain == [
            "事务回滚失败，连接状态不可信",
            "disk I/O error",
            "事务状态不可信，已阻止提交：SAVEPOINT 回滚失败：disk I/O error",
            "SAVEPOINT 回滚失败：disk I/O error",
            "disk I/O error",
            "inner failure",
        ]
        # 内层、外层两次回滚失败各记录一次。
        assert [record.getMessage().split("：")[0] for record in caplog.records] == ["事务回滚失败，连接状态不可信"] * 2
        conn.failing = False
        conn.rollback()
        assert _values(conn) == []
    finally:
        conn.close()
