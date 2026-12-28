"""Admission-baseline read scope and descriptive comparison DTOs, not plan scores."""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple, cast

from core.models.workbench_run_candidate import RunCandidateReadScope


@dataclass(frozen=True)
class RunCandidateBaselineScope(RunCandidateReadScope):
    def scope(self):
        return {**super().scope(), "kind": "run-candidate-baseline"}


def baseline_reason(code):
    messages = {
        "no_admission_baseline": "排产时没有正式计划可供对比。",
        "no_baseline_operation": "此工序在初始计划中未安排。",
        "candidate_operation_unscheduled": "此候选方案未安排该工序。",
        "closed_out_batch": "这批在排产起点前已整批完工结案，退出新计划。",
        "outside_selected_batches": "这道工序只在排产时的正式计划里，不在这次选择的范围内。",
        "execution_affected": "排产时此工序已开工或数量不明。",
        "effective_hours_not_recorded": "初始计划未记录有效加工工时。",
        "not_an_optimization_score": "安排变动对比。",
        "no_comparable_operations": "这次范围里没有能核对并一一对应的安排。",
    }
    return {"code": code, "message": messages[code]}


def occupied_resources(side, kind) -> List[Dict[str, Any]]:
    """The ``kind`` resources one arrangement occupies in time order: its real occupied segments' (a segment on the
    previous one's resource merged into it), else the arrangement row's own; none without one. A supplier is the
    row's own only: occupied segments are actual machine and operator reports."""
    segments = side["occupied_segments"] if kind != "supplier" else ()
    if not segments:
        return [] if side[kind] is None else [side[kind]]
    result: List[Dict[str, Any]] = []
    for segment in segments:
        resource = segment[kind]
        if not result or result[-1]["ref"] != resource["ref"]:
            result.append(resource)
    return result


def resource_identity(side, kind) -> Tuple[str, ...]:
    """The one resource identity every arrangement comparison uses: the permanent refs of ``occupied_resources``,
    ``()`` when it occupies no ``kind`` resource. Every occupied resource holds its ref: an adopted task records a
    resource's id, ref and name together (``official_persistence.AdoptedResource``), a candidate task its archived
    resource (``GenerationFacts.assigned_resource``) and an occupied segment its archived actual one
    (``GenerationFacts.actual_resource``)."""
    return tuple(resource["ref"] for resource in occupied_resources(side, kind))


def resource_identity_token(side, kind) -> str:
    """``resource_identity`` as stored comparison text: ``""`` none, else the refs joined by commas."""
    return ",".join(resource_identity(side, kind))


def _resource_change(before, after, kind) -> bool:
    return resource_identity(before, kind) != resource_identity(after, kind)


def compare_operation_arrangements(
    before: Optional[Dict[str, Any]],
    after: Optional[Dict[str, Any]],
    *,
    before_interval: Any,
    after_interval: Any,
) -> Tuple[bool, bool]:
    """Compare one active operation's before/after arrangements: returns ``(changed, machine_changed)``.

    Matches the write-side ``RunOperationChanges`` and SQL ``_OP_CMP_CTE`` rule exactly using exact interval values
    and permanent resource identities (``resource_identity``), with no float-hour rounding or intermediate DTOs.
    """
    if before is None:
        return after is not None, False
    if after is None:
        return True, False
    machine_changed = _resource_change(before, after, "machine")
    changed = (
        before["source"] != after["source"]
        or machine_changed
        or _resource_change(before, after, "operator")
        or _resource_change(before, after, "supplier")
        or before_interval[0] != after_interval[0]
        or before_interval[1] != after_interval[1]
    )
    return changed, machine_changed


def _comparison_state(candidate, baseline, selected, candidate_status):
    reasons = []
    if candidate is None:
        if selected and candidate_status is None:
            status = "baseline_only"
            reasons.append(baseline_reason("closed_out_batch"))
        else:
            status = "unscheduled" if selected else "baseline_only"
            reasons.append(
                baseline_reason("candidate_operation_unscheduled" if selected else "outside_selected_batches")
            )
    elif baseline is None:
        status = "newly_scheduled"
        reasons.append(baseline_reason("no_baseline_operation"))
    else:
        status = "matched"
    return status, reasons


def _execution_affected(execution):
    return (
        execution is None
        or execution["execution_state"] != "unreported"
        or execution["known_completed_quantity"] != 0
        or execution["remaining_quantity"] is None
        or execution["data_quality"] in (None, "invalid")
    )


@dataclass(frozen=True)
class RunBaselineComparison:
    """One operation's candidate and baseline arrangement; each side holds at most one row per operation."""

    operation_ref: str
    row_ref: Optional[str]
    labels: Dict[str, Any]
    candidate: Optional[Dict[str, Any]]
    baseline_segment: Optional[Dict[str, Any]]
    selected: bool
    candidate_status: Optional[str]
    candidate_interval: Any
    baseline_interval: Any

    def to_dict(self):
        candidate, baseline = self.candidate, self.baseline_segment
        status, reasons = _comparison_state(candidate, baseline, self.selected, self.candidate_status)
        affected = _execution_affected(self.labels.get("execution_at_generation"))
        if affected:
            reasons.append(baseline_reason("execution_affected"))
        delta: Dict[str, Any] = dict(
            start_hours=None,
            end_hours=None,
            elapsed_hours=None,
            machine_changed=None,
            operator_changed=None,
            supplier_changed=None,
            effective_processing_hours=None,
        )
        if status == "matched":
            candidate, baseline = cast(Dict[str, Any], candidate), cast(Dict[str, Any], baseline)
            base_span = self.baseline_interval
            cand_span = self.candidate_interval
            start_hours = (cand_span[0] - base_span[0]).total_seconds() / 3600
            end_hours = (cand_span[1] - base_span[1]).total_seconds() / 3600
            delta.update(
                start_hours=start_hours,
                end_hours=end_hours,
                elapsed_hours=candidate["elapsed_hours"] - baseline["elapsed_hours"],
                machine_changed=_resource_change(baseline, candidate, "machine"),
                operator_changed=_resource_change(baseline, candidate, "operator"),
                supplier_changed=_resource_change(baseline, candidate, "supplier"),
            )
        return {
            **self.labels,
            "operation_ref": self.operation_ref,
            "row_ref": self.row_ref,
            "candidate": candidate,
            "baseline_segment": baseline,
            "selected_at_admission": self.selected,
            "candidate_operation_status": self.candidate_status,
            "status": status,
            "comparison_available": status == "matched",
            "delta": delta,
            "execution_affected": affected,
            "reasons": reasons,
        }
