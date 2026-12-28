"""Evidence-only material and live delivery risks. Unknown fields are not alarms."""

from datetime import datetime
from typing import Any, Dict, Mapping, NamedTuple, Optional, Sequence, Tuple

from core.models.batch import parse_stored_due_date
from core.models.duration import us_to_days, us_to_hours
from core.models.enums import DeliveryCompletionState, DeliveryRisk, DueState
from core.services.workbench.facts.delay_diagnosis_copy import (
    attach_check_targets,
    build_non_kernel_diagnosis,
)
from core.services.workbench.facts.live_delivery_diagnosis import build_live_overdue_diagnosis
from core.shared.local_datetime import datetime_to_us, format_local_datetime, us_to_datetime, us_to_iso


def category(state="loaded", *, issues=None, assessed=0, unknown=0):
    return {
        "state": state,
        "assessed_count": assessed,
        "unknown_count": unknown,
        "risk_count": None,
        "known_risk_count": 0,
        "issues": issues or [],
    }


def observation(
    category_name,
    source_ref,
    subject,
    source,
    active,
    code,
    message,
    source_revision,
):
    return {
        "category": category_name,
        "anchor_ref": source_ref,
        "subject": subject,
        "source": source,
        "risk": {"active": active, "code": code, "message": message},
        "_guard": {"source_revision": source_revision},
    }


class LiveDeliveryEvaluation(NamedTuple):
    """当前正式计划在用底盘单批的实时交付判定（与超期报表同源：活表当前交期、整批有效实绩优先于排齐计划）。"""

    fact: Mapping[str, Any]
    batch_ref: str
    batch_id: str
    subject: str
    evaluation: Dict[str, Any]
    active: Optional[bool]
    risk_code: str
    risk_message: str
    delay_us: Optional[int]
    as_of_text: str


def evaluate_live_delivery_batch(fact: Mapping[str, Any], *, as_of: datetime) -> LiveDeliveryEvaluation:
    """按共享实时交付事实与查询时刻 ``as_of`` 一次判定单批交付风险。"""
    due_date, deadline, due_state, due_issue = parse_stored_due_date(fact["due_date"])
    deadline_us = None if deadline is None else datetime_to_us(deadline)
    as_of_us = datetime_to_us(as_of)
    as_of_text = as_of.strftime("%Y-%m-%d %H:%M:%S")

    raw_part_name = fact["part_name"]
    part_label = raw_part_name if isinstance(raw_part_name, str) and raw_part_name.strip() else None
    finish_us = fact["finish_us"]
    finish_basis = fact["finish_basis"]
    operation_count = int(fact["operation_count"])
    scheduled_count = int(fact["scheduled_operation_count"])
    unscheduled_count = max(0, operation_count - scheduled_count)
    deferred_count = min(unscheduled_count, int(fact["deferred_operation_count"]))
    ordinary_unscheduled_count = unscheduled_count - deferred_count

    complete = finish_basis in ("actual", "planned") and finish_us is not None
    delivery_source = "completed_actual" if finish_basis == "actual" else "planned"
    if complete:
        completion_state = DeliveryCompletionState.COMPLETE.value
    elif deferred_count > 0 and ordinary_unscheduled_count == 0:
        completion_state = DeliveryCompletionState.DEFERRED.value
    else:
        completion_state = DeliveryCompletionState.INCOMPLETE.value

    reasons = []
    if not complete:
        if ordinary_unscheduled_count > 0:
            reasons.append("operations_unscheduled")
        if deferred_count > 0:
            reasons.append("material_deferred")
    if due_issue:
        reasons.append(due_issue)
    if part_label is None:
        reasons.append("part_label_missing")

    delay_us: Optional[int] = None
    if due_state == DueState.UNSPECIFIED.value:
        risk = DeliveryRisk.NOT_APPLICABLE.value
        is_overdue: Optional[bool] = None
        risk_code = "due_not_applicable"
        risk_message = "未指定交期，交期评价不适用。"
    elif due_state == DueState.INVALID.value or deadline_us is None:
        risk = DeliveryRisk.UNKNOWN.value
        is_overdue = None
        risk_code = "delivery_unknown"
        risk_message = "交期或排产数据不够，还判断不了。"
    elif complete:
        assert finish_us is not None
        if finish_us >= deadline_us:
            delay_us = finish_us - deadline_us
            risk = DeliveryRisk.OVERDUE.value
            is_overdue = True
            if finish_basis == "actual":
                risk_code = "actual_overdue"
                risk_message = "报工确认完工实际超期。"
            else:
                risk_code = "planned_overdue"
                risk_message = "正式计划预计超期。"
        else:
            delay_us = 0
            risk = DeliveryRisk.ON_TIME.value
            is_overdue = False
            risk_code = "on_time"
            risk_message = "报工确认完工按期完成。" if finish_basis == "actual" else "正式计划预计按期完成。"
    elif as_of_us >= deadline_us:
        delay_us = as_of_us - deadline_us
        risk = DeliveryRisk.OVERDUE.value
        is_overdue = True
        risk_code = "unscheduled_overdue"
        risk_message = "尚未排齐且已过交期，当前已超期。"
    else:
        risk = DeliveryRisk.UNKNOWN.value
        is_overdue = None
        risk_code = "delivery_unknown"
        risk_message = "交期或排产数据不够，还判断不了。"

    planned_finish = us_to_iso(finish_us) if complete and finish_us is not None else None
    partial_finish_us = fact["partial_finish_us"]
    partial_planned_finish = None if complete or partial_finish_us is None else us_to_iso(partial_finish_us)
    evaluation = {
        "batch_ref": fact["batch_ref"],
        "batch_id": fact["batch_id"],
        "part_no": fact["part_no"],
        "part_label": part_label,
        "priority": fact["priority"],
        "quantity": fact["quantity"],
        "schedule_complete": complete,
        "operation_count": operation_count,
        "scheduled_operation_count": scheduled_count,
        "unscheduled_operation_count": unscheduled_count,
        "completion_state": completion_state,
        "deferred_operation_count": deferred_count,
        "ordinary_unscheduled_operation_count": ordinary_unscheduled_count,
        "planned_finish": planned_finish,
        "partial_planned_finish": partial_planned_finish,
        "risk": risk,
        "is_overdue": is_overdue,
        "delay_hours": None if delay_us is None else us_to_hours(delay_us),
        "delay_days": None if delay_us is None else us_to_days(delay_us),
        "due_date": due_date,
        "due_state": due_state,
        "due_issue": due_issue,
        "delivery_deadline_exclusive": deadline.isoformat(timespec="seconds") if deadline else None,
        "completeness": (
            "incomplete" if completion_state == DeliveryCompletionState.DEFERRED.value else completion_state
        ),
        "delivery_source": delivery_source,
        "issues": sorted(set(reasons)),
    }
    subject = fact["batch_id"] + " · " + (part_label or "名称未填写")
    return LiveDeliveryEvaluation(
        fact=fact,
        batch_ref=fact["batch_ref"],
        batch_id=fact["batch_id"],
        subject=subject,
        evaluation=evaluation,
        active=is_overdue,
        risk_code=risk_code,
        risk_message=risk_message,
        delay_us=delay_us,
        as_of_text=as_of_text,
    )


