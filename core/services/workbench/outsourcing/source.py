"""Verified outsourcing source instances: judgement over exact repository facts.

Source membership and active batch/entity identities verify whether an external
operation belongs to the target batch instance; readable labels are nullable
projections of verified, snapshot-local instances. The repository only reads;
every rejection is here.
"""

from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, cast

from core.models.workbench_outsourcing import (
    MAX_ROWS,
    MEMBER_KEYS,
    OPERATION_REVISION_KEYS,
    raw_facts,
    reject,
)
from data.repositories.workbench_outsourcing_source_repo import (
    WorkbenchOutsourcingSourceFacts,
    WorkbenchOutsourcingSourceRepository,
)


def _public_source(target, batch, part, supplier, operations) -> Dict[str, Any]:
    return {
        **target,
        "grouping_basis": "explicit_receipt_membership",
        "part": {
            "ref": part["identity"]["ref"],
            "business_code": part["row"]["part_no"],
            "label": part["row"]["part_name"],
        },
        "batch": {
            "ref": target["batch_ref"],
            "business_code": batch["row"]["batch_id"],
            "label": batch["row"]["part_name"],
        },
        "supplier": {
            "ref": target["supplier_ref"],
            "business_code": supplier["row"]["supplier_id"],
            "label": supplier["row"]["name"],
        },
        "operations": [
            {
                "operation_ref": op["identity"]["ref"],
                "business_code": op["row"]["op_code"],
                "sequence": op["row"]["seq"],
                "piece": op["row"]["piece_id"],
                "label": op["row"]["op_type_name"],
            }
            for op in operations
        ],
    }


def _source_identity(target, part, operations) -> Dict[str, Any]:
    return cast(
        Dict[str, Any],
        raw_facts(
            {
                "batch_ref": target["batch_ref"],
                "part_ref": part["identity"]["ref"],
                "supplier_ref": target["supplier_ref"],
                "members": [
                    {
                        "operation_ref": op["identity"]["ref"],
                        **{key: op["row"][key] for key in MEMBER_KEYS},
                    }
                    for op in operations
                ],
            }
        ),
    )


def _scoped_source(target, batch, part, supplier, operations) -> Dict[str, Any]:
    return {
        "identity": _source_identity(target, part, operations),
        "revisions": {
            "batch": batch["identity"]["revision"],
            "part": part["identity"]["revision"],
            "supplier": supplier["identity"]["revision"],
            "operations": raw_facts(
                [
                    [op["row"][key] for key in OPERATION_REVISION_KEYS]
                    for op in operations
                ]
            ),
        },
    }


class RegisteredTarget(NamedTuple):
    """An existing receipt's target resolved from the snapshot's captured facts and checked against its instance
    rules; a receipt that has to be signed builds its ScopedSource from these same facts."""

    target: Dict[str, Any]
    batch: Dict[str, Any]
    supplier: Dict[str, Any]
    part: Dict[str, Any]
    operations: List[Dict[str, Any]]

    def scoped_source(self) -> Dict[str, Any]:
        return _scoped_source(self.target, self.batch, self.part, self.supplier, self.operations)


