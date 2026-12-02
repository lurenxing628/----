"""Exact-set bulk preview and atomic application; no partial success claims."""

import re

from core.models.workbench_batch import normalize_batch_input, object_fields, public_ref
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.services.scheduler.template_lineage import TemplateLineageWriter
from core.shared.strict_parse import JS_SAFE_INT_MAX
from data.repositories.batch_material_repo import BatchMaterialRepository

from .projection import BatchProjection
from .scope import BatchFactScope
from .service import WorkbenchBatchService, stored_batch_values


def normalize_bulk(payload):
    object_fields(payload, ("action", "refs", "patch"), ("action", "refs"))
    if payload["action"] not in ("update", "delete", "copy"):
        raise WorkbenchCommandRejected("invalid_input", "不支持这种批量操作。", 400)
    refs = payload["refs"]
    if not isinstance(refs, list) or not 1 <= len(refs) <= 5000:
        raise WorkbenchCommandRejected("invalid_input", "请选择 1 到 5000 批。", 400)
    refs = [public_ref(ref) for ref in refs]
    if len(set(refs)) != len(refs):
        raise WorkbenchCommandRejected("invalid_input", "选中的批次里有重复，请重新选择。", 400)
    patch = object_fields(payload.get("patch", {}), ("priority", "due_date", "remark") if payload["action"] == "update" else ())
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
                code = self._copy_code(batch["batch_id"], preparation.used_codes, successors)
                with stored_batch_values(ref, batch, "复制"):
                    change = preparation.copy(batch, code)
            else:
                change = preparation.prepare(payload["action"], {"fields": payload["patch"]}, ref)
                batch = preparation.batches[change.business_code]
            prepared.append((ref, batch, change))
        return prepared

    @staticmethod
    def _check_copy_stage_requirements(source_relations, changes):
        for _ref, batch, _change in changes:
            invalid_stage_reqs = source_relations[batch["batch_id"]]["invalid_stage_reqs"]
            if invalid_stage_reqs:
                problem = next(iter(invalid_stage_reqs.values()))
                raise WorkbenchCommandRejected(problem.code, problem.message)

    def _prepare_copy_write(self, facts, source_relations, changes):
        self._check_copy_stage_requirements(source_relations, changes)
        source_operations = [
            op
            for _ref, batch, _change in changes
            for op in source_relations[batch["batch_id"]]["operations"]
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

    def plan_normalized(self, scope: BatchFactScope, payload):
        facts = scope.load()
        preparation = self.domain.preparation(scope)
        prepared = self._prepare_changes(payload, preparation)
        # 关系索引由 preparation 按需建一次（删除准备时已建好，修改和复制在这里首次建），直接交给投影复用。
        relations = preparation.relations
        if payload["action"] == "copy":
            self._check_copy_stage_requirements(relations, prepared)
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
        return {
            "operation": "batch.bulk_confirm",
            "action": payload["action"],
            "rows": rows,
            "count": len(rows),
            "warnings": (
                [{"code": "copied_materials_unconfirmed", "message": "复制时保留物料需求，到料量从 0 开始，齐套和齐套日期需要重新核对。"}]
                if payload["action"] == "copy"
                else []
            ),
        }

    @staticmethod
    def _copy_code(code, used, successors):
        """Find the nearest free suffix, sharing occupied runs within this operation."""
        match = re.search(r"([0-9]+)$", code)
        prefix = code[:match.start()] if match else code + "-copy-"
        digits = len(match[1]) if match else 1
        serial = (int(match[1]) if match else 0) + 1
        following, visited = successors.setdefault((prefix, digits), {}), []
        while serial <= JS_SAFE_INT_MAX:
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
        if payload["action"] in ("delete", "copy"):
            scope.load()
        preparation = self.domain.preparation(scope)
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
        outcomes = []
        for (ref, batch, change), result in zip(changes, applied):
            code = change.business_code
            batch_ops = source_relations[batch["batch_id"]]["operations"]
            copied_ids = writer.copy_prepared_instances(code, [prepared[op["id"]] for op in batch_ops])
            mapping = {op["id"]: op_id for op, op_id in zip(batch_ops, copied_ids)}
            BatchMaterialRepository(self.conn).copy_requirements(
                code, mapping, requirements=requirements[batch["batch_id"]]
            )
            outcomes.append({**result.data, "source_ref": ref, "result": "committed"})
        return self._outcome(payload, outcomes)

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
