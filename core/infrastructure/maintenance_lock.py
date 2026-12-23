"""数据库维护窗互斥锁：备份、文件维护与恢复、设置保存、放弃等待和自动维护共用的唯一维护窗原语。

职责：维护窗锁文件的创建/读取/自愈判定、进程内互斥、线程维护上下文。
安全方向保持 fail-closed：锁状态读取异常一律按『窗口活跃』处理并抛 MaintenanceWindowError。

自愈死区修复（B04，2026-07-19 盲区扫描）：
- ts 缺失/损坏/内容不可解码 → 按锁文件 mtime 计算 age，不再永不自愈；
- 超龄锁的 pid 缺失/不可解析 → 按可疑处理（允许自愈），不再恒按存活；
- 超龄锁因 pid 判定存活而不自愈时（Windows 无法核对进程身份，PID 可能被复用）→
  记录 warning 留痕（锁路径 + 锁内容 + 判定依据），给现场人工处置提供线索。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from typing import Iterator, Optional

from core.infrastructure.safe_files import (
    create_fixed_file_exclusive,
    read_fixed_bytes,
    remove_fixed_file,
)
from core.shared.stored_dates import stored_local_iso_datetime


class _MaintLocal(threading.local):
    def __init__(self) -> None:
        self.db_path: Optional[str] = None


_MAINT_MUTEX = threading.RLock()
# 进程内 .maintenance.lock 短临界区互斥：串行化锁文件的读/stat 与创建/写入/删除，
# 防止 Win7 下读句柄存活期间 DeleteFileW 触发共享冲突；同时持锁时固定先 _MAINT_MUTEX 后 _LOCK_FILE_IO_MUTEX。
_LOCK_FILE_IO_MUTEX = threading.Lock()
_MAINT_CONTEXT = _MaintLocal()
_MAINT_LOCK_STALE_SECONDS = 300


class MaintenanceWindowError(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(self.message)


def _maintenance_lock_path(db_path: str) -> str:
    return os.path.abspath(db_path) + ".maintenance.lock"


def current_thread_holds_maintenance_window(db_path: str) -> bool:
    return _MAINT_CONTEXT.db_path == os.path.abspath(db_path)


def _pid_exists(pid: int) -> bool:
    if os.name == "nt":
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
                return True
            err = ctypes.windll.kernel32.GetLastError()
            if err == 5:
                return True
            return False
        except Exception:
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _empty_maintenance_lock_state(lock_path: str) -> dict:
    state = {
        "path": lock_path,
        "pid": None,
        "ts": None,
        "age_seconds": None,
        "age_source": None,
        "raw": "",
    }
    return state


def _read_lock_file_text(lock_path: str) -> Optional[str]:
    data = read_fixed_bytes(lock_path)
    try:
        return data.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None


def _apply_maintenance_lock_token(state: dict, token: str) -> None:
    if "=" not in token:
        return
    key, value = token.split("=", 1)
    key = key.strip().lower()
    value = value.strip()
    if key == "pid":
        try:
            state["pid"] = int(value)
        except ValueError:
            state["pid"] = None
    elif key == "ts":
        state["ts"] = stored_local_iso_datetime(value, allow_space=True, allow_minutes_only=True)


def _apply_maintenance_lock_age(state: dict) -> None:
    ts = state["ts"]
    if isinstance(ts, datetime):
        state["age_seconds"] = max(0.0, (datetime.now() - ts).total_seconds())
        state["age_source"] = "ts"
        return
    # B04(a)：ts 缺失/损坏（含断电半写、内容不可解码）时按锁文件 mtime 计算 age，陈旧锁才能自愈。
    # lstat 报文件不存在时 read_maintenance_lock_state 返回 None（锁已不在）；其它 OSError 向上抛出，
    # 调用方按窗口活跃处理（has_active_maintenance_lock 返回 True，is_maintenance_window_active 抛 MaintenanceWindowError）。
    lock_mtime = os.lstat(state["path"]).st_mtime
    state["age_seconds"] = max(0.0, time.time() - lock_mtime)
    state["age_source"] = "mtime"


def read_maintenance_lock_state(db_path: str) -> Optional[dict]:
    lock_path = _maintenance_lock_path(db_path)
    state = _empty_maintenance_lock_state(lock_path)
    try:
        with _LOCK_FILE_IO_MUTEX:
            raw = _read_lock_file_text(lock_path)
            if raw is not None:
                state["raw"] = raw
                for token in raw.split():
                    _apply_maintenance_lock_token(state, token)
            _apply_maintenance_lock_age(state)
    except FileNotFoundError:
        return None
    return state


def _should_auto_heal_lock(state: dict) -> bool:
    if state["age_seconds"] < _MAINT_LOCK_STALE_SECONDS:
        return False
    pid = state["pid"]
    if not isinstance(pid, int) or pid <= 0:
        # B04(b)：超龄锁的 pid 缺失/不可解析按可疑处理，允许自愈。
        # 此前 _pid_exists(None) 恒按存活，导致半写锁永久卡死维护窗。
        return True
    return not _pid_exists(pid)


def _log_stale_lock_kept_alive(state: dict, logger: logging.Logger) -> None:
    """B04(c)：超龄锁因 pid 判定存活而不自愈时留痕（Windows 无法核对进程身份，PID 可能被复用）。"""
    age_value = state["age_seconds"]
    if age_value < _MAINT_LOCK_STALE_SECONDS:
        return
    logger.warning(
        "维护锁已超过陈旧阈值，但锁内 pid 判定为存活，继续按维护中处理："
        f"path={state['path']} pid={state['pid']} age_s={int(age_value)} "
        f"age_source={state['age_source']} raw={state['raw']!r}；"
        "判定依据仅为 PID 存活（无法核对进程身份，PID 可能已被其它进程复用）。"
        "若确认维护进程已不存在，可手动删除该锁文件后重试。"
    )


def has_active_maintenance_lock(db_path: str) -> bool:
    """零写副作用的纯读维护锁观察：不创建也不清理锁文件；锁读取异常按 Fail-Closed 返回 True。"""
    try:
        state = read_maintenance_lock_state(db_path)
    except OSError:
        return True
    if state is None:
        return False
    return not _should_auto_heal_lock(state)


def is_maintenance_window_active(db_path: str, *, logger: logging.Logger) -> bool:
    if current_thread_holds_maintenance_window(db_path):
        return True
    try:
        state = read_maintenance_lock_state(db_path)
        if state is None:
            return False
        if _should_auto_heal_lock(state):
            if not _MAINT_MUTEX.acquire(blocking=False):
                return True
            try:
                current = read_maintenance_lock_state(db_path)
                if current is None:
                    return False
                if not _should_auto_heal_lock(current) or current["raw"] != state["raw"]:
                    return True
                lock_path = current["path"]
                try:
                    with _LOCK_FILE_IO_MUTEX:
                        remove_fixed_file(lock_path)
                    logger.warning(
                        f"检测到陈旧维护锁，已自动清理：{lock_path}（pid={current['pid']} "
                        f"age_s={int(current['age_seconds'])} age_source={current['age_source']} "
                        f"raw={current['raw']!r}）"
                    )
                    return False
                except Exception as e:
                    logger.warning(f"陈旧维护锁自动清理失败：{e}（path={lock_path}）")
            finally:
                _MAINT_MUTEX.release()
        else:
            _log_stale_lock_kept_alive(state, logger)
        return True
    except Exception as exc:
        logger.warning(f"维护锁状态检测失败，已按不可确认处理并阻止继续：{exc}")
        raise MaintenanceWindowError("lock_state_unavailable", "系统维护锁状态检测失败，请稍后重试。") from exc


def _acquire_maintenance_mutex() -> None:
    if not _MAINT_MUTEX.acquire(blocking=False):
        raise MaintenanceWindowError("busy", "数据库正在维护/恢复中，请稍后重试。")


@contextmanager
def reserve_maintenance_mutex() -> Iterator[bool]:
    acquired = _MAINT_MUTEX.acquire(blocking=False)
    try:
        yield acquired
    finally:
        if acquired:
            _MAINT_MUTEX.release()


def _write_maintenance_lock_metadata(lock_fd: int, payload: str) -> None:
    data = payload.encode("utf-8")
    written_total = 0
    while written_total < len(data):
        written = os.write(lock_fd, data[written_total:])
        if written <= 0:
            raise OSError("维护锁文件 metadata 写入不完整。")
        written_total += written


def _cleanup_failed_maintenance_lock(lock_fd: int, lock_path: str, *, logger: logging.Logger) -> None:
    try:
        os.close(lock_fd)
    except Exception as e:
        logger.warning(f"维护锁创建失败后的句柄关闭失败：{e}")
    try:
        remove_fixed_file(lock_path)
    except Exception as e:
        logger.warning(f"维护锁创建失败后的锁文件清理失败：{e}")


@contextmanager
def maintenance_window(db_path: str, *, logger: logging.Logger, action: str) -> Iterator[None]:
    db_abs = os.path.abspath(db_path)
    held_db = _MAINT_CONTEXT.db_path
    if held_db is not None:
        if held_db != db_abs:
            raise MaintenanceWindowError("busy", "当前线程已有其他维护任务在执行，暂不支持跨数据库嵌套维护。")
        yield
        return

    _acquire_maintenance_mutex()

    lock_path = _maintenance_lock_path(db_abs)
    try:
        if is_maintenance_window_active(db_abs, logger=logger):
            raise MaintenanceWindowError("busy", "数据库正在维护/恢复中，请稍后重试。")
        try:
            with _LOCK_FILE_IO_MUTEX:
                lock_fd = create_fixed_file_exclusive(lock_path)
                try:
                    _write_maintenance_lock_metadata(
                        lock_fd, f"pid={os.getpid()} action={action} ts={datetime.now().isoformat()}"
                    )
                except Exception as e:
                    _cleanup_failed_maintenance_lock(lock_fd, lock_path, logger=logger)
                    raise MaintenanceWindowError("lock_metadata_write_failed", f"维护锁文件写入失败：{e}") from e
        except FileExistsError as e:
            raise MaintenanceWindowError("busy", "数据库正在维护/恢复中，请稍后重试。") from e
        except MaintenanceWindowError:
            raise
        except Exception as e:
            raise MaintenanceWindowError("lock_failed", f"维护锁文件创建失败：{e}") from e

        _MAINT_CONTEXT.db_path = db_abs
        try:
            yield
        finally:
            _MAINT_CONTEXT.db_path = None
            with _LOCK_FILE_IO_MUTEX:
                try:
                    os.close(lock_fd)
                except Exception as e:
                    logger.warning(f"维护锁文件句柄关闭失败：{e}")
                try:
                    remove_fixed_file(lock_path)
                except Exception as e:
                    logger.warning(f"维护锁文件删除失败：{e}")
    finally:
        _MAINT_MUTEX.release()
