"""批次事实读取的共同原语：按 rowid 合并读、按实际引用收窄的资源目录、身份点查、物料齐套两表、外协登记计数、
现用模板读取与批次关联闭包。列表、闭包、单批与建批入口各个读取仓储在这些原语上读各自的那一份事实。"""

from __future__ import annotations

import json
from typing import Any, Collection, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .base_repo import BaseRepository
from .sqlite_rows import raw_table_select_sql

BATCH_FACT_TABLES = (
    "Batches",
    "BatchOperations",
    "Parts",
    "PartOperations",
    "ExternalGroups",
    "BatchMaterials",
    "BatchMaterialStages",
    "BatchMaterialArrivals",
    "BatchQuantitySplits",
    "Materials",
    "Machines",
    "MachineOpTypes",
    "Operators",
    "OperatorMachine",
    "OperatorSkill",
    "OpTypes",
    "Suppliers",
    "WorkbenchSupplierOpTypes",
    "WorkbenchOperatorProfiles",
    "WorkbenchEntityRefs",
    "BatchExternalContexts",
)
#: ``gap_check_tables`` 的工序行在原表各列之外多读的台账读数，只供列表“工序缺项”判定用。
_EXECUTION_GAP_COLUMNS = ("rep_cnt", "known_qty", "records_complete")


def resource_owner_keys(
    operations: Sequence[Mapping[str, Any]],
    external_contexts: Sequence[Mapping[str, Any]],
    *,
    part_operations: Sequence[Mapping[str, Any]] = (),
    external_groups: Sequence[Mapping[str, Any]] = (),
    extra_ref_rows: Sequence[Mapping[str, Any]] = (),
) -> Tuple[Set[str], Set[str], Set[str], Set[str]]:
    machine_ids = {op["machine_id"] for op in operations if op["machine_id"] is not None} | {
        row["entity_key"] for row in extra_ref_rows if row["kind"] == "machine"
    }
    operator_ids = {op["operator_id"] for op in operations if op["operator_id"] is not None} | {
        row["entity_key"] for row in extra_ref_rows if row["kind"] == "operator"
    }
    supplier_ids = (
        {op["supplier_id"] for op in operations if op["supplier_id"] is not None}
        | {ctx["supplier_id"] for ctx in external_contexts if ctx["supplier_id"] is not None}
        | {op["supplier_id"] for op in part_operations if op["supplier_id"] is not None}
        | {grp["supplier_id"] for grp in external_groups if grp["supplier_id"] is not None}
        | {row["entity_key"] for row in extra_ref_rows if row["kind"] == "supplier"}
    )
    op_type_ids = (
        {op["op_type_id"] for op in operations if op["op_type_id"] is not None}
        | {op["op_type_id"] for op in part_operations if op["op_type_id"] is not None}
        | {row["entity_key"] for row in extra_ref_rows if row["kind"] == "op_type"}
    )
    return machine_ids, operator_ids, supplier_ids, op_type_ids


