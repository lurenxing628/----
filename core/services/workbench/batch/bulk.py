"""Exact-set bulk preview and atomic application.

Update, copy and delete apply to every selected batch or to none. Generating operations sorts the selection into
three groups (to generate, already has operations, process not settled) in the preview and again in the command
transaction; only the first group is generated, and the receipt counts all three."""

import re

from core.errors import ValidationError
from core.models.workbench_batch import normalize_batch_input, object_fields, public_ref
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.services.process.workflow_state import project_part_workflow
from core.services.scheduler.template_lineage import TemplateLineageWriter
from data.repositories.batch_material_repo import BatchMaterialRepository

from .projection import BatchProjection
from .scope import BatchFactScope
from .service import DELETED_MATERIALS_PURGED, WorkbenchBatchService, stored_batch_values
from .template_generation import WORKFLOW_STAGE_LABELS, TemplateGeneration, require_template_demand, templates_by_part

_GENERATION_GROUPS = ("generate", "has_operations", "template_incomplete")
_HAS_OPERATIONS = "这个批次已经有工序，没有重复生成；要按新工艺更新，请到批次详情更新工序。"


def normalize_bulk(payload):
    object_fields(payload, ("action", "refs", "patch"), ("action", "refs"))
    if payload["action"] not in ("update", "delete", "copy", "generate_operations"):
        raise WorkbenchCommandRejected("invalid_input", "不支持这种批量操作。", 400)
    refs = payload["refs"]
    if not isinstance(refs, list) or not 1 <= len(refs) <= 5000:
        raise WorkbenchCommandRejected("invalid_input", "请选择 1 到 5000 批。", 400)
    refs = [public_ref(ref) for ref in refs]
    if len(set(refs)) != len(refs):
        raise WorkbenchCommandRejected("invalid_input", "选中的批次里有重复，请重新选择。", 400)
    patch = object_fields(
        payload.get("patch", {}), ("priority", "due_date", "remark") if payload["action"] == "update" else ()
    )
    if payload["action"] == "update":
        patch = normalize_batch_input("update", {"fields": patch})["fields"]
    return {"action": payload["action"], "refs": sorted(refs), "patch": patch}


