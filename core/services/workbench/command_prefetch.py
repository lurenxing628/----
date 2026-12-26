"""Domain-revision stamps for commands that read their facts before taking the write lock.

A command reads its facts in a short read transaction and takes a ``DomainRevisionStamp`` there, computes with no
SQLite transaction open, then commits under BEGIN IMMEDIATE only while that domain stamp is unchanged
(``WorkbenchCommandService.execute_prefetched``). A further read that depends on that computation reads at the same
stamp (``read_at_stamp``); nothing is ever recomputed under the write lock. A read-only entry that reads at its stamp
runs through ``run_with_stamp_retry``.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional, Tuple, TypeVar

from core.infrastructure.transaction import TransactionManager
from core.infrastructure.workbench_source_revisions_schema import select_source_revisions
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench import messages

_ReadT = TypeVar("_ReadT")


@dataclass(frozen=True)
class DomainRevisionStamp:
    """一次读事务里取得的域修订标记：自带当初读到的修订值与同口径复核函数，供同戳补读与最终写锁复核共用。"""

    expected: Any
    read_current: Callable[[sqlite3.Connection], Any] = field(compare=False, repr=False)

    def unchanged(self, conn: sqlite3.Connection) -> bool:
        if not conn.in_transaction:
            raise RuntimeError("Domain revision stamps must be checked inside an active transaction")
        return self.read_current(conn) == self.expected


def revision_stamp(
    conn: sqlite3.Connection,
    keys: Tuple[str, ...],
    *,
    revisions: Optional[Mapping[str, int]] = None,
) -> DomainRevisionStamp:
    """在当前读出事实的事务里取 ``keys`` 的域修订标记；同事务已读过 ``revisions`` 时直接切片复用。"""
    if not conn.in_transaction:
        raise RuntimeError("Domain revision stamps must be taken inside the transaction that read the facts")
    expected: Dict[str, int] = (
        {key: revisions[key] for key in keys} if revisions is not None else select_source_revisions(conn, keys)
    )
    return DomainRevisionStamp(expected, lambda active_conn: select_source_revisions(active_conn, keys))


def composite_stamp(
    conn: sqlite3.Connection,
    keys: Tuple[str, ...],
    *,
    extra_value: Any,
    read_extra: Callable[[sqlite3.Connection], Any],
) -> DomainRevisionStamp:
    """域来源修订叠加一项域内标量事实（如模板最新采用编号）的复合修订标记。"""
    if not conn.in_transaction:
        raise RuntimeError("Domain revision stamps must be taken inside the transaction that read the facts")
    base_expected: Dict[str, int] = select_source_revisions(conn, keys)
    return DomainRevisionStamp(
        (base_expected, extra_value),
        lambda active_conn: (select_source_revisions(active_conn, keys), read_extra(active_conn)),
    )


class FactsChanged(WorkbenchCommandRejected):
    """The domain facts moved past a command's read stamp: its write transaction is still empty and rolls back."""

    def __init__(self):
        super().__init__("snapshot_stale", messages.STALE)


def read_at_stamp(conn: sqlite3.Connection, stamp: DomainRevisionStamp, reader: Callable[[], _ReadT]) -> _ReadT:
    """在一个短读事务里补读：域修订仍停在 ``stamp``（第一阶段读事实时取的标记）才调 ``reader()``，否则抛 ``FactsChanged``。

    ``reader`` 返回已读完的列表、字典或标量，不返回未耗尽的游标；退出读事务即释放读锁。"""
    if conn.in_transaction:
        raise RuntimeError("read_at_stamp requires no active transaction on the caller connection")
    with TransactionManager(conn).transaction():
        if not stamp.unchanged(conn):
            raise FactsChanged()
        return reader()


def run_with_stamp_retry(operation: Callable[[], _ReadT]) -> _ReadT:
    """只读入口（读页面、预检）的整轮读与计算：计算中的同戳补读撞上域事实已变（``FactsChanged``）时整轮重跑一次，
    第二轮仍变就把 ``FactsChanged``（409 snapshot_stale）抛给调用方。写命令的两轮由 ``execute_prefetched`` 负责。"""
    try:
        return operation()
    except FactsChanged:
        return operation()
