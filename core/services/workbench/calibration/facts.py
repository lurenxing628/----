"""One caller-owned SQLite snapshot and shared collection/point calibration facts.

The query repository returns bounded rows only; schema readiness, missing identities
and size limits are ruled on here before anything is projected. The read transaction holds only these stored rows;
samples are evaluated from them after it is released.
"""

from datetime import datetime
from typing import Any, ContextManager, Dict, List, NamedTuple, Optional, Tuple

from core.models.workbench_calibration import (
    EXPORT_TOO_LARGE_MESSAGE,
    MAX_EXPORT_BYTES,
    MAX_TEMPLATES,
    CalibrationTemplate,
)
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_OPERATIONS
from core.services.execution.ledger_reader import ExecutionLedgerReadScope, project_loaded_fact_map
from core.services.workbench.execution.ledger import ExecutionLedgerService
from core.services.workbench.facts.source_revisions import CALIBRATION_SOURCE_KEYS, read_source_revisions
from data.repositories.workbench_calibration_query_repo import WorkbenchCalibrationQueryRepository

from .samples import ExportSampleEvidence, SelectedExportEvidence, lineage_from_row
from .template_lineage_calibration import (
    CalibrationEvaluation,
    SingleTemplateCalibration,
    project_single_template_calibration,
    project_state_calibration,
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
        raise WorkbenchCommandRejected("query_too_large", "模板范围超过10000道，请按零件缩小范围；未截断数据。", 413)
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


def _check_instance_rows(rows):
    if len(rows) > MAX_WINDOW_OPERATIONS:
        raise WorkbenchCommandRejected(
            "query_too_large", f"待核对执行工序超过{MAX_WINDOW_OPERATIONS}道，请缩小零件范围；未截断样本。", 413
        )
    return rows


def read_candidate_instances(repo, part_numbers, template_refs):
    """Same-part records are audit candidates only, NOT template sample matches."""
    return _check_instance_rows(repo.candidate_instance_rows(part_numbers, template_refs, MAX_WINDOW_OPERATIONS))


def read_template_candidate_instances(repo, part_no: str, template_ref: str):
    """Point lookup of candidate instances for one template and same-part unbound rows."""
    return _check_instance_rows(repo.template_candidate_instance_rows(part_no, template_ref, MAX_WINDOW_OPERATIONS))


# 导出的“完工记录版本”列给每条选中报工把 48 位当前版本编号写两遍（样本版本内文与版本编号清单），每条远超
# 64 字节；报工条数超过这个数的导出必然超过 16 MB，续读当场拒绝，不把整份结果读进内存、不久占读事务。
MAX_EXPORT_REPORTS = MAX_EXPORT_BYTES // 64


class CalibrationRows(NamedTuple):
    """One listing's stored templates and candidate instances, read in one read transaction;
    ``evaluate_calibration`` turns them into samples and suggestions after it is released."""

    templates: list
    instances: list


def evaluate_calibration(rows: CalibrationRows, *, as_of: datetime) -> CalibrationEvaluation:
    """Every template's compact suggestion record, evaluated from rows already read; needs no connection."""
    return project_state_calibration(rows.templates, rows.instances, as_of=as_of)


class LoadedTemplate(NamedTuple):
    """Stored facts of one template, read in a snapshot and projected only after it is released."""

    template: CalibrationTemplate
    instances: list
    ledger: dict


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

    def read(self, query) -> CalibrationRows:
        """The listing's stored rows only, inside the caller's read snapshot; evaluating up to the whole window's
        samples waits for the read to end. Callers take ``source_content`` in the same snapshot to bind or issue
        the read ticket."""
        part_identity = self._resolve_part_identity(query)
        templates = read_templates(self.repo, query, part_identity=part_identity)
        instances = read_candidate_instances(
            self.repo,
            list(dict.fromkeys(row.part_no for row in templates)),
            [row.operation_ref for row in templates],
        )
        return CalibrationRows(templates, instances)

    def read_selected_export_evidence(self, sample_refs, *, bind_snapshot) -> SelectedExportEvidence:
        """An export's narrow follow-up read of non-empty ``sample_refs`` inside the caller's read snapshot: the same
        snapshot must still bind, then only the filtered samples' effective report versions and sample revision
        evidence are looked up, refused in the read transaction once there are more reports than a complete export can
        hold."""
        self._bind(bind_snapshot)
        report_rows = self.repo.selected_report_refs(sample_refs, limit=MAX_EXPORT_REPORTS)
        if len(report_rows) > MAX_EXPORT_REPORTS:
            raise WorkbenchCommandRejected("export_too_large", EXPORT_TOO_LARGE_MESSAGE, 413)
        revision_refs_by_sample: Dict[str, List[str]] = {}
        for row in report_rows:
            revision_refs_by_sample.setdefault(row["operation_ref"], []).append(row["current_revision_ref"])
        evidence_rows = self.repo.selected_sample_evidence_rows(sample_refs)
        samples_by_ref: Dict[str, ExportSampleEvidence] = {}
        for row in evidence_rows:
            samples_by_ref[row["operation_ref"]] = ExportSampleEvidence(
                completed_quantity=row["known_completed_quantity"],
                confirmed_finish=row["max_actual_end"],
                lineage=lineage_from_row(row),
                operation_source=row["source"],
            )
        return SelectedExportEvidence(samples_by_ref, revision_refs_by_sample)

    def load_single_template(self, ledger_scope: ExecutionLedgerReadScope, template: CalibrationTemplate):
        """One template's candidate instances and their stored ledger facts, read inside ``ledger_scope``."""
        instances = read_template_candidate_instances(self.repo, template.part_no, template.operation_ref)
        self.ledger.seed_operations(ledger_scope, instances)
        ledger = self.ledger.load(ledger_scope, [row["operation_ref"] for row in instances])
        return LoadedTemplate(template, instances, ledger)


def project_single_template(
    loaded: LoadedTemplate, *, as_of: datetime
) -> Tuple[SingleTemplateCalibration, Dict[str, Any]]:
    """The template's suggestion record, samples and report histories, projected from facts already read; needs no connection."""
    projections = project_loaded_fact_map(loaded.ledger).by_ref
    result = project_single_template_calibration(loaded.template, loaded.instances, projections, as_of=as_of)
    return result, loaded.ledger["reports"]
