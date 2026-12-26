from __future__ import annotations

import os
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Any, Dict, Tuple

from core.errors import AppError
from core.infrastructure.backup import MIN_KEEP_BACKUPS, backup_file_io_lock
from core.infrastructure.database import is_sqlite_lock
from core.infrastructure.logging import safe_log
from core.infrastructure.safe_files import UnsafeFixedFileError, remove_fixed_file, stat_regular_file
from core.infrastructure.transaction import TransactionManager
from core.shared.strict_json import canonical_json
from data.repositories.operation_log_repo import OperationLogRepository
from data.repositories.workbench_command_repo import WorkbenchCommandRepository

from .telemetry import (
    classify_maintenance_result,
    format_job_time,
    maintenance_oplog_level,
    write_job_state,
    write_oplog,
)


def reraise_if_sqlite_lock(exc: Exception) -> None:
    """若异常或其 AppError 根因是短暂 SQLite 锁忙，抛出原始 OperationalError 交运行线程延后重试。"""
    raw = exc.__cause__ if isinstance(exc, AppError) else exc
    if isinstance(raw, sqlite3.OperationalError) and is_sqlite_lock(raw):
        raise raw from None


def _survey_backup_files(backup_dir: str) -> Tuple[list, Dict[str, Any]]:
    """扫描备份目录，返回 (survey=[(mtime, 文件名, 路径)], 扫描错误账目)。"""
    survey = []
    mtime_error_count = 0
    mtime_error_sample = []
    unsafe_backup_count = 0
    unsafe_backup_sample = []
    for fn in os.listdir(backup_dir):
        if not fn.startswith("aps_backup_") or not fn.endswith(".db"):
            continue
        fp = os.path.join(backup_dir, fn)
        try:
            st = stat_regular_file(fp)
            mtime = datetime.fromtimestamp(st.st_mtime)
        except UnsafeFixedFileError as exc:
            unsafe_backup_count += 1
            if len(unsafe_backup_sample) < 10:
                unsafe_backup_sample.append({"filename": fn, "error": str(exc)})
            continue
        except (OSError, OverflowError, ValueError) as exc:
            mtime_error_count += 1
            if len(mtime_error_sample) < 10:
                mtime_error_sample.append({"filename": fn, "error": str(exc)})
            continue
        survey.append((mtime, fn, fp))
    return survey, {
        "mtime_error_count": mtime_error_count,
        "mtime_error_sample": mtime_error_sample,
        "unsafe_backup_count": unsafe_backup_count,
        "unsafe_backup_sample": unsafe_backup_sample,
    }


def cleanup_backups_with_limit(
    backup_dir: str,
    *,
    keep_days: int,
    max_delete: int,
) -> Tuple[int, Dict[str, Any]]:
    cutoff = datetime.now() - timedelta(days=keep_days)
    if not os.path.exists(backup_dir):
        return 0, {"cutoff": format_job_time(cutoff), "skipped": True, "reason": "backup_dir_not_exists"}

    survey, scan_meta = _survey_backup_files(backup_dir)

    # B01：数量保底——单次按 (mtime, 文件名) 升序排序，末尾最新 MIN_KEEP_BACKUPS 份一律不删，
    # 其余过期项已按最旧优先排好顺序直接作为淘汰候选（防长期停机后剪光唯一好备份）。
    ordered = sorted(survey, key=lambda item: (item[0], item[1]))
    keep_start = max(0, len(ordered) - MIN_KEEP_BACKUPS)
    prunable, protected = ordered[:keep_start], ordered[keep_start:]
    candidates = [item for item in prunable if item[0] < cutoff]
    kept_recent_count = sum(1 for item in protected if item[0] < cutoff)
    removed = 0
    removed_sample = []
    delete_error_count = 0
    delete_error_sample = []
    for _, fn, fp in candidates[:max_delete]:
        try:
            with backup_file_io_lock(fp):
                remove_fixed_file(fp)
            removed += 1
            if len(removed_sample) < 10:
                removed_sample.append(fn)
        except OSError as exc:
            delete_error_count += 1
            if len(delete_error_sample) < 10:
                delete_error_sample.append({"filename": fn, "error": str(exc)})
            continue

    return removed, {
        "cutoff": format_job_time(cutoff),
        "candidates": len(candidates),
        "min_keep": MIN_KEEP_BACKUPS,
        "kept_recent_count": kept_recent_count,
        "removed_sample": removed_sample,
        **scan_meta,
        "delete_error_count": delete_error_count,
        "delete_error_sample": delete_error_sample,
    }


