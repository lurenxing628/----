"""建批与改批入口读取：文件导入预检与确认、批量写前准备的批次头、计划号+图号点查、建批撞号与物料点查、零件点查，
以及建批生成工序按零件读的现用模板。"""

from __future__ import annotations

import json
from typing import Any, Callable, Collection, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .sqlite_rows import raw_table_select_sql
from .workbench_batch_fact_reads import BATCH_FACT_TABLES, BatchFactReads


class WorkbenchBatchEntryRepository(BatchFactReads):
    def import_preview_tables(
        self,
        batch_codes: Sequence[str],
        part_nos: Sequence[str],
        *,
        admit_rows: Callable[[Mapping[str, Mapping[str, Any]], Mapping[str, Mapping[str, Any]]], Any],
    ) -> Dict[str, Any]:
        """按文件批号与图号批量点查批头与零件，交由 ``admit_rows`` 按物理源行顺次准入后，仅按实际需求补查完整关联、
        物料存在性、真新增候选的主批反连接，以及新建行要生成工序的零件的现用模板工序（``PartOperations``）。"""
        batches = (
            self.fetchall(
                f"{raw_table_select_sql('Batches')} WHERE batch_id IN (SELECT value FROM json_each(?)) ORDER BY rowid",
                (json.dumps(list(batch_codes)),),
            )
            if batch_codes
            else []
        )
        matched_ids = [row["batch_id"] for row in batches]
        all_parts = set(part_nos) | {row["part_no"] for row in batches}
        parts = self._fetch_union_by_rowid("Parts", (), [("part_no IN (SELECT value FROM json_each(?))", all_parts)])
        admitted = admit_rows(
            {row["batch_id"]: row for row in batches},
            {row["part_no"]: row for row in parts},
        )
        plan_parts = self.plan_part_batches(admitted.plan_part_pairs)
        templates = self._active_template_operations(admitted.template_part_nos) if admitted.template_part_nos else []
        entity_refs = self._fetch_active_entity_refs_by_pairs(
            [*(("part", pno) for pno in all_parts), *(("batch", bid) for bid in matched_ids)]
        )
        if not admitted.full_ids:
            light: Dict[str, Any] = {table: [] for table in BATCH_FACT_TABLES}
            light["Batches"] = batches
            light["Parts"] = parts
            light["PartOperations"] = templates
            light["WorkbenchEntityRefs"] = entity_refs
            light["outsourcing_receipt_counts"] = {}
            light["material_batch_ids"] = self.batch_ids_with_materials(admitted.material_only_ids)
            light["plan_part_batches"] = plan_parts
            light["admitted_import_rows"] = admitted.rows
            return light
        tables = self._scoped_relation_tables(batches, list(admitted.full_ids), (), entity_refs)
        tables["Parts"] = parts
        tables["PartOperations"] = templates
        material_ids = {row["batch_id"] for row in tables["BatchMaterials"]}
        material_ids |= self.batch_ids_with_materials(admitted.material_only_ids)
        tables["material_batch_ids"] = material_ids
        tables["plan_part_batches"] = plan_parts
        tables["admitted_import_rows"] = admitted.rows
        return tables

    def batch_ids_with_materials(self, batch_ids: Collection[str]) -> Set[str]:
        """返回 ``batch_ids`` 中挂有至少一条物料需求的批次号集合（轻量存在性查询，不读工序/台账/外协）。"""
        if not batch_ids:
            return set()
        rows = self.fetchall(
            'SELECT DISTINCT batch_id FROM "BatchMaterials" WHERE batch_id IN (SELECT value FROM json_each(?))',
            (json.dumps(list(batch_ids)),),
        )
        return {row["batch_id"] for row in rows}

    def batch_has_materials(self, batch_id: str) -> bool:
        """单批是否挂有物料需求（仅用于只改齐套状态时的轻量判断）。"""
        return (
            self.fetchone('SELECT 1 AS present FROM "BatchMaterials" WHERE batch_id=? LIMIT 1', (batch_id,)) is not None
        )

    def import_apply_tables(
        self,
        *,
        batch_refs: Sequence[str],
        part_refs: Sequence[str],
        create_codes: Sequence[str],
        create_plan_parts: Sequence[Tuple[str, str]],
    ) -> Dict[str, Any]:
        """导入确认的建批准备读取。``create_plan_parts`` 是带计划号的新建行 ``(计划号, 零件永久编号)``：零件编号按这次读到的
        零件身份换成图号，再成批点查库里已有的同计划同图号批次（``plan_part_batches``）。"""
        unique_refs = list(dict.fromkeys((*batch_refs, *part_refs)))
        joined = (
            self.fetchall(
                "SELECT r.ref AS _ref, r.kind AS _kind, r.entity_key AS _entity_key, "
                "r.revision AS _revision, r.active AS _active, "
                "b.* "
                "FROM json_each(?) AS j "
                'CROSS JOIN "WorkbenchEntityRefs" AS r '
                "ON r.ref = j.value AND r.kind IN ('batch', 'part') "
                'LEFT JOIN "Batches" AS b '
                "ON r.kind = 'batch' AND r.active = 1 AND b.batch_id = r.entity_key "
                "ORDER BY r.rowid",
                (json.dumps(unique_refs),),
            )
            if unique_refs
            else []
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
            if row["batch_id"] is not None:
                batches.append(row)
        part_by_ref = {row["ref"]: row["entity_key"] for row in entity_refs if row["kind"] == "part" and row["active"]}
        part_nos = {row["part_no"] for row in batches} | set(part_by_ref.values())
        parts = self._fetch_union_by_rowid("Parts", (), [("part_no IN (SELECT value FROM json_each(?))", part_nos)])
        existing_codes = (
            {
                row["batch_id"]
                for row in self.fetchall(
                    'SELECT batch_id FROM "Batches" WHERE batch_id IN (SELECT value FROM json_each(?))',
                    (json.dumps(list(create_codes)),),
                )
            }
            if create_codes
            else set()
        )
        plan_parts = [(plan_code, part_by_ref[part_ref]) for plan_code, part_ref in create_plan_parts]
        return {
            "Batches": batches,
            "Parts": parts,
            "WorkbenchEntityRefs": entity_refs,
            "batch_codes": existing_codes | {row["batch_id"] for row in batches},
            "plan_part_batches": self.plan_part_batches(plan_parts),
        }

    def scoped_entity_tables(self, target_refs: Sequence[str]) -> Dict[str, List[Dict[str, Any]]]:
        tables = self._scoped_batch_headers(target_refs)
        return {
            **tables,
            "Parts": self._fetch_union_by_rowid(
                "Parts",
                (),
                [("part_no IN (SELECT value FROM json_each(?))", {row["part_no"] for row in tables["Batches"]})],
            ),
        }

    def batch_exists(self, batch_id: str) -> bool:
        return self.fetchone('SELECT 1 AS present FROM "Batches" WHERE batch_id=? LIMIT 1', (batch_id,)) is not None

    def active_part_by_ref(self, ref: str) -> Optional[Dict[str, Any]]:
        return self.fetchone(
            "SELECT p.* "
            'FROM "WorkbenchEntityRefs" AS r '
            'CROSS JOIN "Parts" AS p ON p.part_no = r.entity_key '
            "WHERE r.ref = ? AND r.kind = 'part' AND r.active = 1",
            (ref,),
        )

    def template_tables(self, part_nos: Collection[str]) -> Dict[str, List[Dict[str, Any]]]:
        """``part_nos`` 这些零件的现用模板工序与外协组，连同模板工序与外协组的有效身份——
        ``TemplateLineageWriter.prepare_templates`` 的全部输入；表名与批次快照同名。不读零件行（调用方已持有）；没有零件
        （新建批次的零件工艺都还没齐）时不读。"""
        if not part_nos:
            return {"PartOperations": [], "ExternalGroups": [], "WorkbenchEntityRefs": []}
        part_operations, external_groups = self._template_rows(part_nos)
        return {
            "PartOperations": part_operations,
            "ExternalGroups": external_groups,
            "WorkbenchEntityRefs": self._fetch_active_entity_refs_by_pairs(
                self._template_identity_pairs(part_operations, external_groups)
            ),
        }

    def plan_part_batches(self, pairs: Collection[Tuple[str, str]]) -> Dict[Tuple[str, str], str]:
        """按唯一计划号集合走索引点查已有主批（经 ``BatchQuantitySplits`` 反连接排除拆出的分卡与子卡），
        再按请求的 ``(计划号, 图号)`` 集合筛选，返回 ``{(计划号, 图号): 主批号}``；没有主批的对不出现。"""
        if not pairs:
            return {}
        wanted = set(pairs)
        plan_codes = sorted({plan_code for plan_code, _part_no in wanted})
        rows = self.fetchall(
            'SELECT b.plan_code, b.part_no, b.batch_id FROM "Batches" AS b '
            'LEFT JOIN "BatchQuantitySplits" AS s ON s.child_batch_id = b.batch_id '
            "WHERE b.plan_code IN (SELECT value FROM json_each(?)) AND s.child_batch_id IS NULL",
            (json.dumps(plan_codes),),
        )
        return {key: row["batch_id"] for row in rows for key in ((row["plan_code"], row["part_no"]),) if key in wanted}
