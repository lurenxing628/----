"""D05 eligibility over execution facts and states, including exclusion evidence."""

from datetime import datetime
from decimal import Decimal
from fractions import Fraction
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple, Union

from core.models.content import content_text
from core.models.duration import HOUR_US
from core.models.hours import HourTotals, public_hours, stored_exact_hours, sum_hours
from core.models.target_quantity import target_quantity
from core.models.workbench_calibration import MAX_SAMPLES, CalibrationLineage, issue
from core.models.workbench_execution_input import processing_hours_apply
from core.services.execution import projection as execution_projection
from core.services.scheduler.template_lineage_query import lineage_problems

# 报工工时合计由 core.models.hours 精确求和；除法结果（单件工时、建议定额、偏差百分比）在精确有理数
# Fraction 域计算：样本单件工时与建议定额按 0.001 小时量化成整数微秒（``quantize_us``），偏差百分比按 3 位小数
# 四舍五入（``quantize``）；模板定额是整数微秒，以 Fraction(unit_us, HOUR_US) 参与比较。

#: 单件工时与建议单件定额的量化步长：0.001 小时。
QUANTUM_US = HOUR_US // 1000


class EligibleSample(NamedTuple):
    """One eligible completed-operation sample with guaranteed finish timestamp and exact unit hours."""

    sample_ref: str
    confirmed_finish: str
    exact_unit_hours: Fraction


class ExcludedSample(NamedTuple):
    """One excluded candidate sample with its non-empty exclusion reasons."""

    exclusion_reasons: Tuple[Dict[str, str], ...]


SampleOutcome = Union[EligibleSample, ExcludedSample]


class ExportSampleEvidence(NamedTuple):
    """Narrowly read evidence for one selected export sample."""

    completed_quantity: int
    confirmed_finish: str
    lineage: CalibrationLineage
    operation_source: str


class SelectedExportEvidence(NamedTuple):
    """Selected samples' evidence and active report versions read in one export follow-up snapshot."""

    samples_by_ref: Dict[str, ExportSampleEvidence]
    revision_refs_by_sample: Dict[str, List[str]]


EMPTY_SELECTED_EXPORT_EVIDENCE = SelectedExportEvidence({}, {})


def _round_thousandths(value: Fraction) -> int:
    """``value × 1000`` 按绝对值四舍五入（ROUND_HALF_UP）成整数，保留符号。"""
    scaled = abs(value) * 1000
    q_int, rem = divmod(scaled.numerator, scaled.denominator)
    if rem * 2 >= scaled.denominator:
        q_int += 1
    return q_int if value >= 0 else -q_int


def quantize(value: Fraction) -> Decimal:
    """把精确有理数结果按 3 位小数四舍五入（ROUND_HALF_UP）。"""
    return Decimal(_round_thousandths(value)).scaleb(-3)


def quantize_us(hours: Fraction) -> int:
    """精确小时数按 0.001 小时（``QUANTUM_US`` 微秒）四舍五入成整数微秒，与 ``quantize`` 同一舍入。"""
    return _round_thousandths(hours) * QUANTUM_US


def _lineage_reasons(lineage, template, *, has_reports: bool, operation_source: str):
    reasons = []
    if lineage is None:
        reasons.append(
            issue("template_lineage_missing", "这条报工记录没有记下它是按哪道模板工序、哪个版本建的；同零件或同工序号不算对得上。")
        )
    elif lineage.template_revision != template.revision:
        reasons.append(issue("template_revision_mismatch", "来源模板的版本和当前版本不同，不能混用。"))
    elif template.source != "internal":
        return [issue("processing_basis_unconfirmed", "来源模板不是已确认的自制加工工序。")]
    if has_reports and operation_source != "internal":
        reasons.append(issue("processing_basis_unconfirmed", "尚未确认该工序按自制逐次报工核算加工工时。"))
    return reasons


