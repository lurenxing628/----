"""报工校验只读事实：实体编号连设备能做的工种、完整批次路线、引用了某报工的定额采用记录。

只返回行；定额采用记录的上限判断（LIMIT 10001 后的 >10000）归调用方服务。
"""

from __future__ import annotations

import json
from typing import Any, Collection, Dict, List, Sequence

from .base_repo import BaseRepository
from .machine_capability_repo import MachineCapabilityRepository


class WorkbenchReportValidationRepository(BaseRepository):
    def entity_rows_with_machine_type(
        self, refs: Collection[str], *, qualification_refs: Collection[str]
    ) -> List[Dict[str, Any]]:
        """读取这些 ref 的实体行，附带设备/人员存储状态与人员停用原因；仅对 ``qualification_refs`` 中的设备附带能做的全部工种 op_type_ids。"""
        if not refs:
            return []
        result = self.fetchall(
            """SELECT e.*,
                CASE WHEN e.active=0 THEN NULL WHEN e.kind='machine' THEN m.status
                     WHEN e.kind='operator' THEN o.status END AS stored_status,
                CASE WHEN e.active=1 AND e.kind='operator' THEN op.inactive_reason END AS inactive_reason
                FROM WorkbenchEntityRefs e
                LEFT JOIN Machines m ON e.kind='machine' AND e.active=1 AND m.machine_id=e.entity_key
                LEFT JOIN Operators o ON e.kind='operator' AND e.active=1 AND o.operator_id=e.entity_key
                LEFT JOIN WorkbenchOperatorProfiles op ON e.kind='operator' AND e.active=1 AND op.operator_id=e.entity_key
                WHERE e.ref IN (SELECT value FROM json_each(?))""",
            (json.dumps(list(refs)),),
        )
        qual_refs = set(qualification_refs)
        machine_keys = [row["entity_key"] for row in result if row["kind"] == "machine" and row["ref"] in qual_refs]
        capabilities = MachineCapabilityRepository(self.conn).by_machines(machine_keys) if machine_keys else {}
        for row in result:
            if row["kind"] == "machine" and row["ref"] in qual_refs:
                row["op_type_ids"] = capabilities[row["entity_key"]]
            else:
                row["op_type_ids"] = []
        return result

    def batch_operation_rows(self, batch_ids: Sequence[str]) -> Dict[str, List[Dict[str, Any]]]:
        """Complete active batch routes for non-empty deduplicated ``batch_ids``, grouped by batch_id."""
        rows = self.fetchall(
            """SELECT bo.*,b.part_no,o.ref AS operation_ref
            FROM BatchOperations bo JOIN Batches b ON b.batch_id=bo.batch_id
            JOIN WorkbenchPlanSourceRefs o ON o.active=1 AND o.source_key=CAST(bo.id AS TEXT)
            WHERE bo.batch_id IN (SELECT value FROM json_each(?))
            ORDER BY bo.batch_id,bo.seq,bo.id""",
            (json.dumps(batch_ids),),
        )
        grouped: Dict[str, List[Dict[str, Any]]] = {batch_id: [] for batch_id in batch_ids}
        for row in rows:
            grouped[row["batch_id"]].append(row)
        return grouped

    def calibration_adoptions_mentioning(self, report_ref: str) -> List[Dict[str, Any]]:
        """evidence_json 里出现过该报工编号的定额采用记录（最多 10001 行）。"""
        return self.fetchall(
            """SELECT adoption_ref, template_operation_ref, evidence_json
        FROM WorkbenchCalibrationAdoptions WHERE instr(evidence_json,?)>0 ORDER BY adoption_ref LIMIT 10001""",
            (report_ref,),
        )
