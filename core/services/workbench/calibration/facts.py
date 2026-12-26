"""One caller-owned SQLite snapshot and shared collection/point calibration facts.

The query repository streams bounded chunks of narrow state rows without a 20000-row cliff;
listing folds candidates chunk-by-chunk into at most 20 eligible samples per template, and detail
loads active ledger facts only for the visible sample pages while wide correction histories load on demand.
"""

from datetime import datetime
from typing import Any, ContextManager, Dict, List, NamedTuple, Optional, Tuple

from core.models.workbench_calibration import (
    MAX_TEMPLATES,
    CalibrationTemplate,
)
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution_input import processing_hours_apply
from core.services.execution import projection as execution_projection
from core.services.execution.ledger_reader import ExecutionLedgerReadScope, project_loaded_fact_map
from core.services.workbench.execution.ledger import ExecutionLedgerService
from core.services.workbench.facts.source_revisions import CALIBRATION_SOURCE_KEYS, read_source_revisions
from core.shared.pagination import page_count
from data.repositories.workbench_calibration_query_repo import WorkbenchCalibrationQueryRepository

from .method import CalibrationIssue, CalibrationSuggestion, SampleAccumulator
from .samples import review_state_sample
from .template_lineage_calibration import (
    CalibrationEvaluation,
    CalibrationStateAccumulator,
    build_single_template_suggestion,
    project_template_samples,
)


def to_calibration_template(row) -> CalibrationTemplate:
    """row INNER JOINs an active template with its active template and part identities (FK and identity
    triggers); both refs are WorkbenchEntityRefs.ref, whose CHECK already pins the form."""
    source = "unknown" if row["source"] is None else row["source"]
    return CalibrationTemplate(
        row["operation_ref"],
        row["revision"],
        row["part_ref"],
        row["part_no"],
        row["part_name"],
        row["seq"],
        row["op_type_name"],
        source,
        row["unit_us"],
    )


def read_templates(repo, query, *, part_identity):
    part_no = part_identity["entity_key"] if part_identity is not None else None
    rows = repo.template_rows(
        part_no,
        MAX_TEMPLATES,
        source=query.source,
        search=query.query,
    )
    if len(rows) > MAX_TEMPLATES:
        raise WorkbenchCommandRejected("query_too_large", "模板范围超过10000道，请按零件缩小范围。", 413)
    return [to_calibration_template(row) for row in rows]


def read_single_template_row(
    repo,
    template_ref: str,
    query,
    *,
    part_identity,
) -> Optional[CalibrationTemplate]:
    part_no = part_identity["entity_key"] if part_identity is not None else None
    row = repo.template_row(
        template_ref,
        part_no=part_no,
        source=query.source,
        search=query.query,
    )
    if row is None:
        return None
    return to_calibration_template(row)


class CalibrationRows(NamedTuple):
    """One listing's streamed candidate state, read in one read transaction;
    ``evaluate_calibration`` finalizes suggestions after the transaction is released."""

    accumulated: CalibrationStateAccumulator


def evaluate_calibration(rows: CalibrationRows) -> CalibrationEvaluation:
    """Every template's compact suggestion record, finalized from facts already read; needs no connection."""
    return rows.accumulated.finalize()


class DetailSamplePageRequest(NamedTuple):
    excluded_page: int = 1
    excluded_size: int = 10
    unbound_page: int = 1
    unbound_size: int = 10
    locate_sample_ref: Optional[str] = None


DEFAULT_DETAIL_SAMPLE_PAGING = DetailSamplePageRequest()


class LoadedTemplateDetail(NamedTuple):
    """Stored facts of one template's suggestion summary and visible sample pages, projected after the snapshot."""

    template: CalibrationTemplate
    suggestion: CalibrationSuggestion
    source_constraints: Tuple[CalibrationIssue, ...]
    selected_refs: Tuple[str, ...]
    excluded_page_refs: Tuple[str, ...]
    unbound_page_refs: Tuple[str, ...]
    visible_rows: List[Dict[str, Any]]
    ledger: Optional[Dict[str, Any]]
    sample_pages: Dict[str, Any]