def _processing_reasons(
    *,
    has_reports: bool,
    total_hours: Optional[Decimal],
    known_completed_quantity: int,
    unknown_record_count: int,
    operation_source: str,
) -> Tuple[List[Dict[str, str]], Optional[Fraction], bool]:
    hours_applicable = processing_hours_apply(operation_source)
    reasons = []
    if not has_reports:
        reasons.append(issue("production_reports_missing", "尚无逐次报工记录，暂不能计算单件工时。"))
    elif total_hours is None and hours_applicable:
        # 外协报工不填有效工时，不算“未填写”；外协样本另按加工依据未确认剔除（``_lineage_reasons``）。
        reasons.append(issue("processing_hours_unknown", "部分报工未填写有效加工工时。"))
    if unknown_record_count:
        reasons.append(issue("quantity_unknown", "至少有一次报工的数量暂无数据。"))
    exact_ratio = (
        Fraction(total_hours) / known_completed_quantity
        if total_hours is not None and known_completed_quantity
        else None
    )
    return reasons, exact_ratio, hours_applicable


def _execution_reasons(
    *,
    execution_state: str,
    known_completed_quantity: int,
    data_quality: str,
    confirmed_finish_dt: Optional[datetime],
    as_of: datetime,
    has_effective_pause: bool,
):
    reasons = []
    if execution_state != "complete":
        reasons.append(issue("operation_not_complete", "累计报工数量还证明不了这道工序已经全部完工。"))
    if known_completed_quantity == 0:
        reasons.append(issue("quantity_not_positive", "已知完成数量是 0，算不出单件工时。"))
    if data_quality != "complete":
        reasons.append(issue("execution_data_incomplete", "报工记录有缺口或前后冲突，请核对现场记录。"))
    if confirmed_finish_dt is None:
        reasons.append(issue("completion_time_unknown", f"完工时间暂无数据，排不进最近 {MAX_SAMPLES} 条完工记录。"))
    elif confirmed_finish_dt > as_of:
        reasons.append(issue("outside_as_of", "完工时间晚于这次读取的时间。"))
    if has_effective_pause:
        reasons.append(issue("operation_paused", "这道工序发生过暂停让机，不计入单件工时校准。"))
    return reasons


def _collect_eligibility_reasons(
    *,
    processing_reasons: List[Dict[str, str]],
    has_reports: bool,
    known_completed_quantity: int,
    data_quality: str,
    execution_state: str,
    confirmed_finish_dt: Optional[datetime],
    operation_source: str,
    lineage: Optional[CalibrationLineage],
    problems: list,
    template,
    as_of: datetime,
    has_effective_pause: bool,
) -> List[Dict[str, str]]:
    reasons = list(processing_reasons)
    reasons.extend(
        _lineage_reasons(
            lineage,
            template,
            has_reports=has_reports,
            operation_source=operation_source,
        )
    )
    if has_reports:
        reasons.extend(
            _execution_reasons(
                execution_state=execution_state,
                known_completed_quantity=known_completed_quantity,
                data_quality=data_quality,
                confirmed_finish_dt=confirmed_finish_dt,
                as_of=as_of,
                has_effective_pause=has_effective_pause,
            )
        )
    reasons.extend(problems)
    return reasons


def sample_revision_state(
    *,
    operation_ref: str,
    report_revision_refs: list,
    data_gaps: list,
    quantity: int,
    finish: Optional[str],
    lineage: Optional[CalibrationLineage],
    operation_source: str,
) -> Dict[str, Any]:
    return {
        "source_ref": operation_ref,
        "report_revision_refs": report_revision_refs,
        "data_gaps": data_gaps,
        "quantity": quantity,
        "finish": finish,
        "lineage": vars(lineage) if lineage is not None else None,
        "operation_source": operation_source,
    }


def template_snapshot_text(operation_ref: str, revision: int) -> str:
    return content_text({"source_ref": operation_ref, "revision": revision})


def ensure_sample_reports(sample, *, report_histories):
    """Materialize a freshly projected sample's reports with already-validated correction histories."""
    reports = sample["reports"]
    if reports:
        histories = report_histories[sample["sample_ref"]]
        hours_applicable = sample["processing_hours_applicable"]
        sample["reports"] = [
            {
                **report.to_dict(),
                "processing_hours_applicable": hours_applicable,
                "correction_history": execution_projection.validated_correction_history(
                    histories[report.report_ref]
                ),
            }
            for report in reports
        ]
    return sample


