"""Write stamps for commands that read their facts before taking the write lock.

A command reads its facts in a short read transaction and takes ``write_stamp`` there, computes with no SQLite
transaction open, then commits under BEGIN IMMEDIATE only while the stamp is unchanged
(``WorkbenchCommandService.execute_prefetched``). A further read that depends on that computation reads at the same
stamp (``read_at_stamp``); nothing is ever recomputed under the write lock. A read-only entry that reads at its stamp
runs through ``run_with_stamp_retry``.
"""

from typing import Callable, TypeVar

from core.infrastructure.connection_guards import data_version
from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench import messages

_ReadT = TypeVar("_ReadT")


def write_stamp(conn):
    """(本连接累计写入行数, 其他连接提交计数)：两项都没变，库里的数据就和取标记时一模一样。

    必须在读出事实的同一个事务里取；锁内比对时也要在写事务里取。事务外取的标记可能比事实新，
    会把过期事实当成最新。PRAGMA data_version 只随其他连接的提交变化，本连接自己的写入靠 total_changes。
    """
    if not conn.in_transaction:
        raise RuntimeError("Write stamps must be taken inside the transaction that read the facts")
    return conn.total_changes, data_version(conn)


class FactsChanged(WorkbenchCommandRejected):
    """The database moved past a command's read stamp: its write transaction is still empty and rolls back."""

    def __init__(self):
        super().__init__("snapshot_stale", messages.STALE)


def read_at_stamp(conn, stamp, reader: Callable[[], _ReadT]) -> _ReadT:
    """在一个短读事务里补读：库仍停在 ``stamp``（第一阶段读事实时取的标记）才调 ``reader()``，否则抛 ``FactsChanged``。

    ``reader`` 返回已读完的列表、字典或标量，不返回未耗尽的游标；退出读事务即释放读锁。"""
    if conn.in_transaction:
        raise RuntimeError("read_at_stamp requires no active transaction on the caller connection")
    with TransactionManager(conn).transaction():
        if write_stamp(conn) != stamp:
            raise FactsChanged()
        return reader()


def run_with_stamp_retry(operation: Callable[[], _ReadT]) -> _ReadT:
    """只读入口（读页面、预检）的整轮读与计算：计算中的同戳补读撞上库已变（``FactsChanged``）时整轮重跑一次，
    第二轮仍变就把 ``FactsChanged``（409 snapshot_stale）抛给调用方。写命令的两轮由 ``execute_prefetched`` 负责。"""
    try:
        return operation()
    except FactsChanged:
        return operation()
