"""Batch requirements are explicit cross-page facts, never stock reservations."""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.services.material.stage_availability import MaterialReadiness, covers_quantity

from .overview_graph import text

if TYPE_CHECKING:
    from .overview_graph import MasterOverviewGraph

READY_TEXT = {"yes": "齐套", "no": "未齐套", "partial": "部分齐套"}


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
        graph.link(part, batches[row["batch_id"]], "本零件的批次", "Batches.part_no")
    raw_batches = facts.index("Batches", "batch_id")
    availability = MaterialReadiness.from_tables(facts.tables)
    readiness = {key: availability.readiness_diagnostics(row, facts.material_day) for key, row in raw_batches.items()}
    for row in facts.rows("BatchMaterials"):
        material = graph.by_key[("material", row["material_id"])]
        batch = batches[row["batch_id"]]
        graph.link(material, batch, "需求批次", "BatchMaterials.batch_id")
        part = graph.by_key[("part", raw_batches[row["batch_id"]]["part_no"])]
        graph.link(material, part, "需求批次对应零件", "BatchMaterials -> Batches.part_no", "批次需求物料")
        _requirement_fields(graph, material, row, batch, readiness[row["batch_id"]])


def _requirement_fields(graph: MasterOverviewGraph, entity, row, batch, readiness):
    code = batch["business_code"]
    evidence_key = batch["ref"] + ":" + str(row["id"])
    requirement = readiness["requirements"][row["id"]]
    # BatchMaterials 数量列已由表级 CHECK 定型为有限实数；坏到料日期只归入 arrivals 诊断，不否定存量字段。
    for key, label in (("required_qty", "需求数量"), ("available_qty", "已有到料数量")):
        graph.field(entity, code + " " + label, row[key], "BatchMaterials." + key)
    graph.field(
        entity, code + " 原维护齐套标记", READY_TEXT[row["ready_status"]], "BatchMaterials.ready_status", required=False
    )
    amount, required = requirement["available"], requirement["required"]
    graph.field(
        entity,
        code + " 当前到料数量",
        float(amount) if amount is not None else None,
        "BatchMaterials.available_qty + BatchMaterialArrivals",
        required=False,
    )
    state = readiness["status"]
    graph.field(
        entity,
        code + " 批次当前有效齐套",
        "待核对" if state is None else READY_TEXT[state],
        "MaterialReadiness.readiness_state",
        required=False,
    )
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
    if not requirement["problems"] and amount is not None and not covers_quantity(amount, required):
        item = graph.issue(
            entity,
            "batch_material.pending",
            "批次到料记录不足",
            "批次 "
            + code
            + " 需求 "
            + text(row["required_qty"])
            + "，截至 "
            + graph.facts.material_day
            + " 已到料 "
            + str(amount)
            + "；库存不算预留也不算到料。",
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
        graph.field(
            entity,
            "设备组",
            group["name"] if group is not None else None,
            "WorkbenchMachineGroupMembers -> WorkbenchMachineGroups.name",
            required=False,
        )
