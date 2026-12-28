"""System-only request contracts; no resource namespace or database identities."""

import re
from datetime import datetime
from typing import Any, Dict, FrozenSet, Optional, TypedDict, overload

from core.models.workbench_command import SHAPE_REJECTED, WorkbenchCommandRejected
from core.shared.key_sets import keys_conform


class MaintenanceAdmissionRejected(WorkbenchCommandRejected):
    """系统维护在发布 accepted 外部记录之前的明确 503 拒绝：保证磁盘尚未落盘本次 job_ref。"""

    def __init__(self, code: str, message: str):
        super().__init__(code, message, 503)


CONFIG_FIELDS = (
    "auto_backup_enabled",
    "auto_backup_interval_minutes",
    "auto_backup_cleanup_enabled",
    "auto_backup_keep_days",
    "auto_backup_cleanup_interval_minutes",
    "auto_log_cleanup_enabled",
    "auto_log_cleanup_keep_days",
    "auto_log_cleanup_interval_minutes",
)
TERMINAL_STATES = frozenset(("succeeded", "failed", "rolled_back"))
JOB_STATES = TERMINAL_STATES | frozenset(
    (
        "accepted",
        "checking",
        "protecting",
        "restoring",
        "rolling_back",
        "rollback_failed",
        "recovery_required",
    )
)
RESTORE_DISABLED = "此功能尚未开通，现在不能切换数据库。"
LOG_LEVELS = ("INFO", "WARNING", "ERROR", "DEBUG", "CRITICAL", "UNKNOWN")
# 日志导出里给用户看的中文标签；前端 SystemMaintenanceRecords.jsx 有同名字典，两边措辞必须一致。
LOG_SOURCE_LABELS = {
    "aps.log": "主日志（aps.log）",
    "aps_error.log": "错误日志（aps_error.log）",
    "launcher.log": "启动日志（launcher.log）",
    "OperationLogs": "操作记录",
}
LOG_RECORD_TYPE_LABELS = {"runtime": "运行日志", "operation": "操作记录"}
LOG_RECORD_STATUS_LABELS = {"recorded": "已记录"}
LOG_LEVEL_LABELS = {
    "INFO": "信息",
    "WARNING": "警告",
    "ERROR": "错误",
    "DEBUG": "调试",
    "CRITICAL": "严重",
    "UNKNOWN": "未知",
}
# 操作日志历史写的是 WARN，运行日志文件写的是 WARNING；读取时统一成 WARNING，存储不动。
_LOG_LEVEL_ALIASES = {"WARN": "WARNING"}


@overload
def normalize_log_level(value: str) -> str: ...


@overload
def normalize_log_level(value: None) -> None: ...


def normalize_log_level(value: Optional[str]) -> Optional[str]:
    """把同义的日志级别写法归一，供筛选匹配和返回值共用。"""
    if value is None:
        return None
    return _LOG_LEVEL_ALIASES.get(value, value)


def log_level_label(value: Optional[str]) -> str:
    """导出与展示用的中文级别名。"""
    level = normalize_log_level(value)
    if level is None:
        return "未读取"
    return LOG_LEVEL_LABELS.get(level, level or "未读取")


class SystemQuery(TypedDict):
    query: str
    record_kind: str
    type: str
    status: str
    level: str
    file: str
    start: str
    end: str
    page: int
    page_size: int


QUERY_FIELDS: FrozenSet[str] = frozenset(
    (
        "query",
        "record_kind",
        "type",
        "status",
        "level",
        "file",
        "start",
        "end",
        "page",
        "page_size",
        "log_window_ref",
    )
)
BACKUP_NOTE_MAX_LENGTH = 200
RECORD_KINDS = ("", "backup_file", "maintenance_event")


_MAINTENANCE_JOB_REF = re.compile(r"[a-f0-9]{32}")


def is_maintenance_job_ref(value: object) -> bool:
    """系统维护作业编号（维护日志按它命名记录文件）：32 位小写十六进制。只判形式，各入口自报自己的错误。"""
    return type(value) is str and _MAINTENANCE_JOB_REF.fullmatch(value) is not None


def validate_maintenance_job_ref(reference):
    """维护记录查询编号：32 位小写十六进制作业编号（``is_maintenance_job_ref``）。"""
    if not is_maintenance_job_ref(reference):
        raise WorkbenchCommandRejected("invalid_input", "这个维护记录编号无效，请重新打开维护页。", 400)
    return reference


def normalize_backup_note(value: object) -> str:
    """外部输入的备份备注：须为无空字节的字符串，去首尾空白且不超过 200 字，空串归一为 ""。"""
    if type(value) is not str or "\x00" in value:
        raise WorkbenchCommandRejected(
            "invalid_input",
            "备份备注填写不对，这次没有新增备份。请修改后重试。",
            422,
            fields=("note",),
        )
    text = value.strip()
    if len(text) > BACKUP_NOTE_MAX_LENGTH:
        raise WorkbenchCommandRejected(
            "invalid_input",
            "备份备注最多 200 个字，这次没有新增备份。请精简后重试。",
            422,
            fields=("note",),
        )
    return text