class WorkbenchOutsourcingSourceService:
    def __init__(self, conn, *, repo=None):
        self.repo = WorkbenchOutsourcingSourceRepository(conn) if repo is None else repo

    def capture(self, targets, *, include_routes=False, include_memberships=False):
        """Resolve the same source rules from facts owned by this read snapshot."""
        return WorkbenchOutsourcingSourceService(
            None,
            repo=self.repo.capture(
                targets,
                include_routes=include_routes,
                include_memberships=include_memberships,
            ),
        )

    def memberships(self, operation_refs):
        """Existing receipt memberships of these operations, from this snapshot's captured facts."""
        return self._captured().memberships(operation_refs)

    def entity(self, ref, kind):
        loaded = self.repo.active_entity(ref, kind)
        if loaded is None:
            reject("原批次、零件或供应商已删除，请刷新重选。", "entity_not_found", 404)
        return loaded

    def _captured(self) -> WorkbenchOutsourcingSourceFacts:
        return cast(WorkbenchOutsourcingSourceFacts, self.repo)

    @staticmethod
    def operation(facts: WorkbenchOutsourcingSourceFacts, ref):
        loaded = facts.operation(ref)
        if loaded is None:
            reject("原工序已删除，请刷新重选。", "entity_not_found", 404)
        return loaded

    def require_contiguous(self, operations):
        """Validate new shipment membership; historical receipts keep their original membership."""
        if len(operations) < 2:
            return
        first = operations[0]["row"]
        route = self.repo.route_rows(first["batch_id"], first["piece_id"])
        selected = {op["row"]["id"] for op in operations}
        positions = [index for index, op_id in enumerate(route) if op_id in selected]
        between = route[min(positions) : max(positions) + 1]
        if any(op_id not in selected for op_id in between):
            reject(
                "合并发出必须选择同一次外协的连续工序，不能跨过自制工序或漏选中间工序。请按实际发出阶段分别登记。",
                "constraint_conflict",
                409,
            )

    def _resolve_raw(self, target):
        facts = self._captured()
        batch = self.entity(target["batch_ref"], "batch")
        supplier = self.entity(target["supplier_ref"], "supplier")
        part = facts.batch_part(target["batch_ref"])
        operations = [self.operation(facts, ref) for ref in target["operation_refs"]]
        return batch, supplier, part, operations

    def validate_target_rules(self, target, supplier, operations, *, new_registration: bool) -> None:
        """Same-version business rules checked after fact-snapshot confirmation."""
        for op in operations:
            row = op["row"]
            if row["source"] != "external" or op["batch_ref"] != target["batch_ref"]:
                reject("登记成员必须是所选批次的真实外协工序。", "constraint_conflict", 409)
            if row["supplier_id"] != supplier["row"]["supplier_id"]:
                reject("登记供应商与工序承接供应商不一致，请核对。", "constraint_conflict", 409)
        if len({op["row"]["piece_id"] for op in operations}) != 1:
            reject("合并发出的工序须属于同一批次分件。", "constraint_conflict", 409)
        if new_registration:
            self.require_contiguous(operations)

    def load_facts(self, target) -> Dict[str, Any]:
        """Resolve target identities and signing facts without same-version business conflict checks."""
        batch, supplier, part, operations = self._resolve_raw(target)
        scoped = _scoped_source(target, batch, part, supplier, operations)
        return {
            "public": _public_source(target, batch, part, supplier, operations),
            "identity": scoped["identity"],
            "scoped": scoped,
            "supplier": supplier,
            "operations": operations,
        }

    def registered_target(self, target) -> RegisteredTarget:
        """Validate an existing receipt's target instance rules; no signing identity is built here."""
        batch, supplier, part, operations = self._resolve_raw(target)
        self.validate_target_rules(target, supplier, operations, new_registration=False)
        return RegisteredTarget(target, batch, supplier, part, operations)

    def target_page(self, batch_ref, query: str, *, number: int, size: int):
        """Read one SQL page of external operations with joined live identities."""
        batch_id = None
        if batch_ref is not None:
            batch_id = self.entity(batch_ref, "batch")["row"]["batch_id"]
        return self.repo.target_page(batch_id, query, number=number, size=size)

    def unregistered_operation_rows(self):
        """Read bounded unregistered external operation rows for dashboard gap evaluation."""
        rows = self.repo.unregistered_operation_rows(MAX_ROWS)
        if len(rows) > MAX_ROWS:
            reject(f"外协工序超过{MAX_ROWS}项，请按批次号或工序查找，缩小范围。", "query_too_large", 413)
        return rows


def target_supplier_issues(row: Mapping[str, Any]) -> List[Dict[str, str]]:
    if row["supplier_ref"] is None:
        return [
            {
                "code": "supplier_missing",
                "message": "工序尚未配置外协供应商，请先补充供应商后再登记。",
            }
        ]
    return []


def project_target_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Project one SQL-joined live external operation row directly into its target DTO."""
    issues = target_supplier_issues(row)
    supplier_missing = bool(issues)
    return {
        "operation_ref": row["operation_ref"],
        "business_code": row["op_code"],
        "sequence": row["seq"],
        "piece": row["piece_id"],
        "label": row["op_type_name"],
        "batch_ref": row["batch_ref"],
        "supplier_ref": row["supplier_ref"],
        "outsourcing_ref": row["outsourcing_ref"],
        "can_register": not supplier_missing and row["outsourcing_ref"] is None,
        "issues": issues,
        "batch": {
            "ref": row["batch_ref"],
            "business_code": row["batch_id"],
            "label": row["batch_part_name"],
        },
        "supplier": (
            None
            if supplier_missing
            else {
                "ref": row["supplier_ref"],
                "business_code": row["supplier_id"],
                "label": row["supplier_name"],
            }
        ),
        "part": {
            "ref": row["part_ref"],
            "business_code": row["part_no"],
            "label": row["part_name"],
        },
    }


def project_target_rows(rows: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    return [project_target_row(row) for row in rows]