def _resolve_sample_paging(
    selected_refs: Tuple[str, ...],
    excluded_refs: List[str],
    unbound_refs: List[str],
    paging: DetailSamplePageRequest,
) -> Tuple[Tuple[str, ...], Tuple[str, ...], Dict[str, Any]]:
    excluded_total = len(excluded_refs)
    unbound_total = len(unbound_refs)
    excluded_pages = page_count(excluded_total, paging.excluded_size)
    unbound_pages = page_count(unbound_total, paging.unbound_size)
    excluded_page = min(paging.excluded_page, excluded_pages)
    unbound_page = min(paging.unbound_page, unbound_pages)
    located: Optional[Dict[str, Any]] = None
    target = paging.locate_sample_ref
    if target is not None:
        if target in selected_refs:
            located = {"sample_ref": target, "group": "selected", "page": 1}
        else:
            try:
                idx = excluded_refs.index(target)
            except ValueError:
                try:
                    idx = unbound_refs.index(target)
                except ValueError:
                    located = None
                else:
                    unbound_page = idx // paging.unbound_size + 1
                    located = {"sample_ref": target, "group": "unbound", "page": unbound_page}
            else:
                excluded_page = idx // paging.excluded_size + 1
                located = {"sample_ref": target, "group": "excluded", "page": excluded_page}

    ex_start = (excluded_page - 1) * paging.excluded_size
    un_start = (unbound_page - 1) * paging.unbound_size
    excluded_page_refs = tuple(excluded_refs[ex_start : ex_start + paging.excluded_size])
    unbound_page_refs = tuple(unbound_refs[un_start : un_start + paging.unbound_size])
    sample_pages = {
        "selected": {"total": len(selected_refs)},
        "excluded": {
            "number": excluded_page,
            "size": paging.excluded_size,
            "total": excluded_total,
            "pages": excluded_pages,
        },
        "unbound": {
            "number": unbound_page,
            "size": paging.unbound_size,
            "total": unbound_total,
            "pages": unbound_pages,
        },
        "checked_sample_ref": target,
        "located": located,
    }
    return excluded_page_refs, unbound_page_refs, sample_pages


