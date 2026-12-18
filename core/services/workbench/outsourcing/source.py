"""Verified outsourcing source instances: judgement over exact repository facts.

Source membership and active batch/entity identities verify whether an external
operation belongs to the target batch instance; readable labels are nullable
projections of verified, snapshot-local instances. The repository only reads;
every rejection is here.
"""

from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Tuple, cast

from core.models.duration import us_to_days
from core.models.target_quantity import target_quantity
from core.models.workbench_outsourcing import (
    MEMBER_KEYS,
    OPERATION_REVISION_KEYS,
    raw_facts,
    reject,
)
from core.services.workbench.facts.preflight_checks import ExternalContextVerdicts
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


def _target_quantity(batch, operations) -> int:
    """这次外协应回的件数：成员同属的分件为 1 件，整批工序为批次数量，与报工台账的目标数量同一规则。"""
    return target_quantity(operations[0]["row"]["piece_id"], batch["row"]["quantity"])[1]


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

    @property
    def target_quantity(self) -> int:
        return _target_quantity(self.batch, self.operations)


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
        """Resolve target identities, signing facts and the pieces to bring back, without same-version business
        conflict checks."""
        batch, supplier, part, operations = self._resolve_raw(target)
        scoped = _scoped_source(target, batch, part, supplier, operations)
        return {
            "public": _public_source(target, batch, part, supplier, operations),
            "identity": scoped["identity"],
            "scoped": scoped,
            "supplier": supplier,
            "operations": operations,
            "target_quantity": _target_quantity(batch, operations),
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


def target_supplier_issues(row: Mapping[str, Any]) -> List[Dict[str, str]]:
    if row["supplier_ref"] is None:
        return [
            {
                "code": "supplier_missing",
                "message": "工序尚未配置外协供应商，请先补充供应商后再登记。",
            }
        ]
    return []


def resolve_target_external_cycles(
    rows: Sequence[Mapping[str, Any]],
    contexts_by_op_id: Mapping[int, Mapping[str, Any]],
    merged_member_ops: List[Dict[str, Any]],
) -> Dict[str, Tuple[Optional[int], Optional[str]]]:
    """按批次冻结的 BatchExternalContexts 与完整合并段成员供应商一致性判定每道外协目标的有效工艺周期（整数微秒）与段编号：
    - 冻结上下文合法且 merge_mode == 'merged'（段内供应商一致且表约束保证 total_us > 0）：交付 total_us 与冻结 group_ref；
    - 冻结上下文合法且非合并工序：交付 BatchOperations.ext_us，external_group_ref 为 None；
    - 冻结上下文缺失或失配：与批次工序投影（``BatchOperationInspector.operation_record_details``）同口径置空，不回退合并段成员
      残留的逐序 ext_us。"""
    if not rows:
        return {}
    batch_part_nos = {row["batch_id"]: row["part_no"] for row in rows}
    verdicts = ExternalContextVerdicts(contexts_by_op_id)
    members = verdicts.merged_members(merged_member_ops, batch_part_nos) if merged_member_ops else {}
    resolved: Dict[str, Tuple[Optional[int], Optional[str]]] = {}
    for row in rows:
        context, _problem = verdicts.supplier_verdict(
            members,
            row["operation_id"],
            part_no=row["part_no"],
            sequence=row["seq"],
            supplier_id=row["supplier_id"],
            batch_id=row["batch_id"],
            piece_id=row["piece_id"],
        )
        if context is None:
            resolved[row["operation_ref"]] = (None, None)
        elif context["merge_mode"] == "merged":
            resolved[row["operation_ref"]] = (context["total_us"], context["group_ref"])
        else:
            resolved[row["operation_ref"]] = (row["ext_us"], None)
    return resolved


def project_target_row(
    row: Mapping[str, Any],
    *,
    ext_us: Optional[int],
    external_group_ref: Optional[str],
) -> Dict[str, Any]:
    """Project one SQL-joined live external operation row directly into its target DTO; its cycle is shown in days."""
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
        "ext_days": None if ext_us is None else us_to_days(ext_us),
        "external_group_ref": external_group_ref,
        "target_quantity": target_quantity(row["piece_id"], row["batch_quantity"])[1],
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


def project_target_rows(
    rows: Iterable[Mapping[str, Any]],
    cycles_by_ref: Mapping[str, Tuple[Optional[int], Optional[str]]],
) -> List[Dict[str, Any]]:
    return [
        project_target_row(
            row,
            ext_us=cycles_by_ref[row["operation_ref"]][0],
            external_group_ref=cycles_by_ref[row["operation_ref"]][1],
        )
        for row in rows
    ]
