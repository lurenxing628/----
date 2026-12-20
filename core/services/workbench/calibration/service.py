"""Read-model composition, independent from Flask transport and export rendering.

``WorkbenchCalibrationService`` reads stored rows inside the caller's read snapshot; ``evaluate_calibration``,
``calibration_workspace``, ``export_suggestions``, ``export_rows`` and ``suggestion_detail`` only work on facts
already read, so they run after the read transaction is released.
"""

from datetime import datetime
from typing import Optional

from core.models.workbench_calibration import METHOD_VERSION
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.execution.ledger_reader import ExecutionLedgerReadScope
from core.shared.pagination import page_count

from .facts import CalibrationFacts, project_single_template, read_single_template_row
from .method import calibration_method_spec, public_sample, public_suggestion
from .samples import ensure_sample_reports, populate_selected_revisions
from .table import filter_rows

_NOT_IN_FILTER_MESSAGE = "这条建议不在当前筛选结果里。数据可能已更新，请刷新后重新选择。"
_LIST_OMITTED_FIELDS = ("sample_refs", "exclusion_reasons")


def _matches_status(row, status: str) -> bool:
    if status == "all":
        return True
    if status == "collecting":
        return row["status"] == "insufficient_data" and row["sample_count"] > 0
    if status == "has_samples":
        return row["sample_count"] > 0
    return row["status"] == status


def _base_suggestions(rows, query, *, cell_cache):
    """应用除 status 以外的全部内存筛选条件（偏差、列筛选；搜索词/来源/零件已在读模板时应用）。"""
    selected = rows if query.deviation == "all" else [row for row in rows if row["over_20_percent"]]
    return filter_rows(selected, query.column_filters, cell_cache=cell_cache)


def _sort_suggestions(rows, query):
    # Unknowns remain last in both directions; identity is the stable tie breaker.
    known = [row for row in rows if row[query.sort] is not None]
    unknown = [row for row in rows if row[query.sort] is None]
    known.sort(key=lambda row: row["suggestion_ref"])
    known.sort(key=lambda row: row[query.sort], reverse=query.direction == "desc")
    unknown.sort(key=lambda row: row["suggestion_ref"])
    return known + unknown


def filtered_suggestions(rows, query, *, cell_cache):
    matched = rows if query.status == "all" else [row for row in rows if _matches_status(row, query.status)]
    return _base_suggestions(matched, query, cell_cache=cell_cache)


def calibration_workspace(
    facts,
    query,
    *,
    clamp_page: bool,
    check_suggestion_ref: Optional[str],
    cell_cache,
    generated_at: str,
):
    """One list page of the filtered, sorted suggestions and the base-set summary.

    Summary card counts are computed over the base set (all filters except ``status``) so clicking a status card
    filters the table without zeroing the other cards. ``check_suggestion_ref`` asks whether that suggestion is in the
    complete filtered result (any page); the answer is ``checked_suggestion``, and an unknown ref is simply not in it."""
    base_rows = _base_suggestions(facts["rows"], query, cell_cache=cell_cache)
    matched_rows = base_rows if query.status == "all" else [row for row in base_rows if _matches_status(row, query.status)]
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
    items = [
        {
            key: (
                generated_at
                if key == "generated_at"
                else ([dict(reason) for reason in value] if key == "blocked_reasons" else value)
            )
            for key, value in row.items()
            if key not in _LIST_OMITTED_FIELDS
        }
        for row in rows[start : start + query.size]
    ]
    result = {
        "scope": query.scope(),
        "method_version": METHOD_VERSION,
        "method": calibration_method_spec(),
        "source_constraints": [dict(item) for item in facts["source_constraints"]],
        "summary": {
            "total": len(base_rows),
            "suggested": sum(row["status"] == "suggested" for row in base_rows),
            "collecting": sum(_matches_status(row, "collecting") for row in base_rows),
            "insufficient_data": sum(row["status"] == "insufficient_data" for row in base_rows),
            "over_20_percent": sum(row["over_20_percent"] for row in base_rows),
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
            "in_scope": any(row["suggestion_ref"] == check_suggestion_ref for row in rows),
        }
    return result


def export_suggestions(facts, query, *, cell_cache):
    """Every filtered suggestion an export writes, in list order; an empty filter is refused before any report
    version is read."""
    rows = filtered_suggestions(facts["rows"], query, cell_cache=cell_cache)
    if not rows:
        raise WorkbenchCommandRejected("empty_export", "当前筛选范围没有可导出的建议行。", 422)
    return _sort_suggestions(rows, query)


def export_rows(facts, rows, revision_refs, *, snapshot):
    """The export's rows, each with its template version, its selected samples' report versions and the export's
    bound ``snapshot``."""
    return populate_selected_revisions(rows, facts["samples_by_ref"], revision_refs, snapshot=snapshot)


def suggestion_detail(detail, query, *, as_of: datetime):
    """One suggestion and its samples projected from ``detail``, report DTOs and correction histories included."""
    projected = project_single_template(detail["loaded"], as_of=as_of)
    row = public_suggestion(projected["row"])
    if not filtered_suggestions([row], query, cell_cache=None):
        raise WorkbenchCommandRejected("entity_not_found", _NOT_IN_FILTER_MESSAGE, 404)
    samples = [
        public_sample(ensure_sample_reports(sample, report_histories=projected["report_histories"]))
        for sample in projected["linked_samples"] + projected["unbound_samples"]
    ]
    return {
        "scope": query.scope(),
        "method_version": METHOD_VERSION,
        "method": calibration_method_spec(),
        "source_constraints": projected["source_constraints"],
        "exports": {
            "formats": ["csv", "xlsx"],
        },
        "suggestion": {**row, **detail["snapshot"]},
        "samples": samples,
    }


class WorkbenchCalibrationService(CalibrationFacts):
    def read_detail(
        self,
        ledger_scope: ExecutionLedgerReadScope,
        query,
        suggestion_ref: str,
        *,
        bind_snapshot,
    ):
        """The stored facts of one suggestion; ``suggestion_ref`` is already a validated public ref."""
        snapshot = self._bind(bind_snapshot)
        part_identity = self._resolve_part_identity(query)
        template = read_single_template_row(
            self.repo, suggestion_ref, query, part_identity=part_identity
        )
        if template is None:
            raise WorkbenchCommandRejected("entity_not_found", _NOT_IN_FILTER_MESSAGE, 404)
        return {"loaded": self.load_single_template(ledger_scope, template), "snapshot": snapshot}
