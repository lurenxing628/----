"""Read-model composition, independent from Flask transport and export rendering.

``WorkbenchCalibrationService`` reads stored rows inside the caller's read snapshot; ``evaluate_calibration``,
``calibration_workspace``, ``export_suggestions`` and ``suggestion_detail`` only work on facts
already read, so they run after the read transaction is released.
"""

from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence

from core.models.workbench_calibration import METHOD_VERSION, CalibrationQuery
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.execution.ledger_reader import ExecutionLedgerReadScope
from core.shared.pagination import page_count

from .facts import (
    DEFAULT_DETAIL_SAMPLE_PAGING,
    CalibrationFacts,
    DetailSamplePageRequest,
    project_detail_samples,
    project_sample_reports,
    read_single_template_row,
)
from .method import CalibrationSuggestion, calibration_method_spec, public_sample
from .samples import active_sample_reports, template_snapshot_text
from .table import filter_rows
from .template_lineage_calibration import CalibrationEvaluation

_NOT_IN_FILTER_MESSAGE = "这条建议不在当前筛选结果里。数据可能已更新，请刷新后重新选择。"

_SORT_KEYS: Dict[str, Callable[[CalibrationSuggestion], Any]] = {
    "part_no": lambda row: row.part_no,
    "operation_label": lambda row: row.operation_label,
    "old_unit_hours": lambda row: row.old_unit_us,
    "suggested_unit_hours": lambda row: row.suggested_unit_us,
    "sample_count": lambda row: row.sample_count,
    "absolute_deviation_percent": lambda row: row.absolute_deviation_percent,
    "status": lambda row: row.status,
}


def _matches_status(row: CalibrationSuggestion, status: str) -> bool:
    if status == "collecting":
        return row.status == "insufficient_data" and row.sample_count > 0
    if status == "has_samples":
        return row.sample_count > 0
    return row.status == status


def _base_suggestions(
    rows: Sequence[CalibrationSuggestion], query: CalibrationQuery
) -> Sequence[CalibrationSuggestion]:
    """应用除 status 以外的全部内存筛选条件（偏差、列筛选；搜索词/来源/零件已在读模板时应用）。"""
    selected = rows if query.deviation == "all" else [row for row in rows if row.over_20_percent]
    return filter_rows(selected, query.column_filters)


def _sort_suggestions(rows: Sequence[CalibrationSuggestion], query: CalibrationQuery) -> List[CalibrationSuggestion]:
    # Unknowns remain last in both directions; identity is the stable tie breaker.
    key_fn = _SORT_KEYS[query.sort]
    known = [row for row in rows if key_fn(row) is not None]
    unknown = [row for row in rows if key_fn(row) is None]
    known.sort(key=lambda row: row.template_operation_ref)
    known.sort(key=key_fn, reverse=query.direction == "desc")
    unknown.sort(key=lambda row: row.template_operation_ref)
    return known + unknown


def filtered_suggestions(
    rows: Sequence[CalibrationSuggestion], query: CalibrationQuery
) -> Sequence[CalibrationSuggestion]:
    matched = rows if query.status == "all" else [row for row in rows if _matches_status(row, query.status)]
    return _base_suggestions(matched, query)


def calibration_workspace(
    evaluation: CalibrationEvaluation,
    query: CalibrationQuery,
    *,
    clamp_page: bool,
    check_suggestion_ref: Optional[str],
    generated_at: str,
) -> Dict[str, Any]:
    """One list page of the filtered, sorted suggestions and the base-set summary.

    Summary card counts are computed over the base set (all filters except ``status``) so clicking a status card
    filters the table without zeroing the other cards. ``check_suggestion_ref`` asks whether that suggestion is in the
    complete filtered result (any page); the answer is ``checked_suggestion``, and an unknown ref is simply not in it."""
    base_rows = _base_suggestions(evaluation.rows, query)
    matched_rows = (
        base_rows if query.status == "all" else [row for row in base_rows if _matches_status(row, query.status)]
    )
    rows = _sort_suggestions(matched_rows, query)
    total = len(rows)
    pages = page_count(total, query.size)
    if clamp_page:
        number = min(query.number, pages)
    else:
        if query.number > pages:
            raise WorkbenchCommandRejected("snapshot_stale", "列表已更新，页码超出当前页数，请刷新列表。", 409)
        number = query.number
    start = (number - 1) * query.size
    items = [row.to_list_item(generated_at=generated_at) for row in rows[start : start + query.size]]
    result: Dict[str, Any] = {
        "scope": query.scope(),
        "method_version": METHOD_VERSION,
        "method": calibration_method_spec(),
        "source_constraints": [item.to_dict() for item in evaluation.source_constraints],
        "summary": {
            "total": len(base_rows),
            "suggested": sum(row.status == "suggested" for row in base_rows),
            "collecting": sum(_matches_status(row, "collecting") for row in base_rows),
            "insufficient_data": sum(row.status == "insufficient_data" for row in base_rows),
            "over_20_percent": sum(row.over_20_percent for row in base_rows),
        },
        "exports": {
            "formats": ["csv", "xlsx"],
        },
        "items": items,
        "page": {"number": number, "size": query.size, "total": total, "pages": pages},
    }
    if check_suggestion_ref is not None:
        result["checked_suggestion"] = {
            "suggestion_ref": check_suggestion_ref,
            "in_scope": any(row.template_operation_ref == check_suggestion_ref for row in rows),
        }
    return result


