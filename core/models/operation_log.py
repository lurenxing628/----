from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from core.models.content import StoredJsonCorrupt, read_stored_json


@dataclass
class OperationLog:
    id: int
    log_time: Optional[str] = None
    log_level: str = "INFO"
    module: str = ""
    action: str = ""
    target_type: Optional[str] = None
    target_id: Optional[str] = None
    operator: Optional[str] = None
    detail: Optional[str] = None  # JSON 字符串
    error_code: Optional[str] = None
    error_message: Optional[str] = None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> OperationLog:
        log_level = str(row["log_level"] or "").strip()
        if not log_level:
            raise ValueError("OperationLogs.log_level cannot be empty")
        return cls(
            id=row["id"],
            log_time=row["log_time"],
            log_level=log_level,
            module=str(row["module"]),
            action=str(row["action"]),
            target_type=row["target_type"],
            target_id=row["target_id"],
            operator=row["operator"],
            detail=row["detail"],
            error_code=row["error_code"],
            error_message=row["error_message"],
        )


def public_operation_log_detail_text(detail: Any) -> str:
    """Display text of one stored OperationLogs.detail: NULL, or ``canonical_json`` of an object (logging.py)."""
    if detail is None:
        return "-"
    # 日志页遇到坏详情也要能打开：存的不是严格 JSON 对象（含重复键、非有限数字）时照原文显示。
    try:
        value = read_stored_json(detail, dict)
    except StoredJsonCorrupt:
        return str(detail).strip() or "-"
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
