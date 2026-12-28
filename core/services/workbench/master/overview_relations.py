"""Batch requirements are explicit cross-page facts, never stock reservations."""

from __future__ import annotations

from typing import TYPE_CHECKING, Union

from core.services.material.stage_availability import MaterialReadiness

if TYPE_CHECKING:
    from core.models.exact_qty import ExactQty

    from .overview_graph import MasterOverviewGraph

READY_TEXT = {"yes": "齐套", "no": "未齐套", "partial": "部分齐套"}


def _display_qty(qty: ExactQty) -> Union[float, str]:
    return qty.format_display() if qty.is_exact_fraction else qty.to_display_float()


def batch_relations(graph: MasterOverviewGraph):
    facts = graph.facts
    batches = {}
    for row in facts.rows("Batches"):
        ref = facts.ref("batch", row["batch_id"])
        batches[row["batch_id"]] = {
            "key": "batch:" + ref,
            "ref": ref,
            "domain": "batch",
            "business_code": row["batch_id"],
            "label": row["part_name"] or "名称未填写",
            "relations": [],
            "target": {"view": "batches", "context": {"entity_ref": ref}},
        }
        part = graph.by_key[("part", row["part_no"])]
        graph.link(part, batches[row["batch_id"]], "本零件的批次")
    raw_batches = facts.index("Batches", "batch_id")
    availability = MaterialReadiness.from_tables(facts.tables)
    for row in facts.rows("BatchMaterials"):
        material = graph.by_key[("material", row["material_id"])]
        batch = batches[row["batch_id"]]
        graph.link(material, batch, "需求批次")
        part = graph.by_key[("part", raw_batches[row["batch_id"]]["part_no"])]
        graph.link(material, part, "需求批次对应零件", "批次需求物料")
        _requirement_fields(
            graph,
            material,
            row,
            batch,
            availability.readiness_diagnostics(raw_batches[row["batch_id"]], facts.material_day),
            initial=availability.amount(row, "available_"),
        )


def _requirement_fields(graph: MasterOverviewGraph, entity, row, batch, readiness, *, initial: ExactQty):
    code = batch["business_code"]
    evidence_key = batch["ref"] + ":" + str(row["id"])
    requirement = readiness["requirements"][row["id"]]
    amount, required = requirement["available"], requirement["required"]
    # BatchMaterials 数量列已由表级 CHECK 定型为规范 ExactQty；坏到料日期只归入 arrivals 诊断，不否定存量字段。
    graph.field(entity, code + " 需求数量", _display_qty(required))
    graph.field(entity, code + " 已有到料数量", _display_qty(initial))
    graph.field(entity, code + " 原维护齐套标记", READY_TEXT[row["ready_status"]], required=False)
    graph.field(entity, code + " 当前到料数量", _display_qty(amount) if amount is not None else None, required=False)
    state = readiness["status"]
    graph.field(entity, code + " 批次当前有效齐套", "待核对" if state is None else READY_TEXT[state], required=False)
    problems = requirement["problems"] + (
        readiness["batch_problems"] if amount is None and not requirement["problems"] else []
    )
    for problem in problems:
        rule = problem.get("field", problem["code"])
        item = graph.issue(
            entity,
            "batch_material." + rule,
            "批次物料依据待核对",
            "批次 " + code + "：" + problem["message"],
            action="核对批次物料需求",
            related_ref=evidence_key,
        )
        item["target"] = batch["target"]
    if not requirement["problems"] and amount is not None and amount < required:
        item = graph.issue(
            entity,
            "batch_material.pending",
            "批次到料记录不足",
            "批次 "
            + code
            + " 需求 "
            + required.format_display()
            + "，截至 "
            + graph.facts.material_day
            + " 已到料 "
            + amount.format_display()
            + "（库存不计入已到料）。",
            action="核对批次物料需求",
            related_ref=evidence_key,
        )
        item["target"] = batch["target"]


def resource_profile_fields(graph: MasterOverviewGraph):
    facts = graph.facts
    groups = facts.index("WorkbenchMachineGroups", "group_id")
    members = facts.index("WorkbenchMachineGroupMembers", "machine_id")
    for row in facts.rows("Machines"):
        entity = graph.by_key[("equipment", row["machine_id"])]
        member = members.get(row["machine_id"])
        group = groups[member["group_id"]] if member is not None else None
        graph.field(entity, "设备组", group["name"] if group is not None else None, required=False)
