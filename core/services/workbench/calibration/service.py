"""Read-model composition, independent from Flask transport and export rendering.

``WorkbenchCalibrationService`` reads stored rows inside the caller's read snapshot; ``evaluate_calibration``,
``calibration_workspace``, ``export_suggestions``, ``export_rows`` and ``suggestion_detail`` only work on facts
already read, so they run after the read transaction is released.
"""

from datetime import datetime

from core.models.workbench_calibration import METHOD_VERSION
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.execution.ledger_reader import ExecutionLedgerReadScope
from core.shared.pagination import page_count

from .facts import CalibrationFacts, project_single_template, read_single_template_row
from .samples import ensure_sample_reports, populate_selected_revisions
from .table import filter_rows

_NOT_IN_FILTER_MESSAGE = "这条建议不在当前筛选结果里。数据可能已更新，请刷新后重新选择。"
_LIST_OMITTED_FIELDS = ("sample_refs", "sample_revisions", "exclusion_reasons", "template_snapshot")


def filtered_suggestions(rows, query, *, cell_cache=None, sort):
    selected = [
        row
        for row in rows
        if (query.status == "all" or row["status"] == query.status)
        and (query.deviation == "all" or row["over_20_percent"])
    ]
    selected = filter_rows(selected, query.column_filters, cell_cache=cell_cache)
    if not sort:
        return selected
    # Unknowns remain last in both directions; identity is the stable tie breaker.
    known = [row for row in selected if row[query.sort] is not None]
    unknown = [row for row in selected if row[query.sort] is None]
    known.sort(key=lambda row: row["suggestion_ref"])
    known.sort(key=lambda row: row[query.sort], reverse=query.direction == "desc")
    unknown.sort(key=lambda row: row["suggestion_ref"])
    return known + unknown


def calibration_workspace(facts, query, *, clamp_page: bool):
    """One list page of the filtered, sorted suggestions and the filter's summary."""
    rows = filtered_suggestions(facts["rows"], query, sort=True)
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
        {key: value for key, value in row.items() if key not in _LIST_OMITTED_FIELDS}
        for row in rows[start : start + query.size]
    ]
    return {
        "scope": query.scope(),
        "method_version": METHOD_VERSION,
        "source_constraints": facts["source_constraints"],
        "summary": {
            "total": total,
            "suggested": sum(row["status"] == "suggested" for row in rows),
            "insufficient_data": sum(row["status"] == "insufficient_data" for row in rows),
            "over_20_percent": sum(row["over_20_percent"] for row in rows),
        },
        "exports": {
            "formats": ["csv", "xlsx"],
        },
        "items": items,
        "page": {"number": number, "size": query.size, "total": total, "pages": pages},
    }


def export_suggestions(facts, query):
    """Every filtered suggestion an export writes, in list order; an empty filter is refused before any report
    version is read."""
    rows = filtered_suggestions(facts["rows"], query, sort=True)
    if not rows:
        raise WorkbenchCommandRejected("empty_export", "当前筛选范围没有可导出的建议行。", 422)
    return rows


def export_rows(facts, rows, revision_refs, *, snapshot):
    """The export's rows, each with its template version, its selected samples' report versions and the export's
    bound ``snapshot``."""
    return populate_selected_revisions(rows, facts["samples_by_ref"], revision_refs, snapshot=snapshot)


def suggestion_detail(detail, query, *, as_of: datetime):
    """One suggestion and its samples projected from ``detail``, report DTOs and correction histories included."""
    projected = project_single_template(detail["loaded"], as_of=as_of)
    row = projected["row"]
    if not filtered_suggestions([row], query, sort=False):
        raise WorkbenchCommandRejected("entity_not_found", _NOT_IN_FILTER_MESSAGE, 404)
    samples = [
        ensure_sample_reports(
            sample,
            report_histories=projected["report_histories"],
        )
        for sample in projected["linked_samples"] + projected["unbound_samples"]
    ]
    return {
        "scope": query.scope(),
        "method_version": METHOD_VERSION,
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