def admit_file_action_input(action: str, value: object) -> Dict[str, Any]:
    """系统文件维护命令入参的一次性边界准入（兼容旧的空入参 create 与仅含 backup_ref 的 delete/restore）。"""
    if action == "create":
        if not keys_conform(value, (), ("job_ref", "note")):
            raise WorkbenchCommandRejected("invalid_input", SHAPE_REJECTED, 400)
        note = normalize_backup_note(value["note"]) if "note" in value else ""
        backup_ref = None
    else:
        if not keys_conform(value, ("backup_ref",), ("job_ref",)):
            raise WorkbenchCommandRejected("invalid_input", SHAPE_REJECTED, 400)
        note = ""
        backup_ref = value["backup_ref"]
    job_ref: Optional[str] = None
    if "job_ref" in value:
        raw_ref = value["job_ref"]
        if not is_maintenance_job_ref(raw_ref):
            raise WorkbenchCommandRejected(
                "invalid_input",
                "维护编号格式不对，这次操作没有执行。请刷新页面后重试。",
                400,
                fields=("job_ref",),
            )
        job_ref = raw_ref
    return {"job_ref": job_ref, "note": note, "backup_ref": backup_ref}


def system_object(value, required):
    if not keys_conform(value, required):
        raise WorkbenchCommandRejected("invalid_input", SHAPE_REJECTED, 400)
    return value


def config_int_max(key: str) -> int:
    return 365 if key.endswith("_days") else 1440


def config_input(value):
    system_object(value, CONFIG_FIELDS)
    for key in CONFIG_FIELDS:
        raw = value[key]
        if key.endswith("_enabled"):
            if not (isinstance(raw, str) and raw in ("yes", "no")):
                raise WorkbenchCommandRejected(
                    "invalid_input",
                    "维护开关设置不对，这次保存没有生效。请选择开启或关闭后重新保存。",
                    422,
                    fields=(key,),
                )
        else:
            limit = config_int_max(key)
            if not (type(raw) is int and 1 <= raw <= limit):
                unit = "天" if key.endswith("_days") else "分钟"
                raise WorkbenchCommandRejected(
                    "invalid_input",
                    f"请输入 1～{limit} 之间的整数（单位：{unit}），这次保存没有生效。",
                    422,
                    fields=(key,),
                )
    return value


def _query_dates(result):
    for key in ("start", "end"):
        if result[key]:
            try:
                # 只认 ASCII 数字：Python 的 \d 和 strptime 都会放过全角数字，全角日期会按字符串比较筛错。
                if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", result[key]):
                    raise ValueError()
                datetime.strptime(result[key], "%Y-%m-%d")
            except ValueError as exc:
                raise WorkbenchCommandRejected(
                    "invalid_input", "筛选日期填写不对，请按 2026-09-13 这样填写。", 422
                ) from exc
    if result["start"] and result["end"] and result["start"] > result["end"]:
        raise WorkbenchCommandRejected("invalid_input", "开始日期不能晚于结束日期。", 422)


def _query_pagination(value: Dict[str, str]):
    result = {}
    for key, default in (("page", 1), ("page_size", 10)):
        raw = value.get(key, str(default))
        # 全角数字会被 int() 读成别的页码，只认 ASCII 数字。
        if not re.fullmatch(r"[1-9][0-9]{0,6}", raw):
            raise WorkbenchCommandRejected("invalid_input", "翻页位置已失效，请回到第 1 页重新查询。", 400)
        result[key] = int(raw)
    if result["page_size"] not in (10, 25, 50):
        raise WorkbenchCommandRejected("invalid_input", "每页只能选 10、25 或 50 条。", 400)
    return result


def query_input(value: Dict[str, str], kind) -> SystemQuery:
    """Typed filters from URL arguments the route has already limited to ``QUERY_FIELDS``, one value each."""
    result: Dict[str, str] = {}
    for key in QUERY_FIELDS - {"page", "page_size", "log_window_ref"}:
        item = value.get(key, "")
        if len(item) > 200:
            raise WorkbenchCommandRejected("invalid_input", "筛选条件最多 200 个字。", 400)
        result[key] = item
    _query_dates(result)
    result["level"] = normalize_log_level(result["level"])
    choices = {
        "record_kind": ("",) if kind == "logs" else RECORD_KINDS,
        "type": ("", "runtime", "operation")
        if kind == "logs"
        else (
            "",
            "manual",
            "auto",
            "exit",
            "before_restore",
            "unknown",
            "restore",
            "backup_create",
            "backup_delete",
            "cleanup",
        ),
        "status": ("", "recorded")
        if kind == "logs"
        else ("", "unverified", "partial", "skipped", "unknown") + tuple(sorted(JOB_STATES)),
        "level": ("",) + LOG_LEVELS,
        "file": ("", "aps.log", "aps_error.log", "launcher.log", "OperationLogs"),
    }
    if any(result[key] not in items for key, items in choices.items()):
        raise WorkbenchCommandRejected("invalid_input", "不支持这个日志来源、类型或状态的筛选条件，请重新选择。", 400)
    pagination = _query_pagination(value)
    return SystemQuery(
        query=result["query"],
        record_kind=result["record_kind"],
        type=result["type"],
        status=result["status"],
        level=result["level"],
        file=result["file"],
        start=result["start"],
        end=result["end"],
        page=pagination["page"],
        page_size=pagination["page_size"],
    )


def record_matches_query(row, query, *, normalized_text: str) -> bool:
    if any(query[key] and query[key] != row.get(key) for key in ("type", "status", "level", "file")):
        return False
    day = (row.get("time") or "")[:10]
    if (query["start"] and (not day or day < query["start"])) or (query["end"] and (not day or day > query["end"])):
        return False
    return (
        not normalized_text
        or normalized_text
        in " ".join(
            str(row.get(key) or "") for key in ("summary", "body", "filename", "note", "time", "file", "event_ref")
        ).lower()
    )


def filter_records(rows, query):
    text = query["query"].strip().lower()
    return sorted(
        (row for row in rows if record_matches_query(row, query, normalized_text=text)),
        key=lambda row: row.get("time") or "",
        reverse=True,
    )
