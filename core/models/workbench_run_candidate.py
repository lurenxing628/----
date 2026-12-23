"""Read scopes for permanent run candidates, never formal plan identities."""

from dataclasses import dataclass, field
from typing import NoReturn, Optional

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_plan_scope import request_window
from core.shared.local_datetime import LocalWindow
from core.shared.refs import is_ref
from core.shared.stored_dates import stored_local_iso_datetime

MAX_FACT_BYTES = 64 * 1024 * 1024
MAX_ARTIFACT_BYTES = 32 * 1024 * 1024
MAX_COLLECTION_BYTES = 128 * 1024 * 1024
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_CANDIDATES = 256
_CANDIDATE_WINDOW_MESSAGE = "起止时间要一起填，请按 2026-09-13T08:30:00 这样填写，起点要早于终点。"


def reject(code, message, status=409) -> NoReturn:
    raise WorkbenchCommandRejected(code, message, status)


def reference(value, *, stored=False):
    if not is_ref(value):
        reject(
            "candidate_binding_invalid" if stored else "invalid_input",
            "候选方案或相关记录已失效，请刷新后重新选择。",
            500 if stored else 400,
        )
    return value


def local_time(value):
    parsed = stored_local_iso_datetime(value)
    if parsed is None:
        raise ValueError("Expected factory-local ISO datetime")
    return parsed


@dataclass(frozen=True)
class RunCandidateCatalogScope:
    run_ref: str
    status: str = "all"
    sort: str = "sequence"
    order: str = "asc"
    page: int = 1
    size: int = 20

    def __post_init__(self):
        reference(self.run_ref)
        if (
            self.status not in ("all", "completed", "partial")
            or self.sort not in ("sequence", "label", "task_count")
            or self.order not in ("asc", "desc")
            or type(self.page) is not int
            or not 1 <= self.page <= MAX_CANDIDATES
            or type(self.size) is not int
            or not 1 <= self.size <= 50
        ):
            reject("invalid_input", "候选方案列表的筛选、排序或页码不对，请重新选择。", 400)

    def scope(self):
        return {
            "kind": "run-candidate-catalog",
            "run_ref": self.run_ref,
            "status": self.status,
            "sort": self.sort,
            "order": self.order,
            "size": self.size,
        }


@dataclass(frozen=True)
class RunCandidateReadScope:
    candidate_ref: str
    range_start: Optional[str] = None
    range_end: Optional[str] = None
    batch_ref: Optional[str] = None
    sort: str = "sequence"
    order: str = "asc"
    window: Optional[LocalWindow] = field(init=False, default=None, repr=False, compare=False)

    def __post_init__(self):
        reference(self.candidate_ref)
        if self.batch_ref is not None:
            reference(self.batch_ref)
        if self.sort not in ("sequence", "start", "end") or self.order not in ("asc", "desc"):
            reject("invalid_input", "候选任务排序无效。", 400)
        window = request_window(
            self.range_start,
            self.range_end,
            missing_message=_CANDIDATE_WINDOW_MESSAGE,
            order_message=_CANDIDATE_WINDOW_MESSAGE,
            format_message=_CANDIDATE_WINDOW_MESSAGE,
            nonexistent_message=_CANDIDATE_WINDOW_MESSAGE,
        )
        if window is not None:
            object.__setattr__(self, "window", window)

    def scope(self):
        return {
            "kind": "run-candidate-workspace",
            "candidate_ref": self.candidate_ref,
            "range_start": self.range_start,
            "range_end": self.range_end,
            "batch_ref": self.batch_ref,
            "sort": self.sort,
            "order": self.order,
        }


def blocked_reasons():
    return [
        {"code": "candidate_adoption_preview_required", "message": "正式采用前，请先检查完整候选方案。"},
        {"code": "candidate_draft_not_connected", "message": "调整候选方案需先新增试调草稿。"},
        {"code": "candidate_execution_write_not_connected", "message": "正式采用方案后，才能按计划报工。"},
    ]
