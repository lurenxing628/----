"""A claim that meets a SQLite lock at BEGIN or COMMIT leaves the run queued; a fresh connection then claims it."""

import re
import sqlite3
from contextlib import closing

import pytest

from core.services.workbench.run.jobs import read_run_head
from core.services.workbench.run.worker_claim import RunClaimBusy, claim_run
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.run_jobs_support import job_case as job_case  # noqa: F401
from tests.workbench.run_runtime_support import hold_sqlite_lock

_READ_TABLES = re.compile(r"\b(?:FROM|JOIN)\s+(\w+)", re.IGNORECASE)
_CLAIM_UPDATE = "UPDATE WorkbenchRunJobs SET state='running'"


@pytest.mark.parametrize("lock", ["write", "read"])
def test_claim_lock_busy_keeps_run_queued_until_a_fresh_connection_claims_it(job_case, lock):
    case = job_case
    case.conn.execute("PRAGMA journal_mode=DELETE")
    run_ref = case.accept()["run_ref"]
    statements = []
    with closing(open_test_connection(case.path)) as other:
        with closing(open_test_connection(case.path, timeout=0.02)) as busy:
            hold_sqlite_lock(other, lock)
            busy.set_trace_callback(statements.append)
            with pytest.raises(RunClaimBusy) as raised:
                claim_run(busy, run_ref, lambda: "2026-09-10T12:00:00")
            other.rollback()
            assert isinstance(raised.value.__cause__, sqlite3.OperationalError)
            assert not busy.in_transaction
    if lock == "write":
        assert statements == ["BEGIN IMMEDIATE"]
    else:
        # 认领已在写事务里写入，提交拿不到排他锁，整次回滚。
        assert any(sql.startswith(_CLAIM_UPDATE) for sql in statements)
        assert statements[-2:] == ["COMMIT", "ROLLBACK"]

    with closing(open_test_connection(case.path)) as fresh:
        head = read_run_head(fresh, run_ref)
        assert (head["state"], head["executor_ref"], head["started_at"]) == ("queued", None, None)
        statements.clear()
        fresh.set_trace_callback(statements.append)
        existing = claim_run(fresh, run_ref, lambda: "2026-09-10T12:00:01")
    reads = [_READ_TABLES.findall(sql) for sql in statements if sql.lstrip().upper().startswith("SELECT")]
    # 认领只读任务头一次，不读受理归档整行，也不联表读状态（决策读模型、运行回执）。
    assert reads == [["WorkbenchRunJobs"]]
    claimed = read_run_head(case.conn, run_ref)
    assert existing is None and (claimed["state"], claimed["started_at"]) == ("running", "2026-09-10T12:00:01")