def _state_data_quality(row, *, target: int, records_complete: bool) -> str:
    if row["known_completed_quantity"] > target:
        return "invalid"
    if not records_complete:
        return "incomplete"
    return "complete"


def lineage_from_row(row) -> CalibrationLineage:
    return CalibrationLineage(
        row["template_operation_ref"],
        row["template_revision"],
        row["lineage_ref"],
        source_eligible=bool(row["source_eligible"]),
        instance_modified=bool(row["instance_modified"]),
    )


def project_instance_lineage(row) -> Tuple[Optional[CalibrationLineage], list]:
    if row["lineage_ref"] is None:
        return None, []
    lineage = lineage_from_row(row)
    problems = lineage_problems(
        source_eligible=lineage.source_eligible,
        operation_active=True,
        instance_modified=lineage.instance_modified,
    )
    return lineage, problems


def review_state_sample(
    row, *, by_ref, as_of: datetime, has_effective_pause: bool
) -> Tuple[SampleOutcome, Optional[str], Optional[datetime]]:
    """Evaluate one candidate instance from OperationExecutionStates without building a public sample dict."""
    ref = row["operation_ref"]
    source = row["source"]
    active_count = row["active_report_count"]
    known_qty = row["known_completed_quantity"]
    unknown_qty = row["unknown_quantity_count"]
    target: int = target_quantity(row["piece_id"], row["batch_quantity"])[1]
    records_complete = bool(
        row["external_complete_flag"] if source == "external" else row["internal_complete_flag"]
    )
    execution_state = execution_projection.classify_execution_state(
        has_reports=active_count > 0,
        target_quantity=target,
        known_completed_quantity=known_qty,
        unknown_record_count=unknown_qty,
        records_complete=records_complete,
        any_actual_end=bool(row["any_actual_end"]),
    )
    complete = execution_state == "complete"
    confirmed_finish = row["max_actual_end"] if complete else None
    confirmed_finish_dt = None if confirmed_finish is None else datetime.fromisoformat(confirmed_finish)
    data_quality = _state_data_quality(row, target=target, records_complete=records_complete)
    known_text = row["known_effective_hours_text"]
    total_hours = HourTotals(
        None if known_text is None else stored_exact_hours(known_text),
        row["unknown_hour_count"],
    ).total
    lineage, problems = project_instance_lineage(row)
    template = by_ref[lineage.template_operation_ref] if lineage is not None else None
    processing_reasons, exact_ratio, _ = _processing_reasons(
        has_reports=active_count > 0,
        total_hours=total_hours,
        known_completed_quantity=known_qty,
        unknown_record_count=unknown_qty,
        operation_source=source,
    )
    reasons = _collect_eligibility_reasons(
        processing_reasons=processing_reasons,
        has_reports=active_count > 0,
        known_completed_quantity=known_qty,
        data_quality=data_quality,
        execution_state=execution_state,
        confirmed_finish_dt=confirmed_finish_dt,
        operation_source=source,
        lineage=lineage,
        problems=problems,
        template=template,
        as_of=as_of,
        has_effective_pause=has_effective_pause,
    )
    if reasons:
        outcome: SampleOutcome = ExcludedSample(tuple(reasons))
    else:
        assert confirmed_finish is not None and exact_ratio is not None
        outcome = EligibleSample(ref, confirmed_finish, exact_ratio)
    template_ref = lineage.template_operation_ref if lineage is not None else None
    return outcome, template_ref, confirmed_finish_dt


