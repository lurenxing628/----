from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from typing import Dict, Iterator, Optional

logger = logging.getLogger(__name__)


class _TxLocal(threading.local):
    def __init__(self) -> None:
        self.depth_map: Dict[int, int] = {}
        self.poison_map: Dict[int, BaseException] = {}


_TX_LOCAL = _TxLocal()


def _mark_poisoned(conn, exc: BaseException) -> None:
    _TX_LOCAL.poison_map[id(conn)] = exc


def _poison_reason(conn) -> Optional[BaseException]:
    return _TX_LOCAL.poison_map.get(id(conn))


def _clear_poison(conn) -> None:
    _TX_LOCAL.poison_map.pop(id(conn), None)


def _inc_depth(conn) -> int:
    m = _TX_LOCAL.depth_map
    key = id(conn)
    depth = m.get(key, 0) + 1
    m[key] = depth
    return depth


def _dec_depth(conn) -> None:
    m = _TX_LOCAL.depth_map
    key = id(conn)
    d = m.get(key, 0)
    if d <= 1:
        m.pop(key, None)
    else:
        m[key] = d - 1


def in_transaction_context(conn) -> bool:
    """
    判断当前线程是否处于该 conn 的 TransactionManager.transaction() 上下文中。

    用途：避免在事务内执行隐式 commit()（例如 OperationLogger）。
    """
    if conn is None:
        return False
    return _current_depth(conn) > 0


def has_active_transaction_on_current_thread() -> bool:
    """当前线程是否正处在任一连接的 ``TransactionManager.transaction()`` 上下文里（读快照与写事务都算）。

    用途：跨进程内核调用只许发生在一切 SQLite 事务之外，``KernelSession.call`` 进门先查这里。"""
    return bool(_TX_LOCAL.depth_map)


def _current_depth(conn) -> int:
    return _TX_LOCAL.depth_map.get(id(conn), 0)


def _owns_transaction(conn, depth: int) -> bool:
    return depth == 1 and not conn.in_transaction


def _savepoint_name(conn, depth: int) -> str:
    return f"aps_tx_{id(conn)}_{depth}"


def _begin_scope(conn, depth: int, owns_tx: bool, begin_sql: str) -> Optional[str]:
    if owns_tx:
        # 最外层且由我们负责事务边界：必须显式 BEGIN，避免最外层 SAVEPOINT 在 RELEASE 后已提交，
        # 导致后续 commit() 再失败时来不及回滚。
        conn.execute(begin_sql)
        return None

    sp_name = _savepoint_name(conn, depth)
    conn.execute(f"SAVEPOINT {sp_name}")
    return sp_name


def _rollback_savepoint(conn, sp_name: str) -> None:
    """只标出失败的是哪一步；回滚失败由 ``_transaction_scope`` 统一包装并记录一次。"""
    try:
        conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
    except Exception as e:
        raise RuntimeError(f"SAVEPOINT 回滚失败：{e}") from e
    try:
        conn.execute(f"RELEASE SAVEPOINT {sp_name}")
    except Exception as e:
        raise RuntimeError(f"SAVEPOINT 释放失败（回滚路径）：{e}") from e


def _rollback_scope(conn, sp_name: Optional[str]) -> None:
    if sp_name is None:
        # 本层开启的最外层事务：整体结束，避免悬挂在半事务状态。
        conn.rollback()
    else:
        # 回滚到本层 savepoint（不影响外层）
        _rollback_savepoint(conn, sp_name)


def _release_savepoint(conn, sp_name: str) -> None:
    try:
        conn.execute(f"RELEASE SAVEPOINT {sp_name}")
    except Exception as e:
        # RELEASE 失败时事务状态可能不确定：尽最大努力回滚本层并结束事务（若由我们启动）
        try:
            conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
        except Exception as e2:
            logger.error(f"SAVEPOINT 回滚失败（提交路径）：{e2}")
            raise RuntimeError(f"SAVEPOINT 释放失败且回滚失败：{e}; rollback={e2}") from e
        try:
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        except Exception as e2:
            logger.error(f"SAVEPOINT 释放失败（提交路径-回滚后）：{e2}")
            raise RuntimeError(f"SAVEPOINT 释放失败且回滚后释放失败：{e}; release_after_rollback={e2}") from e
        logger.error(f"SAVEPOINT 释放失败（提交路径）：{e}")
        raise


def _commit_outer_transaction(conn) -> None:
    try:
        conn.commit()
    except Exception as e:
        try:
            conn.rollback()
        except Exception as rollback_exc:
            logger.error(f"事务提交失败，且回滚失败；连接状态不可信：commit={e}; rollback={rollback_exc}")
            raise RuntimeError("事务提交失败，且回滚失败；连接状态不可信") from e
        logger.error(f"事务提交失败：{e}")
        raise


def _commit_scope(conn, sp_name: Optional[str]) -> None:
    if sp_name is None:
        _commit_outer_transaction(conn)
    else:
        # 正常路径：释放本层 savepoint
        _release_savepoint(conn, sp_name)


@contextmanager
def _transaction_scope(conn, begin_sql: str) -> Iterator[None]:
    depth = _inc_depth(conn)
    try:
        sp_name = _begin_scope(conn, depth, _owns_transaction(conn, depth), begin_sql)
        try:
            yield
            reason = _poison_reason(conn)
            if reason is not None:
                raise RuntimeError(f"事务状态不可信，已阻止提交：{reason}") from reason
        except BaseException as e:
            try:
                _rollback_scope(conn, sp_name)
            except Exception as rollback_exc:
                _mark_poisoned(conn, rollback_exc)
                logger.error(f"事务回滚失败，连接状态不可信：原始异常={e}; 回滚异常={rollback_exc}")
                raise RuntimeError("事务回滚失败，连接状态不可信") from rollback_exc
            # 回滚成功只把原异常交还调用方；它由真正处理它的边界记一次（接口 5xx、后台作业、启动失败），
            # 业务拒绝（4xx）不当错误记录。
            raise
        try:
            _commit_scope(conn, sp_name)
        except Exception as commit_exc:
            _mark_poisoned(conn, commit_exc)
            raise
    finally:
        if depth <= 1:
            _clear_poison(conn)
        _dec_depth(conn)


class TransactionManager:
    """事务管理器（必须保留）。"""

    def __init__(self, db_connection):
        self.conn = db_connection

    def transaction(self, *, begin_immediate: bool = False):
        """
        事务上下文管理器：成功提交、异常回滚，并支持“嵌套事务”。

        说明：
        - SQLite 本身不支持真正的嵌套事务，这里对“最外层自有事务”使用 BEGIN/COMMIT，
          对嵌套层（或外部已开启事务时）使用 SAVEPOINT 来模拟。
        - 内层失败：仅回滚到内层 SAVEPOINT，不影响外层继续执行。
        - 外层失败：整体回滚。
        - 若进入本上下文前连接已处于事务中（conn.in_transaction=True），则不在外层自动 commit/rollback，
          仅负责本层 SAVEPOINT 的 release/rollback（由外层事务边界负责提交/回滚）。
        - 内层回滚失败会把连接标成不可信：外层不再提交，改为整体回滚并报错；这次回滚也失败时报回滚失败，
          异常链依次保留回滚异常、阻止提交的原因和最初的不可信原因。
        - ``BEGIN``/``COMMIT`` 的 SQLite 原生异常（如锁忙）原样抛出，调用方据此判断能否重试。
        """
        begin_sql = "BEGIN IMMEDIATE" if begin_immediate else "BEGIN"
        return _transaction_scope(self.conn, begin_sql)