class CalibrationFacts:
    def __init__(self, conn):
        self.conn = conn
        self.repo = WorkbenchCalibrationQueryRepository(conn)
        # 校准只按报工事实评估样本、不对照任何计划：台账装载不读当前正式计划，也不读它的任务映射。
        self.ledger = ExecutionLedgerService(conn, current_plan_provider=None)

    def read_snapshot(self) -> ContextManager[ExecutionLedgerReadScope]:
        return self.ledger.read_snapshot()

    def source_content(self):
        """校准快照签的内容：只有来源版本（台账每次写入都推进 execution_ledger）；查询范围由签票或核票的一方自己绑定。
        必须在与读取的行同一个读快照里取。"""
        return {"revisions": read_source_revisions(self.conn, CALIBRATION_SOURCE_KEYS)}

    def _bind(self, bind_snapshot):
        return bind_snapshot(self.source_content())

    def _resolve_part_identity(self, query):
        if query.part_ref is None:
            return None
        part_identity = self.repo.part_identity(query.part_ref)
        if part_identity is None:
            raise WorkbenchCommandRejected("entity_not_found", "所选零件已失效，请重新选择。", 404)
        return part_identity

    def read(self, query, *, as_of: datetime) -> CalibrationRows:
        """Stream all candidate narrow rows in bounded chunks inside the caller's read snapshot, folding
        each chunk into a bounded ``CalibrationStateAccumulator`` (at most 20 eligible samples per template)."""
        part_identity = self._resolve_part_identity(query)
        templates = read_templates(self.repo, query, part_identity=part_identity)
        part_numbers = list(dict.fromkeys(row.part_no for row in templates))
        template_refs = [row.operation_ref for row in templates]
        accumulator = CalibrationStateAccumulator(templates, as_of=as_of)
        for chunk in self.repo.iter_candidate_instance_chunks(part_numbers, template_refs):
            accumulator.add_chunk(chunk)
        return CalibrationRows(accumulator)

    def load_detail_template(
        self,
        ledger_scope: ExecutionLedgerReadScope,
        template: CalibrationTemplate,
        *,
        as_of: datetime,
        paging: DetailSamplePageRequest = DEFAULT_DETAIL_SAMPLE_PAGING,
    ) -> LoadedTemplateDetail:
        """Stream all candidates of one template for exact summary, then load active ledger only for visible pages."""
        by_ref = {template.operation_ref: template}
        linked_acc = SampleAccumulator()
        unbound_acc = SampleAccumulator()
        linked_refs: List[str] = []
        unbound_refs: List[str] = []
        for chunk in self.repo.iter_template_candidate_chunks(
            template.part_no, template.operation_ref, order_by="bo_id"
        ):
            for row in chunk:
                outcome, lineage, _ = review_state_sample(
                    row,
                    by_ref=by_ref,
                    as_of=as_of,
                    has_effective_pause=bool(row["has_effective_pause"]),
                )
                ref = row["operation_ref"]
                if lineage is not None:
                    linked_acc.add(outcome)
                    linked_refs.append(ref)
                else:
                    unbound_acc.add(outcome)
                    unbound_refs.append(ref)

        linked_summary = linked_acc.summarize()
        unbound_summary = unbound_acc.summarize() if unbound_acc.candidate_count else None
        suggestion, source_constraints = build_single_template_suggestion(template, linked_summary, unbound_summary)
        selected_refs = suggestion.sample_refs
        selected_set = frozenset(selected_refs)
        excluded_refs = [ref for ref in linked_refs if ref not in selected_set]
        excluded_page_refs, unbound_page_refs, sample_pages = _resolve_sample_paging(
            selected_refs, excluded_refs, unbound_refs, paging
        )
        visible_refs = list(selected_refs) + list(excluded_page_refs) + list(unbound_page_refs)
        if visible_refs:
            visible_rows = self.repo.template_candidate_rows_by_refs(
                template.part_no, template.operation_ref, visible_refs
            )
            self.ledger.seed_operations(ledger_scope, visible_rows)
            ledger: Optional[Dict[str, Any]] = self.ledger.load(ledger_scope, visible_refs, include_history=False)
        else:
            visible_rows = []
            ledger = None
        return LoadedTemplateDetail(
            template=template,
            suggestion=suggestion,
            source_constraints=source_constraints,
            selected_refs=selected_refs,
            excluded_page_refs=excluded_page_refs,
            unbound_page_refs=unbound_page_refs,
            visible_rows=visible_rows,
            ledger=ledger,
            sample_pages=sample_pages,
        )

    def load_sample_reports(
        self,
        ledger_scope: ExecutionLedgerReadScope,
        template: CalibrationTemplate,
        sample_ref: str,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """On-demand full report and correction history load for a single candidate sample."""
        rows = self.repo.template_candidate_rows_by_refs(template.part_no, template.operation_ref, [sample_ref])
        if not rows:
            raise WorkbenchCommandRejected("entity_not_found", "所选完工记录已不在当前模板范围中，请刷新后重试。", 404)
        self.ledger.seed_operations(ledger_scope, rows)
        ledger = self.ledger.load(ledger_scope, [sample_ref], include_history=True)
        return rows[0], ledger


def project_detail_samples(
    loaded: LoadedTemplateDetail, *, as_of: datetime
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """Project only the visible page samples and selected sample_revisions after the read transaction ends."""
    if not loaded.visible_rows or loaded.ledger is None:
        return {}, []
    projections = project_loaded_fact_map(loaded.ledger).by_ref
    return project_template_samples(
        loaded.template,
        loaded.visible_rows,
        projections,
        selected_refs=loaded.selected_refs,
        as_of=as_of,
    )


def project_sample_reports(row: Dict[str, Any], ledger: Dict[str, Any]) -> Dict[str, Any]:
    """Project one sample's effective reports with full correction history outside any transaction."""
    ref = row["operation_ref"]
    projection = project_loaded_fact_map(ledger).by_ref[ref]
    histories = ledger["reports"].get(ref, {})
    hours_applicable = processing_hours_apply(row["source"])
    reports = [
        {
            **report.to_dict(),
            "processing_hours_applicable": hours_applicable,
            "correction_history": execution_projection.validated_correction_history(histories[report.report_ref]),
        }
        for report in projection.reports
    ]
    return {"sample_ref": ref, "reports": reports}