def cleanup_operation_logs_with_limit(
    conn,
    *,
    keep_days: int,
    min_keep_logs: int,
    max_delete: int,
) -> Tuple[int, Dict[str, Any]]:
    log_repo = OperationLogRepository(conn)
    total = log_repo.count_all()
    if total <= min_keep_logs:
        return 0, {"total": total, "skipped": True, "reason": "total_le_min_keep"}

    cutoff_dt = datetime.utcnow() - timedelta(days=keep_days)
    cutoff = format_job_time(cutoff_dt)

    cand = log_repo.count_before(cutoff)
    if cand <= 0:
        return 0, {"total": total, "cutoff": cutoff, "candidates": 0, "skipped": True, "reason": "no_candidates"}

    allow = min(max_delete, total - min_keep_logs)
    to_delete = min(cand, allow)

    log_repo.delete_oldest_before(cutoff, to_delete)
    return to_delete, {"total": total, "cutoff": cutoff, "candidates": cand, "allow": allow}


def _format_utc_millis(moment: datetime) -> str:
    """格式化为与 SQLite ``strftime('%Y-%m-%dT%H:%M:%fZ', 'now')`` 等价的 UTC 毫秒文本。"""
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def cleanup_command_receipts_with_limit(
    conn,
    *,
    keep_days: int,
    min_keep_receipts: int,
    max_delete: int,
) -> Tuple[int, Dict[str, Any]]:
    cutoff = _format_utc_millis(datetime.utcnow() - timedelta(days=keep_days))
    deleted = WorkbenchCommandRepository(conn).delete_expired_receipts(
        cutoff_utc=cutoff,
        keep_recent=min_keep_receipts,
        limit=max_delete,
    )
    return deleted, {
        "cutoff": cutoff,
        "min_keep": min_keep_receipts,
        "max_delete_per_run": max_delete,
        "skipped": deleted == 0,
    }


def run_auto_backup_cleanup(
    conn,
    *,
    job_repo,
    now: datetime,
    backup_dir: str,
    keep_days: int,
    max_backup_delete_per_run: int,
    job_key: str,
    logger,
    op_logger,
) -> bool:
    t0 = time.time()
    try:
        removed, meta = cleanup_backups_with_limit(
            backup_dir=backup_dir,
            keep_days=keep_days,
            max_delete=max_backup_delete_per_run,
        )
        time_cost_ms = int((time.time() - t0) * 1000)
        detail = {
            "mode": "auto",
            "keep_days": keep_days,
            "removed_count": removed,
            "max_delete_per_run": max_backup_delete_per_run,
            "time_cost_ms": time_cost_ms,
            **meta,
        }
        status = classify_maintenance_result(detail, "auto_backup_cleanup")
        detail["status"] = status
        write_oplog(
            conn,
            op_logger=op_logger,
            logger=logger,
            level=maintenance_oplog_level(status),
            module="system",
            action="cleanup",
            target_type="backup",
            target_id=None,
            detail=detail,
        )
        write_job_state(
            conn,
            job_repo=job_repo,
            job_key=job_key,
            last_run_time=now,
            last_run_detail=canonical_json(
                {"removed_count": removed, "status": status, "time_cost_ms": time_cost_ms, **meta}
            ),
            logger=logger,
        )
        return True
    except Exception as e:
        safe_log(logger, "error", f"自动清理备份失败：{e}")
        time_cost_ms = int((time.time() - t0) * 1000)
        write_oplog(
            conn,
            op_logger=op_logger,
            logger=logger,
            level="error",
            module="system",
            action="cleanup",
            target_type="backup",
            target_id=None,
            detail={"mode": "auto", "time_cost_ms": time_cost_ms},
            error_code="auto_backup_cleanup_failed",
            error_message=str(e),
        )
        write_job_state(
            conn,
            job_repo=job_repo,
            job_key=job_key,
            last_run_time=now,
            last_run_detail=canonical_json({"error": str(e), "time_cost_ms": time_cost_ms}),
            logger=logger,
        )
        return False