def _inspection_subset(
    inspected: Mapping[str, Any], batch_ids: Collection[str]
) -> Tuple[Dict[str, Any], Tuple[Set[str], Set[str], Set[str], Set[str]]]:
    """``inspected`` 是同一读事务里 ``gap_check_tables`` 读出的检查输入，覆盖 ``batch_ids`` 这些批次的全部工序（没有工序的
    批次不在其中）：从中切出它们的工序（去掉缺项判定多读的台账读数）、外协上下文及按实际所有者收窄的资源能力子集（均保 rowid 序），
    与按闭包直接读库得到的行完全一致。"""
    wanted = set(batch_ids)
    operations = [
        {key: value for key, value in row.items() if key not in _EXECUTION_GAP_COLUMNS}
        for row in inspected["BatchOperations"]
        if row["batch_id"] in wanted
    ]
    op_ids = {row["id"] for row in operations}
    external_contexts = [row for row in inspected["BatchExternalContexts"] if row["operation_id"] in op_ids]
    owner_keys = resource_owner_keys(operations, external_contexts)
    machine_ids, operator_ids, supplier_ids, op_type_ids = owner_keys
    return (
        {
            "BatchOperations": operations,
            "BatchExternalContexts": external_contexts,
            "Machines": [row for row in inspected["Machines"] if row["machine_id"] in machine_ids],
            "MachineOpTypes": [row for row in inspected["MachineOpTypes"] if row["machine_id"] in machine_ids],
            "Operators": [row for row in inspected["Operators"] if row["operator_id"] in operator_ids],
            "OperatorMachine": [
                row
                for row in inspected["OperatorMachine"]
                if row["operator_id"] in operator_ids and row["machine_id"] in machine_ids
            ],
            "OperatorSkill": [row for row in inspected["OperatorSkill"] if row["operator_id"] in operator_ids],
            "WorkbenchOperatorProfiles": [
                row for row in inspected["WorkbenchOperatorProfiles"] if row["operator_id"] in operator_ids
            ],
            "OpTypes": [row for row in inspected["OpTypes"] if row["op_type_id"] in op_type_ids],
            "Suppliers": [row for row in inspected["Suppliers"] if row["supplier_id"] in supplier_ids],
            "WorkbenchSupplierOpTypes": [
                row for row in inspected["WorkbenchSupplierOpTypes"] if row["supplier_id"] in supplier_ids
            ],
        },
        owner_keys,
    )


def _readiness_subset(readiness: Mapping[str, Any], batch_ids: Collection[str]) -> Dict[str, Any]:
    """``readiness`` 是同一读事务里判有效齐套读出的 ``material_readiness_tables``，覆盖 ``batch_ids`` 这些批次的全部物料需求
    （没挂需求的批次不在其中）：从中取出它们的需求与到料（仍按 rowid 先后），与直接读这些批次得到的行完全相同。"""
    wanted = set(batch_ids)
    materials = [row for row in readiness["BatchMaterials"] if row["batch_id"] in wanted]
    req_ids = {row["id"] for row in materials}
    return {
        "BatchMaterials": materials,
        "BatchMaterialArrivals": [
            row for row in readiness["BatchMaterialArrivals"] if row["requirement_id"] in req_ids
        ],
    }