class WorkbenchBatchBulkService:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.domain = WorkbenchBatchService(conn, logger)

    def _prepare_changes(self, payload, preparation):
        prepared, successors = [], {}
        for ref in payload["refs"]:
            if payload["action"] == "copy":
                batch = preparation.batch(ref)
                # 普通主批（没有计划号、没参与过拆批）按尾号递增；带计划号或参与过拆批的复制成“原批号-copy-N”。
                by_suffix = (
                    batch["plan_code"] is None and not preparation.relations[batch["batch_id"]]["quantity_splits"]
                )
                code = self._copy_code(batch["batch_id"], preparation.used_codes, successors, by_suffix=by_suffix)
                with stored_batch_values(ref, batch, "复制"):
                    change = preparation.copy(batch, code)
            else:
                change = preparation.prepare(payload["action"], {"fields": payload["patch"]}, ref)
                batch = preparation.batches[change.business_code]
            prepared.append((ref, batch, change))
        return prepared

    def _prepare_copy_write(self, facts, source_relations, changes):
        source_operations = [
            op for _ref, batch, _change in changes for op in source_relations[batch["batch_id"]]["operations"]
        ]
        requirements = {
            batch["batch_id"]: [
                dict(row, operation_id=stage_by_req[row["id"]]["id"] if row["id"] in stage_by_req else None)
                for row in relations["materials"]
            ]
            for _ref, batch, _change in changes
            for relations in (source_relations[batch["batch_id"]],)
            for stage_by_req in (relations["stage_by_req"],)
        }
        writer = TemplateLineageWriter(self.conn)
        prepared_rows = writer.prepare_instances(source_operations, facts=facts)
        return writer, {op["id"]: ready for op, ready in zip(source_operations, prepared_rows)}, requirements

    @staticmethod
    def _generation_rows(payload, preparation):
        """批量生成工序的逐批分组，预检与确认共用：已有工序的跳过，零件工艺未齐的跳过并写明卡在哪一段，其余将生成。"""
        with_operations = preparation.facts["operation_batch_ids"]
        rows = []
        for ref in payload["refs"]:
            batch = preparation.batch(ref)
            stage = project_part_workflow(preparation.parts[batch["part_no"]])["stage"]
            if batch["batch_id"] in with_operations:
                group, reason = "has_operations", _HAS_OPERATIONS
            elif stage != "ready":
                group = "template_incomplete"
                reason = (
                    "零件工艺的" + WORKFLOW_STAGE_LABELS[stage] + "还没齐，请先到工艺详情查看具体缺项，补齐并保存。"
                )
            else:
                group, reason = "generate", None
            rows.append(
                ({"entity_ref": ref, "business_code": batch["batch_id"], "group": group, "reason": reason}, batch)
            )
        return rows

    @staticmethod
    def _group_counts(rows):
        return {group: sum(row["group"] == group for row, _batch in rows) for group in _GENERATION_GROUPS}

    @staticmethod
    def _demand_exceeded(rows, facts):
        """第一组每批按自己的数量核对模板自制工序的总工时上限（快照里读出的待生成批次的零件现用模板）；返回超限各批的
        (行, 超限说明)。"""
        templates = templates_by_part(facts["PartOperations"])
        exceeded = []
        for row, batch in rows:
            if row["group"] != "generate":
                continue
            try:
                require_template_demand(templates[batch["part_no"]], batch["quantity"])
            except ValidationError as exc:
                exceeded.append((row, exc.message))
        return exceeded

    def plan_normalized(self, scope: BatchFactScope, payload):
        facts = scope.load()
        preparation = self.domain.preparation(scope)
        if payload["action"] == "generate_operations":
            rows = self._generation_rows(payload, preparation)
            groups = self._group_counts(rows)
            exceeded = self._demand_exceeded(rows, facts)
            # 超限的批次在“说明”里写明超出的那道工序；有超限就一批都不生成，不签确认票。
            for row, message in exceeded:
                row["reason"] = message
            return {
                "operation": "batch.bulk_confirm",
                "action": payload["action"],
                "rows": [row for row, _batch in rows],
                "count": len(rows),
                "groups": groups,
                "warnings": [],
                "can_confirm": groups["generate"] > 0 and not exceeded,
            }
        prepared = self._prepare_changes(payload, preparation)
        # 关系索引由 preparation 按需建一次（删除与复制准备时已建好，修改在这里首次建），直接交给投影复用。
        relations = preparation.relations
        projection = BatchProjection(facts, relations)
        rows = []
        for ref, batch, change in prepared:
            before = projection.entity(batch)
            after = None
            if payload["action"] == "update":
                after = projection.updated_entity({**batch, **change.fields}, before)
            elif payload["action"] == "copy":
                after = projection.copied_entity(batch, change.created.to_dict())
            rows.append({"entity_ref": ref, "before": before, "after": after})
        warnings = []
        if payload["action"] == "copy":
            warnings.append(
                {
                    "code": "copied_materials_unconfirmed",
                    "message": "复制时保留物料需求，到料量从 0 开始，齐套和齐套日期需要重新核对。",
                }
            )
        elif payload["action"] == "delete" and any(
            relations[batch["batch_id"]]["materials"] for _ref, batch, _change in prepared
        ):
            warnings.append(DELETED_MATERIALS_PURGED)
        return {
            "operation": "batch.bulk_confirm",
            "action": payload["action"],
            "rows": rows,
            "count": len(rows),
            "warnings": warnings,
            "can_confirm": True,
        }

    @staticmethod
    def _copy_code(code, used, successors, *, by_suffix):
        """Find the nearest free code, sharing occupied runs within this operation: with ``by_suffix`` the trailing
        number goes up (``FREE-001`` → ``FREE-002``); otherwise, or with no trailing number, ``{code}-copy-N``."""
        match = re.search(r"([0-9]+)$", code) if by_suffix else None
        prefix = code[: match.start()] if match else code + "-copy-"
        digits = len(match[1]) if match else 1
        serial = (int(match[1]) if match else 0) + 1
        following, visited = successors.setdefault((prefix, digits), {}), []
        while True:
            if serial in following:
                visited.append(serial)
                serial = following[serial]
                continue
            candidate = prefix + str(serial).zfill(digits)
            if len(candidate) > 200:
                break
            if candidate not in used:
                # Only occupied suffixes are cached. Another padding width may claim
                # this candidate later; the shared used set remains authoritative.
                for occupied in visited:
                    following[occupied] = serial
                return candidate
            visited.append(serial)
            serial += 1
        raise WorkbenchCommandRejected("constraint_conflict", "无法为复制批次分配有效编号，请手工新增。")

    def apply_normalized(self, scope: BatchFactScope, payload):
        if not self.conn.in_transaction:
            raise RuntimeError("批量保存必须由工作台命令事务持有。")
        if payload["action"] in ("delete", "copy", "generate_operations"):
            scope.load()
        preparation = self.domain.preparation(scope)
        if payload["action"] == "generate_operations":
            return self._generate(payload, preparation)
        prepared = self._prepare_changes(payload, preparation)
        if payload["action"] == "copy":
            relations = preparation.relations
            return self._copy(payload, preparation.facts, relations, prepared)
        applied = self.domain.apply_prepared_many([change for _ref, _batch, change in prepared])
        outcomes = [{**item.data, "result": item.result} for item in applied]
        result = self._outcome(payload, outcomes)
        if payload["action"] == "delete":
            result.data["deleted_refs"] = payload["refs"]
        return result

    def _copy(self, payload, facts, source_relations, changes):
        writer, prepared, requirements = self._prepare_copy_write(facts, source_relations, changes)
        applied = self.domain.apply_prepared_many([change for _ref, _batch, change in changes])
        targets = [
            (change.business_code, [prepared[op["id"]] for op in source_relations[batch["batch_id"]]["operations"]])
            for _ref, batch, change in changes
        ]
        copied_by_batch = writer.copy_prepared_instances_many(targets)
        materials = BatchMaterialRepository(self.conn)
        outcomes = []
        for (ref, batch, change), result in zip(changes, applied):
            code = change.business_code
            batch_ops = source_relations[batch["batch_id"]]["operations"]
            mapping = {op["id"]: op_id for op, op_id in zip(batch_ops, copied_by_batch[code])}
            materials.copy_requirements(code, mapping, requirements=requirements[batch["batch_id"]])
            outcomes.append({**result.data, "source_ref": ref, "result": "committed"})
        return self._outcome(payload, outcomes)

    def _generate(self, payload, preparation):
        """确认在写事务里按同一规则重新分组，只给第一组生成；回执逐批给出生成道数，并给三组计数。第一组一定非空：预检
        第一组为空或有批次超出总工时上限时不签写票，签票后批次、工序或零件工艺有变化，确认守卫会先按指纹报“预检之后资料
        有变化”。"""
        rows = self._generation_rows(payload, preparation)
        generated = [(row, batch) for row, batch in rows if row["group"] == "generate"]
        counts = TemplateGeneration(self.conn, preparation.facts).write(
            [(row["business_code"], batch["part_no"]) for row, batch in generated]
        )
        result = self._outcome(
            payload,
            [
                {
                    "entity_ref": row["entity_ref"],
                    "business_code": row["business_code"],
                    "operation_count": counts[row["business_code"]],
                    "result": "committed",
                }
                for row, _batch in generated
            ],
        )
        result.data["groups"] = self._group_counts(rows)
        return result

    @staticmethod
    def _outcome(payload, outcomes):
        result = "committed" if any(row["result"] == "committed" for row in outcomes) else "unchanged"
        return WorkbenchCommandOutcome(
            result,
            {
                "items": outcomes,
                "count": len(outcomes),
                "action": payload["action"],
                "deleted_refs": [],
            },
        )
