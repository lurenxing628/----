"""Evidence-only material and delivery risks. Unknown fields are not alarms."""

from collections import defaultdict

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


def delivery_category_summary(plan_state, plan_issues, delivery_items, delivery_view):
    if plan_state != "loaded":
        return category(plan_state, issues=list(plan_issues))
    summary = delivery_view["summary"]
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
        facts.delivery,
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


def _material_batch(stored_batch, status, requirements, availability, diagnosis, by_material):
    batch_id = stored_batch["batch_id"]
    ref = stored_batch["ref"]
    source = project_material_source(stored_batch, status, requirements, availability, diagnosis)
    unknown = status is None
    active = None if unknown else bool(source["readiness_issues"])
    code, message = {
        None: ("readiness_unknown", "齐套数据读不完整，算不出缺多少，也不能当作齐套。"),
        True: ("not_ready", "批次或已登记物料需求尚未确认齐套。"),
        False: ("ready", "当前齐套检查无缺口。"),
    }[active]
    label = stored_batch["part_name"] if type(stored_batch["part_name"]) is str else "未填写名称"
    source_revision = {
        "batch_revision": stored_batch["revision"],
        "batch": [
            stored_batch["part_no"],
            stored_batch["part_name"],
            stored_batch["quantity"],
            stored_batch["due_date"],
            stored_batch["ready_date"],
            stored_batch["ready_status"],
            stored_batch["priority"],
        ],
        "requirements": [
            [
                req["id"],
                req["material_id"],
                req["required_qty"],
                req["available_qty"],
                req["ready_status"],
                req["reviewed_batch_quantity"],
                req["quantity_review_required"],
                availability.arrival_revision(req["id"]),
                by_material[req["material_id"]]["revision"],
            ]
            for req in availability.requirements[batch_id]
        ],
    }
    return observation(
        "material",
        ref,
        batch_id + " · " + label,
        source,
        active,
        code,
        message,
        source_revision,
    )


def material_batch_observation(stored_batch, availability, diagnosis, by_material):
    status, batch_reqs = project_batch_material_view(stored_batch, availability, by_material, diagnosis)
    return _material_batch(stored_batch, status, batch_reqs, availability, diagnosis, by_material)


def project_material_batch_observation(stored_batch, availability, mat_rows, day):
    by_material = {row["material_id"]: row for row in mat_rows}
    diagnosis = availability.readiness_diagnostics(stored_batch, day)
    return material_batch_observation(stored_batch, availability, diagnosis, by_material)


def safe_material(batches, selected_batches, availability, mat_rows, *, unknown):
    by_material = {row["material_id"]: row for row in mat_rows}
    items = [
        material_batch_observation(stored_batch, availability, diagnosis, by_material)
        for stored_batch, diagnosis in selected_batches
    ]
    return items, category("loaded" if batches else "no_data", assessed=len(batches) - unknown, unknown=unknown)
