"""单批读取：按永久编号点查批次与身份、单批关联闭包（详情、同步、拆批、逐道改工序）、详情里卡的父批门点查，
以及撤销拆批的两批闭包。工序的出生血缘由调用方按已取得的工序永久编号经 ``WorkbenchTemplateLineageRepository.origin_rows`` 读。"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Sequence, Tuple

from core.models.workbench_batch import split_code_candidates
from core.models.workbench_identity import WorkbenchEntityIdentity

from .sqlite_rows import raw_table_select_sql
from .workbench_batch_fact_reads import BatchFactReads, resource_owner_keys


class WorkbenchSingleBatchRepository(BatchFactReads):
    def active_batch_with_identity_by_ref(self, ref: str) -> Optional[Tuple[WorkbenchEntityIdentity, Dict[str, Any]]]:
        row = self.fetchone(
            "SELECT ref AS _ref, revision AS _revision, b.* "
            'FROM "WorkbenchEntityRefs" '
            'CROSS JOIN "Batches" AS b ON b.batch_id = entity_key '
            "WHERE ref = ? AND kind = 'batch' AND active = 1",
            (ref,),
        )
        if row is None:
            return None
        ref_val = row.pop("_ref")
        revision = row.pop("_revision")
        return WorkbenchEntityIdentity(ref_val, "batch", row["batch_id"], revision, True), row

    def single_batch_tables(
        self,
        batch_row: Dict[str, Any],
        batch_identity: WorkbenchEntityIdentity,
        *,
        include_template: bool = False,
        include_split_codes: bool = False,
        extra_refs: Sequence[str] = (),
    ) -> Dict[str, Any]:
        """单批读取：本批工序、外协上下文、物料与拆批关系，按实际引用收窄的资源目录与它们的有效身份。拆批关系两侧批次
        的有效身份一并读出；本批的父批若也是某次拆批的子批，``split_parent_is_child`` 为真。``include_template``（详情与
        工序同步）另读零件现用模板（与 ``template_tables`` 同一读取）与模板身份；``include_split_codes``（拆批）另点查
        制度规定的子批候选号（``core.models.workbench_batch.split_code_candidates``）是否已被占用，记在快照键
        ``split_code_candidates``。"""
        batch_id, part_no = batch_row["batch_id"], batch_row["part_no"]
        batch_ref = batch_identity.ref
        operations = self.fetchall(
            f"{raw_table_select_sql('BatchOperations')} WHERE batch_id=? ORDER BY rowid", (batch_id,)
        )
        op_sub, req_sub = (
            'SELECT id FROM "BatchOperations" WHERE batch_id=?',
            'SELECT id FROM "BatchMaterials" WHERE batch_id=?',
        )
        external_contexts = self.fetchall(
            f"{raw_table_select_sql('BatchExternalContexts')} WHERE operation_id IN ({op_sub}) ORDER BY rowid",
            (batch_id,),
        )
        batch_materials = self.fetchall(
            f"{raw_table_select_sql('BatchMaterials')} WHERE batch_id=? ORDER BY rowid", (batch_id,)
        )
        arrivals = self.fetchall(
            f"{raw_table_select_sql('BatchMaterialArrivals')} WHERE requirement_id IN ({req_sub}) ORDER BY rowid",
            (batch_id,),
        )
        # 用料绑定的各写入口只绑本批整批工序：按本批需求读出的就是本批的全部绑定。
        stages = self.fetchall(
            f"{raw_table_select_sql('BatchMaterialStages')} WHERE requirement_id IN ({req_sub}) ORDER BY rowid",
            (batch_id,),
        )
        splits = self.fetchall(
            f"{raw_table_select_sql('BatchQuantitySplits')} WHERE source_batch_id=? OR child_batch_id=? ORDER BY rowid",
            (batch_id, batch_id),
        )
        parent_id = next((row["source_batch_id"] for row in splits if row["child_batch_id"] == batch_id), None)
        # 每条拆批关系的另一侧：本批的父批，或它拆出的分卡、子卡。
        relative_ids = [
            row["child_batch_id"] if row["source_batch_id"] == batch_id else row["source_batch_id"] for row in splits
        ]
        parent_is_child = (
            parent_id is not None
            and self.fetchone('SELECT 1 AS present FROM "BatchQuantitySplits" WHERE child_batch_id=?', (parent_id,))
            is not None
        )
        receipt_cnt = int(
            self.fetchvalue(
                'SELECT COUNT(*) FROM "WorkbenchOutsourcingReceipts" WHERE batch_ref=?',
                (batch_ref,),
            )
        )
        parts = self.fetchall(raw_table_select_sql("Parts") + " WHERE part_no=? ORDER BY rowid", (part_no,))
        part_operations, external_groups = self._template_rows([part_no]) if include_template else ([], [])
        extra_ref_rows = self._fetch_entity_refs_by_refs(ref for ref in extra_refs if ref != batch_ref)
        machine_ids, operator_ids, supplier_ids, op_type_ids = resource_owner_keys(
            operations,
            external_contexts,
            part_operations=part_operations,
            external_groups=external_groups,
            extra_ref_rows=extra_ref_rows,
        )
        material_ids = {row["material_id"] for row in batch_materials} | {
            row["entity_key"] for row in extra_ref_rows if row["kind"] == "material"
        }
        seed_rows = [
            {
                "ref": batch_ref,
                "kind": batch_identity.kind,
                "entity_key": batch_identity.entity_key,
                "revision": batch_identity.revision,
                "active": int(batch_identity.active),
            },
            *extra_ref_rows,
        ]
        pairs: List[Tuple[str, Any]] = [
            ("part", part_no),
            *(("machine", mid) for mid in machine_ids),
            *(("operator", oid) for oid in operator_ids),
            *(("supplier", sid) for sid in supplier_ids),
            *(("op_type", otid) for otid in op_type_ids),
            *(("material", mat_id) for mat_id in material_ids),
            *(("batch", relative_id) for relative_id in relative_ids),
            *self._template_identity_pairs(part_operations, external_groups),
        ]
        entity_refs = self._fetch_active_entity_refs_by_pairs(pairs, seed_rows=seed_rows)
        tables: Dict[str, Any] = {
            "Batches": [batch_row],
            "BatchOperations": operations,
            "Parts": parts,
            "PartOperations": part_operations,
            "ExternalGroups": external_groups,
            "BatchMaterials": batch_materials,
            "BatchMaterialStages": stages,
            "BatchMaterialArrivals": arrivals,
            "BatchQuantitySplits": splits,
            "split_parent_is_child": parent_is_child,
            "outsourcing_receipt_counts": {batch_ref: receipt_cnt} if receipt_cnt else {},
            "BatchExternalContexts": external_contexts,
            **self._scoped_static_resource_tables(
                machine_ids=machine_ids,
                operator_ids=operator_ids,
                supplier_ids=supplier_ids,
                op_type_ids=op_type_ids,
            ),
            "Materials": self._fetch_union_by_rowid(
                "Materials", (), [("material_id IN (SELECT value FROM json_each(?))", material_ids)]
            ),
            "WorkbenchEntityRefs": entity_refs,
        }
        if include_split_codes:
            card_codes, sub_card_code = split_code_candidates(batch_id)
            tables["split_code_candidates"] = {
                "card_codes": card_codes,
                "sub_card_code": sub_card_code,
                "occupied_codes": {
                    row["batch_id"]
                    for row in self.fetchall(
                        'SELECT batch_id FROM "Batches" WHERE batch_id IN (SELECT value FROM json_each(?))',
                        (json.dumps([*card_codes, sub_card_code]),),
                    )
                },
            }
        return tables

    def unsplit_tables(self, batch_row: Dict[str, Any], batch_identity: WorkbenchEntityIdentity) -> Dict[str, Any]:
        """撤销拆批读取：要撤销的卡 ``batch_row`` 与它的父批（它不是拆出来的卡时只有它自己），两批的完整关联闭包（与按批次
        选取同一 ``_scoped_relation_tables``，拆批关系含这张卡拆出的下级子卡）。"""
        seed_rows = [
            {
                "ref": batch_identity.ref,
                "kind": batch_identity.kind,
                "entity_key": batch_identity.entity_key,
                "revision": batch_identity.revision,
                "active": int(batch_identity.active),
            }
        ]
        batches = [batch_row]
        parent = self.fetchone(
            "SELECT r.ref AS _ref, r.revision AS _revision, b.* "
            'FROM "BatchQuantitySplits" AS s '
            'CROSS JOIN "Batches" AS b ON b.batch_id = s.source_batch_id '
            "CROSS JOIN \"WorkbenchEntityRefs\" AS r ON r.kind = 'batch' AND r.active = 1 AND r.entity_key = b.batch_id "
            "WHERE s.child_batch_id = ?",
            (batch_row["batch_id"],),
        )
        if parent is not None:
            seed_rows.append(
                {
                    "ref": parent.pop("_ref"),
                    "kind": "batch",
                    "entity_key": parent["batch_id"],
                    "revision": parent.pop("_revision"),
                    "active": 1,
                }
            )
            batches.append(parent)
        return self._scoped_relation_tables(
            batches, [row["batch_id"] for row in batches], {batch_row["part_no"]}, seed_rows
        )

    def single_materials_tables(
        self,
        batch_row: Dict[str, Any],
        batch_identity: WorkbenchEntityIdentity,
        *,
        extra_refs: Sequence[str] = (),
    ) -> Dict[str, Any]:
        """单批物料维护窄读：仅读本批工序（核对用料工序归属与整批性）、本批物料需求/到料/用料绑定、关联物料及对应活跃身份，
        不读零件、模板、外协、拆批、资源目录、计划成员与执行台账。"""
        batch_id = batch_row["batch_id"]
        batch_ref = batch_identity.ref
        req_sub = 'SELECT id FROM "BatchMaterials" WHERE batch_id=?'
        operations = self.fetchall(
            f"{raw_table_select_sql('BatchOperations')} WHERE batch_id=? ORDER BY rowid", (batch_id,)
        )
        batch_materials = self.fetchall(
            f"{raw_table_select_sql('BatchMaterials')} WHERE batch_id=? ORDER BY rowid", (batch_id,)
        )
        arrivals = self.fetchall(
            f"{raw_table_select_sql('BatchMaterialArrivals')} WHERE requirement_id IN ({req_sub}) ORDER BY rowid",
            (batch_id,),
        )
        stages = self.fetchall(
            f"{raw_table_select_sql('BatchMaterialStages')} WHERE requirement_id IN ({req_sub}) ORDER BY rowid",
            (batch_id,),
        )
        extra_ref_rows = self._fetch_entity_refs_by_refs(ref for ref in extra_refs if ref != batch_ref)
        material_ids = {row["material_id"] for row in batch_materials} | {
            row["entity_key"] for row in extra_ref_rows if row["kind"] == "material"
        }
        seed_rows = [
            {
                "ref": batch_ref,
                "kind": batch_identity.kind,
                "entity_key": batch_identity.entity_key,
                "revision": batch_identity.revision,
                "active": int(batch_identity.active),
            },
            *extra_ref_rows,
        ]
        entity_refs = self._fetch_active_entity_refs_by_pairs(
            (("material", mat_id) for mat_id in material_ids), seed_rows=seed_rows
        )
        return {
            "Batches": [batch_row],
            "BatchOperations": operations,
            "BatchMaterials": batch_materials,
            "BatchMaterialStages": stages,
            "BatchMaterialArrivals": arrivals,
            "Materials": self._fetch_union_by_rowid(
                "Materials", (), [("material_id IN (SELECT value FROM json_each(?))", material_ids)]
            ),
            "WorkbenchEntityRefs": entity_refs,
        }

    def split_parent_gate_tables(self, parent_id: str, parent_ref: str) -> Dict[str, Any]:
        """详情读取里卡的父批过结构门要的三项点查：父批工序编号、有效报工数（直查台账读模型）与外协登记数（与各读取同一
        ``_outsourcing_receipt_counts``）。"""
        operation_ids = [
            row["id"]
            for row in self.fetchall('SELECT id FROM "BatchOperations" WHERE batch_id=? ORDER BY rowid', (parent_id,))
        ]
        report_count = int(
            self.fetchvalue(
                "SELECT COALESCE(SUM(oes.active_report_count), 0) "
                'FROM "BatchOperations" bo '
                'JOIN "WorkbenchPlanSourceRefs" psr ON psr.active = 1 AND psr.source_key = CAST(bo.id AS TEXT) '
                'JOIN "OperationExecutionStates" oes ON oes.operation_ref = psr.ref '
                "WHERE bo.batch_id = ?",
                (parent_id,),
            )
        )
        return {
            "operation_ids": operation_ids,
            "report_count": report_count,
            "outsourcing_receipt_counts": self._outsourcing_receipt_counts([parent_ref]),
        }
