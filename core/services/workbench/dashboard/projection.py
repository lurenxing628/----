"""Evidence-only material and delivery risks. Unknown fields are not alarms."""

from collections import defaultdict
from typing import Any, Dict, NamedTuple, Optional, Tuple

from core.models.enums import DueState
from core.services.material.stage_availability import MaterialReadiness
from core.shared.local_datetime import us_to_iso
from core.shared.stored_dates import stored_date
from data.repositories.schedule_version_archive_repo import VERSION_HEAD_FIELDS

from .material_views import project_batch_material_view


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
    *,
    evaluation_gap=None,
):
    return {
        "category": category_name,
        "anchor_ref": source_ref,
        "subject": subject,
        "source": source,
        "risk": {"active": active, "code": code, "message": message},
        "_guard": {"source_revision": source_revision},
        "_evaluation_gap": evaluation_gap,
    }


def delivery_source_revision(head, batch_schedule_rows):
    """Single-batch lightweight source revision from version batch head and that batch's schedule rows."""
    return {
        "batch": [head[field] for field in VERSION_HEAD_FIELDS],
        "tasks": [
            [row["task_ref"], us_to_iso(row["start_us"]), us_to_iso(row["end_us"])]
            for row in batch_schedule_rows
        ],
    }


def build_delivery_observation(item_plan_ref, head, batch_schedule_rows, row):
    delay_diagnosis = row["delay_diagnosis"]
    # 铁律：delay_diagnosis 只挂在 DashboardItem 公开顶层，绝不进入 item["source"] 或 item["_guard"]。
    evaluation_row = {key: value for key, value in row.items() if key != "delay_diagnosis"}
    active = evaluation_row["is_overdue"]
    unspecified = evaluation_row["due_state"] == DueState.UNSPECIFIED.value
    source = {
        "kind": "planned_delivery",
        "batch_ref": evaluation_row["batch_ref"],
        "plan_ref": item_plan_ref,
        "delivery_source": evaluation_row["delivery_source"],
        "evaluation": evaluation_row,
        "time_basis": "factory_local",
        "due_boundary": "next_day_exclusive",
    }
    actual_delivery = evaluation_row["delivery_source"] != "planned"
    obs = observation(
        "delivery",
        evaluation_row["batch_ref"],
        evaluation_row["batch_id"] + " · " + (evaluation_row["part_label"] or "未填写名称"),
        source,
        active,
        (
            "due_not_applicable"
            if unspecified
            else "planned_overdue"
            if active
            else "delivery_unknown"
            if active is None
            else "on_time"
        ),
        (
            "未指定交期，交期评价不适用。"
            if unspecified
            else ("报工确认完工实际超期。" if actual_delivery else "正式计划预计超期。")
            if active
            else "交期或排产数据不够，还判断不了。"
            if active is None
            else ("报工确认完工按期完成。" if actual_delivery else "正式计划预计按期完成。")
        ),
        delivery_source_revision(head, batch_schedule_rows),
    )
    obs["delay_diagnosis"] = delay_diagnosis
    return obs


def delivery_category_summary(plan_state, plan_issues, delivery_items, delivery_summary):
    if plan_state != "loaded":
        return category(plan_state, issues=list(plan_issues))
    summary = delivery_summary
    state = (
        "not_applicable"
        if delivery_items and summary["state"] == "not_applicable"
        else "loaded"
        if delivery_items
        else "no_data"
    )
    result = category(state, assessed=summary["known_due_count"], unknown=summary["unknown_due_count"])
    for key in (
        "due_eligible_count",
        "excluded_due_count",
        "invalid_due_count",
        "due_evaluation_count",
        "closed_out_batch_count",
        "completed_actual_batch_count",
    ):
        result[key] = summary[key]
    return result


def delivery(facts):
    items = []
    if facts.delivery_items:
        tasks_by_batch = defaultdict(list)
        for row in facts.raw["Schedule"]:
            tasks_by_batch[row["batch_id"]].append(row)
        heads = facts.raw["version_batches"]
        for row in facts.delivery_items:
            batch_id = row["batch_id"]
            items.append(
                build_delivery_observation(
                    facts.item_plan_ref,
                    heads[batch_id],
                    tasks_by_batch[batch_id],
                    row,
                )
            )
    return items, delivery_category_summary(
        facts.plan_state,
        facts.plan_issues,
        facts.delivery_items,
        facts.delivery["summary"] if facts.delivery is not None else None,
    )