class BatchFactReads(BaseRepository):
    def material_readiness_tables(
        self, batch_ids: Collection[str], *, ordered: bool = True
    ) -> Dict[str, List[Dict[str, Any]]]:
        """``batch_ids`` 这些批次的物料齐套两表：需求（含三态复核列）与分批到料（``ordered=True`` 时按 rowid 先后）。"""
        materials = self._fetch_union_by_rowid(
            "BatchMaterials", (), [("batch_id IN (SELECT value FROM json_each(?))", batch_ids)], ordered=ordered
        )
        req_ids = [row["id"] for row in materials]
        return {
            "BatchMaterials": materials,
            "BatchMaterialArrivals": self._fetch_union_by_rowid(
                "BatchMaterialArrivals",
                (),
                [("requirement_id IN (SELECT value FROM json_each(?))", req_ids)],
                ordered=ordered,
            ),
        }

    def _outsourcing_receipt_counts(self, batch_refs: Sequence[str]) -> Dict[str, int]:
        if not batch_refs:
            return {}
        rows = self.fetchall(
            'SELECT batch_ref, COUNT(*) AS cnt FROM "WorkbenchOutsourcingReceipts" '
            "WHERE batch_ref IN (SELECT value FROM json_each(?)) GROUP BY batch_ref",
            (json.dumps(list(batch_refs)),),
        )
        return {row["batch_ref"]: row["cnt"] for row in rows}

    def _fetch_union_by_rowid(
        self,
        table: str,
        fixed_clauses: Sequence[str],
        in_clauses: Sequence[Tuple[str, Collection[Any]]],
        *,
        ordered: bool = True,
    ) -> List[Dict[str, Any]]:
        active_in = [(clause, vals) for clause, vals in in_clauses if vals]
        if not fixed_clauses and not active_in:
            return []
        parts = list(fixed_clauses) + [clause for clause, _vals in active_in]
        params = tuple(json.dumps(list(vals)) for _clause, vals in active_in)
        order_sql = " ORDER BY rowid" if ordered else ""
        return self.fetchall(
            f"{raw_table_select_sql(table)} WHERE " + " OR ".join(f"({p})" for p in parts) + order_sql,
            params,
        )

    def _scoped_static_resource_tables(
        self,
        *,
        machine_ids: Collection[str],
        operator_ids: Collection[str],
        supplier_ids: Collection[str],
        op_type_ids: Collection[str],
        ordered: bool = True,
    ) -> Dict[str, List[Dict[str, Any]]]:
        order_sql = " ORDER BY rowid" if ordered else ""
        operator_machines = (
            self.fetchall(
                f"{raw_table_select_sql('OperatorMachine')} "
                "WHERE operator_id IN (SELECT value FROM json_each(?)) "
                f"AND machine_id IN (SELECT value FROM json_each(?)){order_sql}",
                (json.dumps(list(operator_ids)), json.dumps(list(machine_ids))),
            )
            if operator_ids and machine_ids
            else []
        )
        return {
            "Machines": self._fetch_union_by_rowid(
                "Machines", (), [("machine_id IN (SELECT value FROM json_each(?))", machine_ids)], ordered=ordered
            ),
            "MachineOpTypes": self._fetch_union_by_rowid(
                "MachineOpTypes", (), [("machine_id IN (SELECT value FROM json_each(?))", machine_ids)], ordered=ordered
            ),
            "Operators": self._fetch_union_by_rowid(
                "Operators", (), [("operator_id IN (SELECT value FROM json_each(?))", operator_ids)], ordered=ordered
            ),
            "OperatorMachine": operator_machines,
            "OperatorSkill": self._fetch_union_by_rowid(
                "OperatorSkill",
                (),
                [("operator_id IN (SELECT value FROM json_each(?))", operator_ids)],
                ordered=ordered,
            ),
            "WorkbenchOperatorProfiles": self._fetch_union_by_rowid(
                "WorkbenchOperatorProfiles",
                (),
                [("operator_id IN (SELECT value FROM json_each(?))", operator_ids)],
                ordered=ordered,
            ),
            "OpTypes": self._fetch_union_by_rowid(
                "OpTypes", (), [("op_type_id IN (SELECT value FROM json_each(?))", op_type_ids)], ordered=ordered
            ),
            "Suppliers": self._fetch_union_by_rowid(
                "Suppliers", (), [("supplier_id IN (SELECT value FROM json_each(?))", supplier_ids)], ordered=ordered
            ),
            "WorkbenchSupplierOpTypes": self._fetch_union_by_rowid(
                "WorkbenchSupplierOpTypes",
                (),
                [("supplier_id IN (SELECT value FROM json_each(?))", supplier_ids)],
                ordered=ordered,
            ),
        }

    def _fetch_entity_refs_by_refs(
        self,
        refs: Iterable[str],
        *,
        kind: Optional[str] = None,
        active_only: bool = False,
    ) -> List[Dict[str, Any]]:
        ref_list = list(refs)
        if not ref_list:
            return []
        clauses = ["r.ref = j.value"]
        params: List[Any] = [json.dumps(ref_list)]
        if kind is not None:
            clauses.append("r.kind = ?")
            params.append(kind)
        if active_only:
            clauses.append("r.active = 1")
        return self.fetchall(
            "SELECT r.* FROM json_each(?) AS j "
            'CROSS JOIN "WorkbenchEntityRefs" AS r '
            f"ON {' AND '.join(clauses)} "
            "ORDER BY r.rowid",
            tuple(params),
        )

    def _fetch_active_entity_refs_by_pairs(
        self,
        pairs: Iterable[Tuple[str, Any]],
        *,
        seed_rows: Sequence[Dict[str, Any]] = (),
    ) -> List[Dict[str, Any]]:
        seeded_active = {(row["kind"], row["entity_key"]) for row in seed_rows if row["active"]}
        unique_pairs = sorted(
            {
                pair
                for kind, key in pairs
                if key is not None
                for pair in ((kind, str(key)),)
                if pair not in seeded_active
            }
        )
        fetched = (
            self.fetchall(
                "SELECT r.* FROM json_each(?) AS p "
                'CROSS JOIN "WorkbenchEntityRefs" AS r '
                "ON r.kind = json_extract(p.value, '$[0]') "
                "AND r.entity_key = json_extract(p.value, '$[1]') "
                "AND r.active = 1 "
                "ORDER BY r.rowid",
                (json.dumps(unique_pairs),),
            )
            if unique_pairs
            else []
        )
        return [*seed_rows, *fetched] if seed_rows else fetched

    def _scoped_relation_tables(
        self,
        batches: List[Dict[str, Any]],
        batch_ids: List[str],
        part_nos: Collection[str],
        seed_entity_refs: Sequence[Dict[str, Any]],
        *,
        readiness: Optional[Mapping[str, Any]] = None,
        inspected: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """``batch_ids`` 这些批次的完整关联闭包：工序、外协上下文与按实际引用收窄的资源目录，物料需求、到料与用料绑定，
        拆批关系（两侧都算），零件、物料、有效身份与外协登记计数；``batches`` 是交出的批次头，导入预检里可以多于
        ``batch_ids``。用料绑定的各写入口只绑本批整批工序，按这些批次的需求读出的就是它们的全部绑定。``readiness`` 与
        ``inspected`` 见 ``closure_batch_tables``。"""
        batch_id_set = set(batch_ids)
        if inspected is None:
            operations = self._fetch_union_by_rowid(
                "BatchOperations", (), [("batch_id IN (SELECT value FROM json_each(?))", batch_ids)]
            )
            op_ids = [row["id"] for row in operations]
            external_contexts = self._fetch_union_by_rowid(
                "BatchExternalContexts", (), [("operation_id IN (SELECT value FROM json_each(?))", op_ids)]
            )
            owner_keys = resource_owner_keys(operations, external_contexts)
            machine_ids, operator_ids, supplier_ids, op_type_ids = owner_keys
            inspection = {
                "BatchOperations": operations,
                "BatchExternalContexts": external_contexts,
                **self._scoped_static_resource_tables(
                    machine_ids=machine_ids,
                    operator_ids=operator_ids,
                    supplier_ids=supplier_ids,
                    op_type_ids=op_type_ids,
                ),
            }
        else:
            inspection, owner_keys = _inspection_subset(inspected, batch_ids)
            machine_ids, operator_ids, supplier_ids, op_type_ids = owner_keys
        material_tables = (
            self.material_readiness_tables(batch_ids) if readiness is None else _readiness_subset(readiness, batch_ids)
        )
        req_ids = [row["id"] for row in material_tables["BatchMaterials"]]
        material_ids = {row["material_id"] for row in material_tables["BatchMaterials"]}
        pairs: List[Tuple[str, Any]] = [
            *(("batch", bid) for bid in (row["batch_id"] for row in batches)),
            *(("part", pno) for pno in part_nos),
            *(("machine", mid) for mid in machine_ids),
            *(("operator", oid) for oid in operator_ids),
            *(("supplier", sid) for sid in supplier_ids),
            *(("op_type", otid) for otid in op_type_ids),
            *(("material", mat_id) for mat_id in material_ids),
        ]
        entity_refs = self._fetch_active_entity_refs_by_pairs(pairs, seed_rows=seed_entity_refs)
        active_batch_refs = [
            row["ref"]
            for row in entity_refs
            if row["kind"] == "batch" and row["active"] and row["entity_key"] in batch_id_set
        ]
        return {
            "Batches": batches,
            "Parts": self._fetch_union_by_rowid(
                "Parts", (), [("part_no IN (SELECT value FROM json_each(?))", part_nos)]
            ),
            "PartOperations": [],
            "ExternalGroups": [],
            **material_tables,
            "BatchMaterialStages": self._fetch_union_by_rowid(
                "BatchMaterialStages", (), [("requirement_id IN (SELECT value FROM json_each(?))", req_ids)]
            ),
            "BatchQuantitySplits": self._fetch_union_by_rowid(
                "BatchQuantitySplits",
                (),
                [
                    ("source_batch_id IN (SELECT value FROM json_each(?))", batch_ids),
                    ("child_batch_id IN (SELECT value FROM json_each(?))", batch_ids),
                ],
            ),
            "Materials": self._fetch_union_by_rowid(
                "Materials", (), [("material_id IN (SELECT value FROM json_each(?))", material_ids)]
            ),
            "WorkbenchEntityRefs": entity_refs,
            "outsourcing_receipt_counts": self._outsourcing_receipt_counts(active_batch_refs),
            **inspection,
        }

    def _active_batches_with_refs(
        self, target_refs: Sequence[str]
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        unique_refs = list(dict.fromkeys(target_refs))
        if not unique_refs:
            return [], []
        joined = self.fetchall(
            "SELECT r.ref AS _ref, r.kind AS _kind, r.entity_key AS _entity_key, "
            "r.revision AS _revision, r.active AS _active, "
            "b.* "
            "FROM json_each(?) AS j "
            'CROSS JOIN "WorkbenchEntityRefs" AS r '
            "ON r.ref = j.value AND r.kind = 'batch' AND r.active = 1 "
            'CROSS JOIN "Batches" AS b ON b.batch_id = r.entity_key '
            "ORDER BY b.rowid",
            (json.dumps(unique_refs),),
        )
        entity_refs: List[Dict[str, Any]] = []
        batches: List[Dict[str, Any]] = []
        for row in joined:
            entity_refs.append(
                {
                    "ref": row.pop("_ref"),
                    "kind": row.pop("_kind"),
                    "entity_key": row.pop("_entity_key"),
                    "revision": row.pop("_revision"),
                    "active": row.pop("_active"),
                }
            )
            batches.append(row)
        return batches, entity_refs

    def _scoped_batch_headers(self, target_refs: Sequence[str]) -> Dict[str, List[Dict[str, Any]]]:
        batches, entity_refs = self._active_batches_with_refs(target_refs)
        return {"Batches": batches, "WorkbenchEntityRefs": entity_refs}

    def _active_template_operations(self, part_nos: Collection[str]) -> List[Dict[str, Any]]:
        """``part_nos`` 这些零件的现用模板工序（``status='active'``），按 rowid 先后。"""
        return self.fetchall(
            f"{raw_table_select_sql('PartOperations')} "
            "WHERE part_no IN (SELECT value FROM json_each(?)) AND status='active' ORDER BY rowid",
            (json.dumps(list(part_nos)),),
        )

    def _template_rows(self, part_nos: Collection[str]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """``part_nos`` 这些零件的现用模板工序（``status='active'``）与外协组，各按 rowid 先后。"""
        return (
            self._active_template_operations(part_nos),
            self.fetchall(
                f"{raw_table_select_sql('ExternalGroups')} WHERE part_no IN (SELECT value FROM json_each(?)) ORDER BY rowid",
                (json.dumps(list(part_nos)),),
            ),
        )

    @staticmethod
    def _template_identity_pairs(
        part_operations: Sequence[Mapping[str, Any]], external_groups: Sequence[Mapping[str, Any]]
    ) -> List[Tuple[str, Any]]:
        return [
            *(("template_operation", op["id"]) for op in part_operations),
            *(("template_external_group", grp["group_id"]) for grp in external_groups),
        ]