def _live_delivery_diagnosis(
    ev: LiveDeliveryEvaluation,
    *,
    plan_ref: str,
    official_item: Optional[Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    row = ev.evaluation
    nav_ctx = {"plan_ref": plan_ref, "batch_ref": ev.batch_ref}
    if ev.risk_code in ("actual_overdue", "planned_overdue", "unscheduled_overdue"):
        assert ev.delay_us is not None
        finish_us = ev.fact["finish_us"]
        finish_text = None if finish_us is None else format_local_datetime(us_to_datetime(finish_us))
        return build_live_overdue_diagnosis(
            ev.risk_code,
            batch_ref=ev.batch_ref,
            due_date=row["due_date"],
            finish_text=finish_text,
            as_of_text=ev.as_of_text,
            delay_us=ev.delay_us,
            official_item=official_item,
            carrier="dashboard",
            nav_context=nav_ctx,
        )
    if ev.risk_code == "delivery_unknown":
        if (
            official_item is not None
            and official_item["delay_diagnosis"] is not None
            and official_item["due_state"] == row["due_state"]
            and official_item["completion_state"] == row["completion_state"]
        ):
            return official_item["delay_diagnosis"]
        stored = build_non_kernel_diagnosis(row, basis="report_live")
        return attach_check_targets(stored, carrier="dashboard", nav_context=nav_ctx)
    return None


def live_delivery_source_revision(fact: Mapping[str, Any], batch_schedule_rows) -> Dict[str, Any]:
    """实时交期处置守卫的稳定事实指纹（含当前活表批次头、完工依据与完工时刻、工序数与本版排程行；
    严禁混入当前挂钟 ``as_of`` 或随时间递增的超期秒数）。"""
    return {
        "batch": [
            fact["part_no"],
            fact["part_name"],
            fact["quantity"],
            fact["due_date"],
            fact["priority"],
        ],
        "finish_basis": fact["finish_basis"],
        "finish_us": fact["finish_us"],
        "operation_count": fact["operation_count"],
        "scheduled_operation_count": fact["scheduled_operation_count"],
        "tasks": [
            [row["task_ref"], us_to_iso(row["start_us"]), us_to_iso(row["end_us"])] for row in batch_schedule_rows
        ],
    }


def build_live_delivery_observation(
    item_plan_ref: str,
    ev: LiveDeliveryEvaluation,
    batch_schedule_rows,
    *,
    official_item: Optional[Mapping[str, Any]] = None,
    include_diagnosis: bool = True,
) -> Dict[str, Any]:
    source = {
        "kind": "planned_delivery",
        "batch_ref": ev.batch_ref,
        "plan_ref": item_plan_ref,
        "delivery_source": ev.evaluation["delivery_source"],
        "evaluation": dict(ev.evaluation),
        "time_basis": "factory_local",
        "due_boundary": "next_day_exclusive",
    }
    obs = observation(
        "delivery",
        ev.batch_ref,
        ev.subject,
        source,
        ev.active,
        ev.risk_code,
        ev.risk_message,
        live_delivery_source_revision(ev.fact, batch_schedule_rows),
    )
    # 铁律：delay_diagnosis 只挂在 DashboardItem 公开顶层，绝不进入 item["source"] 或 item["_guard"]。
    obs["delay_diagnosis"] = (
        _live_delivery_diagnosis(ev, plan_ref=item_plan_ref, official_item=official_item) if include_diagnosis else None
    )
    return obs


def live_delivery_category_summary(
    plan_state: str,
    plan_issues,
    evaluations: Sequence[LiveDeliveryEvaluation],
) -> Dict[str, Any]:
    """值班台顶部交期卡汇总：按当前正式计划在用底盘批次的实时判定统计。"""
    if plan_state != "loaded":
        return category(plan_state, issues=list(plan_issues))
    due_eligible = sum(ev.evaluation["due_state"] == DueState.SPECIFIED.value for ev in evaluations)
    excluded_due = sum(ev.evaluation["due_state"] == DueState.UNSPECIFIED.value for ev in evaluations)
    invalid_due = sum(ev.evaluation["due_state"] == DueState.INVALID.value for ev in evaluations)
    due_evaluation = due_eligible + invalid_due
    known_due = sum(
        ev.evaluation["risk"] in (DeliveryRisk.ON_TIME.value, DeliveryRisk.OVERDUE.value) for ev in evaluations
    )
    unknown_due = due_evaluation - known_due
    completed_actual = sum(ev.evaluation["delivery_source"] == "completed_actual" for ev in evaluations)
    state = "no_data" if not evaluations else "not_applicable" if due_evaluation == 0 else "loaded"
    result = category(state, assessed=known_due, unknown=unknown_due)
    result.update(
        due_eligible_count=due_eligible,
        excluded_due_count=excluded_due,
        invalid_due_count=invalid_due,
        due_evaluation_count=due_evaluation,
        closed_out_batch_count=0,
        completed_actual_batch_count=completed_actual,
    )
    return result


def delivery(facts):
    fact = facts.raw.get("live_delivery_fact")
    if fact is None:
        return []
    assert facts.item_plan_ref is not None
    ev = evaluate_live_delivery_batch(fact, as_of=facts.now)
    include_diagnosis = facts.raw["live_delivery_include_diagnosis"]
    official_item = facts.delivery_items[0] if include_diagnosis and facts.delivery_items else None
    return [
        build_live_delivery_observation(
            facts.item_plan_ref,
            ev,
            facts.raw["Schedule"],
            official_item=official_item,
            include_diagnosis=include_diagnosis,
        )
    ]


def project_material_source(stored_batch, status, requirements, availability, diagnosis):
    reasons = availability.reasons_from_diagnostics(stored_batch, diagnosis)
    return {
        "kind": "batch_readiness",
        "batch_ref": stored_batch["ref"],
        "batch_id": stored_batch["batch_id"],
        "ready_status": status,
        "ready_date": stored_batch["ready_date"],
        "due_date": stored_batch["due_date"],
        "quantity": stored_batch["quantity"],
        "requirements": requirements,
        "readiness_issues": reasons,
        "basis": "batch_material_requirements_not_stock",
    }


class MaterialRequirementFact(NamedTuple):
    """Immutable single-requirement readiness fact + exact guard source-revision fields."""

    req_id: int
    material_id: str
    raw_required: Tuple[int, int, int]
    raw_available: Tuple[int, int, int]
    raw_ready_status: Any
    reviewed_batch_quantity: Any
    quantity_review_required: Any
    arrival_revision: str
    material_ref: str
    material_name: Any
    material_unit: Any
    required_quantity: float
    required_quantity_fraction: Optional[str]
    available_quantity: Optional[float]
    available_quantity_fraction: Optional[str]
    ready_status: Optional[str]


class MaterialBatchFact(NamedTuple):
    """Immutable single-batch material readiness fact decoupled from ``MaterialReadiness``."""

    batch_ref: str
    batch_id: str
    part_no: Any
    part_name: Any
    quantity: Any
    due_date: Any
    ready_date: Any
    raw_ready_status: Any
    priority: Any
    effective_status: Optional[str]
    requirements: Tuple[MaterialRequirementFact, ...]
    readiness_issues: Tuple[Tuple[str, str], ...]

    @property
    def subject(self) -> str:
        label = self.part_name if type(self.part_name) is str else "名称未填写"
        return self.batch_id + " · " + label

    @property
    def risk_active(self) -> Optional[bool]:
        return None if self.effective_status is None else bool(self.readiness_issues)


def extract_material_batch_fact(stored_batch, availability, diagnosis, by_material) -> MaterialBatchFact:
    """Freeze one selected batch's complete material readiness and guard facts before releasing ``MaterialReadiness``."""
    batch_id = stored_batch["batch_id"]
    reasons = availability.reasons_from_diagnostics(stored_batch, diagnosis)
    requirements = tuple(
        MaterialRequirementFact(
            req_id=req["id"],
            material_id=req["material_id"],
            raw_required=required.as_tuple(),
            raw_available=availability.amount(req, "available_").as_tuple(),
            raw_ready_status=req["ready_status"],
            reviewed_batch_quantity=req["reviewed_batch_quantity"],
            quantity_review_required=req["quantity_review_required"],
            arrival_revision=availability.arrival_revision(req["id"]),
            material_ref=mat["ref"],
            material_name=mat["name"],
            material_unit=mat["unit"],
            required_quantity=required.to_display_float(),
            required_quantity_fraction=required.fraction_text(),
            available_quantity=None if available is None else available.to_display_float(),
            available_quantity_fraction=None if available is None else available.fraction_text(),
            ready_status=item["status"],
        )
        for req in availability.requirements[batch_id]
        for item in (diagnosis["requirements"][req["id"]],)
        for required, available in ((item["required"], item["available"]),)
        for mat in (by_material[req["material_id"]],)
    )
    return MaterialBatchFact(
        batch_ref=stored_batch["ref"],
        batch_id=batch_id,
        part_no=stored_batch["part_no"],
        part_name=stored_batch["part_name"],
        quantity=stored_batch["quantity"],
        due_date=stored_batch["due_date"],
        ready_date=stored_batch["ready_date"],
        raw_ready_status=stored_batch["ready_status"],
        priority=stored_batch["priority"],
        effective_status=diagnosis["status"],
        requirements=requirements,
        readiness_issues=tuple((reason["code"], reason["message"]) for reason in reasons),
    )


def project_material_batch_fact(fact: MaterialBatchFact) -> Dict[str, Any]:
    """Project an immutable ``MaterialBatchFact`` into the public observation DTO and exact write guard."""
    reasons = [{"code": code, "message": message} for code, message in fact.readiness_issues]
    requirements = [
        {
            "material_ref": req.material_ref,
            "business_code": req.material_id,
            "label": req.material_name,
            "unit": req.material_unit,
            "required_quantity": req.required_quantity,
            "required_quantity_fraction": req.required_quantity_fraction,
            "available_quantity": req.available_quantity,
            "available_quantity_fraction": req.available_quantity_fraction,
            "ready_status": req.ready_status,
        }
        for req in fact.requirements
    ]
    source = {
        "kind": "batch_readiness",
        "batch_ref": fact.batch_ref,
        "batch_id": fact.batch_id,
        "ready_status": fact.effective_status,
        "ready_date": fact.ready_date,
        "due_date": fact.due_date,
        "quantity": fact.quantity,
        "requirements": requirements,
        "readiness_issues": reasons,
        "basis": "batch_material_requirements_not_stock",
    }
    active = fact.risk_active
    code, message = {
        None: ("readiness_unknown", "齐套数据不完整，暂无法判断是否齐套。"),
        True: ("not_ready", "批次或已登记物料需求尚未确认齐套。"),
        False: ("ready", "当前齐套检查无缺口。"),
    }[active]
    source_revision = {
        "batch": [
            fact.part_no,
            fact.part_name,
            fact.quantity,
            fact.due_date,
            fact.ready_date,
            fact.raw_ready_status,
            fact.priority,
        ],
        "requirements": [
            [
                req.req_id,
                req.material_id,
                list(req.raw_required),
                list(req.raw_available),
                req.raw_ready_status,
                req.reviewed_batch_quantity,
                req.quantity_review_required,
                req.arrival_revision,
            ]
            for req in fact.requirements
        ],
    }
    return observation(
        "material",
        fact.batch_ref,
        fact.subject,
        source,
        active,
        code,
        message,
        source_revision,
    )
