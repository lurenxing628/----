"""Ordinary SQLite command outcomes; not background jobs or file restoration."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Sequence

if TYPE_CHECKING:
    from typing_extensions import TypeGuard


class WorkbenchCommandRejected(ValueError):
    def __init__(self, code: str, message: str, status: int = 409, *, fields: Sequence[str] = (),
                 conflicts: Optional[List[Dict[str, Any]]] = None, row_number: Optional[int] = None):
        super().__init__(message)
        self.code = code
        self.status = status
        # Input paths the rejection points at (dotted, rooted at the request's input); empty for whole-command
        # rejections. Each becomes one {path, message} row of the envelope, carrying this rejection's message.
        self.fields: Sequence[str] = fields
        # Public business conflicts remain available through every API rejection boundary.
        self.conflicts: List[Dict[str, Any]] = [] if conflicts is None else conflicts
        self.row_number = row_number


# A command or preview body whose keys are not the entry's declared set.
SHAPE_REJECTED = "提交内容缺少必填项或含有多余项，这次操作没有执行。请刷新页面后重试。"


_REQUEST_KEY = re.compile(r"[A-Za-z0-9_-]{16,128}")


def is_request_key(value: object) -> TypeGuard[str]:
    """操作编号的形式：16–128 位字母、数字、下划线或连字符。只判形式，各边界自报自己的错误。"""
    return isinstance(value, str) and _REQUEST_KEY.fullmatch(value) is not None


def validate_request_key(value: object) -> str:
    """外部提交或地址里的操作编号：形式不对是用户输入错误（400）。"""
    if not is_request_key(value):
        raise WorkbenchCommandRejected("invalid_input", "操作编号无效，请刷新页面后重新提交。", 400)
    return value


@dataclass(frozen=True)
class WorkbenchCommandOutcome:
    result: str
    data: Any
    warnings: List[Dict[str, Any]] = field(default_factory=list)
    history_revision: Optional[int] = None
    after_receipt: Optional[Callable[[str, str], None]] = field(default=None, repr=False, compare=False)

    def payload(self) -> Dict[str, Any]:
        if self.result not in ("committed", "unchanged"):
            raise ValueError("普通数据库命令的结果状态无效。")
        if not isinstance(self.warnings, list):
            raise ValueError("命令警告必须是列表。")
        return {"result": self.result, "data": self.data, "warnings": self.warnings}