def run_auto_log_cleanup(
    conn,
    *,
    job_repo,
    now: datetime,
    keep_days: int,
    min_keep_logs: int,
    max_log_delete_per_run: int,
    job_key: str,
    logger,
    op_logger,
) -> bool:
    t0 = time.time()
    try:
        with TransactionManager(conn).transaction():
            deleted, meta = cleanup_operation_logs_with_limit(
                conn,
                keep_days=keep_days,
                min_keep_logs=min_keep_logs,
                max_delete=max_log_delete_per_run,
            )
        time_cost_ms = int((time.time() - t0) * 1000)
        detail = {
            "mode": "auto",
            "keep_days": keep_days,
            "deleted_count": deleted,
            "min_keep_logs": min_keep_logs,
            "max_delete_per_run": max_log_delete_per_run,
            "time_cost_ms": time_cost_ms,
            **meta,
        }
        status = classify_maintenance_result(detail, "auto_log_cleanup")
        detail["status"] = status
        write_oplog(
            conn,
            op_logger=op_logger,
            logger=logger,
            level=maintenance_oplog_level(status),
            module="system",
            action="logs_cleanup",
            target_type="operation_log",
            target_id=None,
            detail=detail,
        )
        write_job_state(
            conn,
            job_repo=job_repo,
            job_key=job_key,
            last_run_time=now,
            last_run_detail=canonical_json(
                {"deleted_count": deleted, "status": status, "time_cost_ms": time_cost_ms, **meta}
            ),
            logger=logger,
        )
        return True
    except Exception as e:
        safe_log(logger, "error", f"自动清理操作日志失败：{e}")
        time_cost_ms = int((time.time() - t0) * 1000)
        write_oplog(
            conn,
            op_logger=op_logger,
            logger=logger,
            level="error",
            module="system",
            action="logs_cleanup",
            target_type="operation_log",
            target_id=None,
            detail={"mode": "auto", "time_cost_ms": time_cost_ms},
            error_code="auto_log_cleanup_failed",
            error_message=str(e),
        )
        write_job_state(
            conn,
            job_repo=job_repo,
            job_key=job_key,
            last_run_time=now,
            last_run_detail=canonical_json({"error": str(e), "time_cost_ms": time_cost_ms}),
            logger=logger,
        )
        return False


def run_auto_receipt_cleanup(
    conn,
    *,
    job_repo,
    now: datetime,
    keep_days: int,
    min_keep_receipts: int,
    max_receipt_delete_per_run: int,
    job_key: str,
    logger,
    op_logger,
) -> bool:
    t0 = time.time()
    try:
        with TransactionManager(conn).transaction(begin_immediate=True):
            deleted, meta = cleanup_command_receipts_with_limit(
                conn,
                keep_days=keep_days,
                min_keep_receipts=min_keep_receipts,
                max_delete=max_receipt_delete_per_run,
            )
            time_cost_ms = int((time.time() - t0) * 1000)
            status = "completed" if deleted > 0 else "skipped"
            job_repo.set_last_run(
                job_key,
                last_run_time=format_job_time(now),
                last_run_detail=canonical_json(
                    {"deleted_count": deleted, "status": status, "time_cost_ms": time_cost_ms, **meta}
                ),
            )
        if deleted > 0:
            detail = {
                "mode": "auto",
                "keep_days": keep_days,
                "deleted_count": deleted,
                "status": status,
                "time_cost_ms": time_cost_ms,
                **meta,
            }
            write_oplog(
                conn,
                op_logger=op_logger,
                logger=logger,
                level="info",
                module="system",
                action="receipts_cleanup",
                target_type="command_receipt",
                target_id=None,
                detail=detail,
            )
        return True
    except Exception as e:
        reraise_if_sqlite_lock(e)
        safe_log(logger, "error", f"自动清理命令回执失败：{e}")
        time_cost_ms = int((time.time() - t0) * 1000)
        write_oplog(
            conn,
            op_logger=op_logger,
            logger=logger,
            level="error",
            module="system",
            action="receipts_cleanup",
            target_type="command_receipt",
            target_id=None,
            detail={"mode": "auto", "time_cost_ms": time_cost_ms},
            error_code="auto_receipt_cleanup_failed",
            error_message=str(e),
        )
        write_job_state(
            conn,
            job_repo=job_repo,
            job_key=job_key,
            last_run_time=now,
            last_run_detail=canonical_json({"error": str(e), "time_cost_ms": time_cost_ms}),
            logger=logger,
        )
        return False
