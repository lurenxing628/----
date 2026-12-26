"""进程内数据库维护窗互斥锁：备份、文件维护与恢复、设置保存、排产认领与自动维护共用的唯一维护窗原语。

跨进程单实例互斥由启动前的数据库级运行锁（``launcher_runtime_lock``）保证；这里只做进程内原子登记、查询、
非阻塞预留、同线程同库重入与锁外退出通知。状态锁仅保护内存状态读写，维护执行期间不阻塞状态读取。
"""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Dict, Iterator, List


@dataclass
class _MaintenanceSlot:
    owner_thread: int
    window_depth: int = 0
    reserve_depth: int = 0


_STATE_LOCK = threading.Lock()
_SLOTS: Dict[str, _MaintenanceSlot] = {}
_EXIT_LISTENERS: Dict[str, List[Callable[[], None]]] = {}


class MaintenanceWindowError(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(self.message)


def _db_key(db_path: str) -> str:
    return os.path.normcase(os.path.abspath(db_path))


def _notify(listeners: List[Callable[[], None]]) -> None:
    for callback in listeners:
        callback()


def has_active_maintenance_lock(db_path: str) -> bool:
    """纯读维护窗状态：不阻塞正在执行的维护，零磁盘副作用。"""
    key = _db_key(db_path)
    with _STATE_LOCK:
        slot = _SLOTS.get(key)
        return slot is not None and slot.window_depth > 0


def has_active_maintenance_mutex(db_path: str) -> bool:
    """纯读维护互斥占用状态：维护窗或非阻塞预留任一活跃即返回 True，零磁盘副作用。"""
    key = _db_key(db_path)
    with _STATE_LOCK:
        return key in _SLOTS


def register_maintenance_exit_listener(db_path: str, callback: Callable[[], None]) -> Callable[[], None]:
    """注册该库维护占用释放时的锁外通知回调；返回幂等取消函数。"""
    key = _db_key(db_path)
    with _STATE_LOCK:
        _EXIT_LISTENERS.setdefault(key, []).append(callback)

    def unregister() -> None:
        with _STATE_LOCK:
            listeners = _EXIT_LISTENERS.get(key)
            if not listeners:
                return
            try:
                listeners.remove(callback)
            except ValueError:
                return
            if not listeners:
                _EXIT_LISTENERS.pop(key, None)

    return unregister


@contextmanager
def reserve_maintenance_mutex(db_path: str) -> Iterator[bool]:
    """非阻塞预留维护互斥权：异线程已占维护窗或预留时立即返 False，同线程可重入并升级进维护窗。"""
    key = _db_key(db_path)
    tid = threading.get_ident()
    with _STATE_LOCK:
        slot = _SLOTS.get(key)
        if slot is None:
            _SLOTS[key] = _MaintenanceSlot(owner_thread=tid, reserve_depth=1)
            acquired = True
        elif slot.owner_thread == tid:
            slot.reserve_depth += 1
            acquired = True
        else:
            acquired = False
    try:
        yield acquired
    finally:
        if acquired:
            listeners: List[Callable[[], None]] = []
            with _STATE_LOCK:
                slot = _SLOTS[key]
                slot.reserve_depth -= 1
                if slot.window_depth == 0 and slot.reserve_depth == 0:
                    del _SLOTS[key]
                    listeners = list(_EXIT_LISTENERS.get(key, ()))
            _notify(listeners)


@contextmanager
def maintenance_window(db_path: str) -> Iterator[None]:
    """进程内维护窗：同线程同库可重入，异线程冲突立即报 busy，最外层退出时锁外通知等待方。"""
    key = _db_key(db_path)
    tid = threading.get_ident()
    with _STATE_LOCK:
        for other_key, other_slot in _SLOTS.items():
            if other_key != key and other_slot.owner_thread == tid and other_slot.window_depth > 0:
                raise MaintenanceWindowError("busy", "当前线程已有其他维护任务在执行，暂不支持跨数据库嵌套维护。")
        slot = _SLOTS.get(key)
        if slot is None:
            _SLOTS[key] = _MaintenanceSlot(owner_thread=tid, window_depth=1)
        elif slot.owner_thread == tid:
            slot.window_depth += 1
        else:
            raise MaintenanceWindowError("busy", "数据库正在维护/恢复中，请稍后重试。")
    try:
        yield
    finally:
        listeners: List[Callable[[], None]] = []
        with _STATE_LOCK:
            slot = _SLOTS[key]
            slot.window_depth -= 1
            if slot.window_depth == 0 and slot.reserve_depth == 0:
                del _SLOTS[key]
                listeners = list(_EXIT_LISTENERS.get(key, ()))
        _notify(listeners)
