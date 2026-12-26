"""Bounded runtime/operation log windows and full backup metadata, without writes."""

import os
from datetime import datetime

from core.infrastructure.safe_files import stat_regular_file
from core.models.operation_log import public_operation_log_detail_text
from core.models.operation_log_labels import operation_log_summary
from core.models.workbench_system import normalize_log_level
from core.services.system.runtime_log_reader import LOG_FILE_CHOICES, NO_ANCHOR_HEAD, read_log_entries_tail
from core.services.workbench.messages import stored_utc_text
from core.shared.strict_json import canonical_json
from data.repositories.operation_log_repo import OperationLogRepository


def truncate_text(text: object, limit: int = 8192) -> str:
    result = "" if text is None else str(text)
    return result[:limit] + ("\n[展示长度已截断]" if len(result) > limit else "")


def backup_file_signature(info: os.stat_result):
    return {"size": info.st_size, "mtime_ns": info.st_mtime_ns, "inode": info.st_ino, "device": info.st_dev}


def backup_signature(path):
    return backup_file_signature(stat_regular_file(path))


def backup_records(directory):
    rows, issues = [], []
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return rows, [{"code": "directory_missing", "message": "备份目录尚不存在。"}]
    except OSError:
        return rows, [
            {
                "code": "directory_unreadable",
                "message": "备份目录无法读取，当前无法列出备份文件。请检查备份目录权限或让维护人员排查。",
            }
        ]
    for name in sorted(names, reverse=True):
        if not name.startswith("aps_backup_") or not name.endswith(".db"):
            continue
        try:
            signature = backup_signature(os.path.join(directory, name))
        except OSError:
            issues.append(
                {
                    "code": "file_unreadable",
                    "message": "有备份文件读不到（可能不是真正的备份文件），没有列进可以操作的备份。请让维护人员检查备份目录。",
                }
            )
            continue
        kind = next(
            (suffix for suffix in ("before_restore", "manual", "auto", "exit") if "_" + suffix in name), "unknown"
        )
        rows.append(
            {
                "key": canonical_json(["backup_file", name, signature]),
                "filename": name,
                "time": datetime.fromtimestamp(signature["mtime_ns"] / 1e9).strftime("%Y-%m-%dT%H:%M:%S"),
                "size_bytes": signature["size"],
                "type": kind,
                "status": "unverified",
                "summary": name,
                "body": "",
                "_signature": signature,
            }
        )
    return rows, issues


def _runtime_entry_time(head: str):
    raw = head[1:20] if head.startswith("[") else head[:19]
    try:
        return datetime.strptime(raw, "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


def _runtime_rows(log_dir, name):
    path = os.path.join(log_dir, name)
    try:
        entries = read_log_entries_tail(path, max_entries=201)
    except FileNotFoundError:
        return [], {"source": name, "state": "missing", "window": 200, "count": None, "truncated": False}
    rows = []
    for item in entries[:200]:
        time = _runtime_entry_time(item["head"])
        rows.append(
            {
                "key": canonical_json(["runtime", name, item["_origin"]]),
                "time": time,
                "type": "runtime",
                "status": "recorded",
                "level": item["level"],
                "file": name,
                "summary": truncate_text(item["head"], 1000),
                "body": truncate_text(item["body"]),
                "content_truncated": len(item["body"]) > 8192 or "中段已截断" in item["body"],
            }
        )
    boundary_unknown = any(item["head"] == NO_ANCHOR_HEAD for item in entries)
    return rows, {
        "source": name,
        "state": "available" if rows else "empty",
        "window": 200,
        "count": len(rows),
        "truncated": len(entries) > 200 or boundary_unknown,
        "boundary_unknown": boundary_unknown,
    }


def log_records(conn, log_dir, logger):
    rows, sources = [], []
    for name in LOG_FILE_CHOICES:
        try:
            items, state = _runtime_rows(log_dir, name)
            rows.extend(items)
            sources.append(state)
        except OSError:
            logger.exception("系统工作区运行日志读取失败")
            sources.append(
                {
                    "source": name,
                    "state": "error",
                    "window": 200,
                    "count": None,
                    "truncated": False,
                    "message": "日志文件读不到，请让维护人员检查日志文件。",
                }
            )
    try:
        operations = OperationLogRepository(conn, logger=logger).list_recent(limit=501)
        # 整个窗口投影成功后才发布：中途出错时不留半截日志行，与来源的 error 状态一致。
        operation_rows = []
        for item in operations[:500]:
            summary = truncate_text(operation_log_summary(item.module, item.action), 1000)
            body = truncate_text(public_operation_log_detail_text(item.detail) + "\n" + str(item.error_message or ""))
            operation_rows.append(
                {
                    "key": canonical_json(["OperationLogs", str(item.id)]),
                    "time": stored_utc_text(item.log_time).replace(" ", "T") if item.log_time else None,
                    "type": "operation",
                    "status": "recorded",
                    "level": normalize_log_level(item.log_level),
                    "file": "OperationLogs",
                    "summary": summary,
                    "body": body,
                    "content_truncated": "展示长度已截断" in body,
                }
            )
        rows.extend(operation_rows)
        sources.append(
            {
                "source": "OperationLogs",
                "state": "available" if operations else "empty",
                "window": 500,
                "count": len(operation_rows),
                "truncated": len(operations) > 500,
            }
        )
    except Exception:
        logger.exception("系统工作区操作日志读取失败")
        sources.append(
            {
                "source": "OperationLogs",
                "state": "error",
                "window": 500,
                "count": None,
                "truncated": False,
                "message": "操作日志读取失败，请刷新重试。",
            }
        )
    return rows, sources