def populate_selected_revisions(
    rows: Sequence[Any],
    evidence: SelectedExportEvidence,
    *,
    snapshot: Mapping[str, str],
) -> List[Dict[str, Any]]:
    """Populate template_snapshot and sample_revisions for exported suggestion rows from narrowly read evidence."""
    hydrated: List[Dict[str, Any]] = []
    for row in rows:
        revisions = []
        for sample_ref in row.sample_refs:
            sample = evidence.samples_by_ref[sample_ref]
            revision_refs = evidence.revision_refs_by_sample[sample_ref]
            state = sample_revision_state(
                operation_ref=sample_ref,
                report_revision_refs=revision_refs,
                data_gaps=[],
                quantity=sample.completed_quantity,
                finish=sample.confirmed_finish,
                lineage=sample.lineage,
                operation_source=sample.operation_source,
            )
            revisions.append(
                {
                    "sample_ref": sample_ref,
                    "sample_revision": content_text(state),
                    "template_revision": sample.lineage.template_revision,
                    "report_revision_refs": revision_refs,
                }
            )
        hydrated.append(
            row.to_export_dict(
                template_snapshot=template_snapshot_text(row.template_operation_ref, row.template_revision),
                sample_revisions=revisions,
                snapshot=snapshot,
                generated_at=snapshot["as_of"],
            )
        )
    return hydrated


def review_sample(
    candidate, *, template, as_of: datetime, problems, has_effective_pause: bool
) -> Tuple[Dict[str, Any], SampleOutcome]:
    projection = candidate.execution
    lineage = candidate.lineage
    has_reports = bool(projection.reports)
    total_hours = sum_hours(report.effective_processing_hours for report in projection.reports).total
    processing_reasons, exact_ratio, hours_applicable = _processing_reasons(
        has_reports=has_reports,
        total_hours=total_hours,
        known_completed_quantity=projection.known_completed_quantity,
        unknown_record_count=projection.unknown_record_count,
        operation_source=candidate.operation_source,
    )
    confirmed_finish_dt = (
        None if projection.confirmed_finish is None else datetime.fromisoformat(projection.confirmed_finish)
    )
    reasons = _collect_eligibility_reasons(
        processing_reasons=processing_reasons,
        has_reports=has_reports,
        known_completed_quantity=projection.known_completed_quantity,
        data_quality=projection.data_quality,
        execution_state=projection.execution_state,
        confirmed_finish_dt=confirmed_finish_dt,
        operation_source=candidate.operation_source,
        lineage=lineage,
        problems=problems,
        template=template,
        as_of=as_of,
        has_effective_pause=has_effective_pause,
    )
    eligible = not reasons
    if eligible:
        assert projection.confirmed_finish is not None and exact_ratio is not None
        outcome: SampleOutcome = EligibleSample(projection.operation_ref, projection.confirmed_finish, exact_ratio)
    else:
        outcome = ExcludedSample(tuple(reasons))
    revision_refs = [row.revision_ref for row in projection.reports]
    state = sample_revision_state(
        operation_ref=projection.operation_ref,
        report_revision_refs=revision_refs,
        data_gaps=projection.data_gaps,
        quantity=projection.known_completed_quantity,
        finish=projection.confirmed_finish,
        lineage=lineage,
        operation_source=candidate.operation_source,
    )
    sample = {
        "sample_ref": projection.operation_ref,
        "batch_code": candidate.batch_code,
        "operation_code": candidate.operation_code,
        "template_operation_ref": lineage.template_operation_ref if lineage else None,
        "template_revision": lineage.template_revision if lineage else None,
        "lineage_evidence_ref": lineage.evidence_ref if lineage else None,
        "sample_revision": content_text(state),
        "report_refs": [row.report_ref for row in projection.reports],
        "report_revision_refs": revision_refs,
        "confirmed_finish": projection.confirmed_finish,
        "reports": projection.reports,
        "data_gaps": projection.data_gaps,
        "completed_quantity": projection.known_completed_quantity,
        "unknown_record_count": projection.unknown_record_count,
        "effective_processing_hours": public_hours(total_hours),
        "unit_us": quantize_us(exact_ratio) if exact_ratio is not None else None,
        "processing_hours_applicable": hours_applicable,
        "eligible": eligible,
        "selected": False,
        "exclusion_reasons": reasons,
    }
    return sample, outcome