def export_suggestions(evaluation: CalibrationEvaluation, query: CalibrationQuery) -> List[CalibrationSuggestion]:
    """Every filtered suggestion an export writes, in list order; an empty filter is refused before any report
    version is read."""
    rows = filtered_suggestions(evaluation.rows, query)
    if not rows:
        raise WorkbenchCommandRejected("empty_export", "当前筛选范围没有可导出的建议行。", 422)
    return _sort_suggestions(rows, query)


def suggestion_detail(detail, query: CalibrationQuery, *, as_of: datetime) -> Dict[str, Any]:
    """One suggestion and its bounded visible sample pages (active reports only; correction histories load on demand)."""
    loaded = detail["loaded"]
    if not filtered_suggestions((loaded.suggestion,), query):
        raise WorkbenchCommandRejected("entity_not_found", _NOT_IN_FILTER_MESSAGE, 404)
    samples_by_ref, sample_revisions = project_detail_samples(loaded, as_of=as_of)
    ordered_refs = list(loaded.selected_refs) + list(loaded.excluded_page_refs) + list(loaded.unbound_page_refs)
    samples = [public_sample(active_sample_reports(samples_by_ref[ref])) for ref in ordered_refs]
    return {
        "scope": query.scope(),
        "method_version": METHOD_VERSION,
        "method": calibration_method_spec(),
        "source_constraints": [item.to_dict() for item in loaded.source_constraints],
        "exports": {
            "formats": ["csv", "xlsx"],
        },
        "suggestion": loaded.suggestion.to_export_dict(
            template_snapshot=template_snapshot_text(loaded.template.operation_ref, loaded.template.revision),
            sample_revisions=sample_revisions,
            snapshot=detail["snapshot"],
            generated_at=as_of.isoformat(timespec="seconds"),
        ),
        "samples": samples,
        "sample_pages": loaded.sample_pages,
    }


def sample_reports_detail(loaded_reports: Dict[str, Any]) -> Dict[str, Any]:
    """Project one sample's effective reports and full correction histories outside any read transaction."""
    return project_sample_reports(loaded_reports["row"], loaded_reports["ledger"])


class WorkbenchCalibrationService(CalibrationFacts):
    def read_detail(
        self,
        ledger_scope: ExecutionLedgerReadScope,
        query,
        suggestion_ref: str,
        *,
        bind_snapshot,
        sample_paging: DetailSamplePageRequest = DEFAULT_DETAIL_SAMPLE_PAGING,
    ):
        """The stored facts of one suggestion's summary and visible sample pages; ``suggestion_ref`` is already validated."""
        snapshot = self._bind(bind_snapshot)
        as_of = datetime.fromisoformat(snapshot["as_of"])
        part_identity = self._resolve_part_identity(query)
        template = read_single_template_row(self.repo, suggestion_ref, query, part_identity=part_identity)
        if template is None:
            raise WorkbenchCommandRejected("entity_not_found", _NOT_IN_FILTER_MESSAGE, 404)
        return {
            "loaded": self.load_detail_template(ledger_scope, template, as_of=as_of, paging=sample_paging),
            "snapshot": snapshot,
        }

    def read_sample_reports(
        self,
        ledger_scope: ExecutionLedgerReadScope,
        query,
        suggestion_ref: str,
        sample_ref: str,
        *,
        bind_snapshot,
    ):
        """On-demand full report history load for one sample belonging to ``suggestion_ref`` under the same snapshot."""
        snapshot = self._bind(bind_snapshot)
        part_identity = self._resolve_part_identity(query)
        template = read_single_template_row(self.repo, suggestion_ref, query, part_identity=part_identity)
        if template is None:
            raise WorkbenchCommandRejected("entity_not_found", _NOT_IN_FILTER_MESSAGE, 404)
        row, ledger = self.load_sample_reports(ledger_scope, template, sample_ref)
        return {"row": row, "ledger": ledger, "snapshot": snapshot}