def project_material_source(stored_batch, status, requirements, availability, diagnosis):
    reasons = availability.reasons_from_diagnostics(stored_batch, diagnosis)
    return {
        "kind": "batch_readiness",
        "batch_ref": stored_batch["ref"],
        "batch_id": stored_batch["batch_id"],
        "ready_status": status,
        "ready_date": stored_date(stored_batch["ready_date"]),
        "due_date": stored_date(stored_batch["due_date"]),
        "quantity": stored_batch["quantity"],
        "requirements": requirements,
        "readiness_issues": reasons,
        "basis": "batch_material_requirements_not_stock",
    }


def project_pending_material_items(facts, pending_batches):
    if not pending_batches:
        return []
    day = facts.now.date().isoformat()
    availability = MaterialReadiness(
        requirements=facts.raw["BatchMaterials"],
        day_arrival_totals=facts.raw["day_arrival_totals"],
    )
    by_material = {row["material_id"]: row for row in facts.raw["Materials"]}
    items = []
    for batch in pending_batches:
        diagnosis = availability.readiness_diagnostics(batch, day)
        status, requirements = project_batch_material_view(batch, availability, by_material, diagnosis)
        source = project_material_source(batch, status, requirements, availability, diagnosis)
        items.append({**source, "part_label": batch["part_name"]})
    return items


class MaterialRequirementFact(NamedTuple):
    """Immutable single-requirement readiness fact + exact guard source-revision fields."""

    req_id: int
    material_id: str
    raw_required_qty: Any
    raw_available_qty: Any
    raw_ready_status: Any
    reviewed_batch_quantity: Any
    quantity_review_required: Any
    arrival_revision: str
    material_revision: Any
    material_ref: str
    material_name: Any
    material_unit: Any
    required_quantity: float
    available_quantity: Optional[float]
    ready_status: Optional[str]


class MaterialBatchFact(NamedTuple):
    """Immutable single-batch material readiness fact decoupled from ``MaterialReadiness``."""

    batch_ref: str
    batch_id: str
    batch_revision: Any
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
        label = self.part_name if type(self.part_name) is str else "未填写名称"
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
            raw_required_qty=req["required_qty"],
            raw_available_qty=req["available_qty"],
            raw_ready_status=req["ready_status"],
            reviewed_batch_quantity=req["reviewed_batch_quantity"],
            quantity_review_required=req["quantity_review_required"],
            arrival_revision=availability.arrival_revision(req["id"]),
            material_revision=mat["revision"],
            material_ref=mat["ref"],
            material_name=mat["name"],
            material_unit=mat["unit"],
            required_quantity=float(item["required"]),
            available_quantity=None if item["available"] is None else float(item["available"]),
            ready_status=item["status"],
        )
        for req in availability.requirements[batch_id]
        for item in (diagnosis["requirements"][req["id"]],)
        for mat in (by_material[req["material_id"]],)
    )
    return MaterialBatchFact(
        batch_ref=stored_batch["ref"],
        batch_id=batch_id,
        batch_revision=stored_batch["revision"],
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
            "available_quantity": req.available_quantity,
            "ready_status": req.ready_status,
        }
        for req in fact.requirements
    ]
    source = {
        "kind": "batch_readiness",
        "batch_ref": fact.batch_ref,
        "batch_id": fact.batch_id,
        "ready_status": fact.effective_status,
        "ready_date": stored_date(fact.ready_date),
        "due_date": stored_date(fact.due_date),
        "quantity": fact.quantity,
        "requirements": requirements,
        "readiness_issues": reasons,
        "basis": "batch_material_requirements_not_stock",
    }
    active = fact.risk_active
    code, message = {
        None: ("readiness_unknown", "齐套数据读不完整，算不出缺多少，也不能当作齐套。"),
        True: ("not_ready", "批次或已登记物料需求尚未确认齐套。"),
        False: ("ready", "当前齐套检查无缺口。"),
    }[active]
    source_revision = {
        "batch_revision": fact.batch_revision,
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
                req.raw_required_qty,
                req.raw_available_qty,
                req.raw_ready_status,
                req.reviewed_batch_quantity,
                req.quantity_review_required,
                req.arrival_revision,
                req.material_revision,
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
