"""Capture ordered relation rows and their facts for one read snapshot."""

import json
from typing import Any, Dict, List, Tuple

from .base_repo import BaseRepository

_MACHINES_FROM = """
    FROM MachineOpTypes AS c
    CROSS JOIN Machines AS m ON m.machine_id=c.machine_id
    CROSS JOIN WorkbenchEntityRefs AS r
      ON r.kind='machine' AND r.entity_key=m.machine_id AND r.active=1
    WHERE c.op_type_id=:op_type
"""
_MACHINES_SELECT = """
    SELECT m.machine_id AS business_code,m.name,m.status,m.remark,m.category,r.ref
"""
_OPERATORS_CTE = """
    WITH selected AS (
        SELECT operator_id FROM OperatorSkill WHERE op_type_id=:op_type
        UNION
        SELECT a.operator_id FROM MachineOpTypes AS c
        CROSS JOIN OperatorMachine AS a ON a.machine_id=c.machine_id
        WHERE c.op_type_id=:op_type
    )
"""
_OPERATORS_COUNT_FROM = """
    FROM selected
    CROSS JOIN Operators AS o ON o.operator_id=selected.operator_id
    CROSS JOIN WorkbenchEntityRefs AS r
      ON r.kind='operator' AND r.entity_key=selected.operator_id AND r.active=1
"""
_OPERATORS_PAGE_FROM = (
    _OPERATORS_COUNT_FROM
    + """
    LEFT JOIN WorkbenchOperatorProfiles AS p ON p.operator_id=selected.operator_id
    LEFT JOIN OperatorSkill AS s ON s.operator_id=selected.operator_id AND s.op_type_id=:op_type
"""
)
_OPERATORS_SELECT = """
    SELECT selected.operator_id AS business_code,o.name,o.status,o.max_concurrent_machines,o.remark,
           p.skills_declared,p.inactive_reason,
           s.op_type_id AS skill_type,s.skill_level,s.is_primary AS skill_is_primary,
           r.ref
"""
_SUPPLIERS_BASE = """
    FROM WorkbenchSupplierOpTypes AS c
    CROSS JOIN Suppliers AS s ON s.supplier_id=c.supplier_id
    CROSS JOIN WorkbenchEntityRefs AS r
      ON r.kind='supplier' AND r.entity_key=c.supplier_id AND r.active=1
"""
_SUPPLIERS_COUNT_FROM = _SUPPLIERS_BASE + "    WHERE c.op_type_id=:op_type\n"
_SUPPLIERS_PAGE_FROM = (
    _SUPPLIERS_BASE
    + """    LEFT JOIN WorkbenchSupplierProfiles AS p ON p.supplier_id=c.supplier_id
    WHERE c.op_type_id=:op_type
"""
)
_SUPPLIERS_SELECT = """
    SELECT c.supplier_id AS business_code,s.name,s.status,s.remark,s.default_ext_us,
           p.inactive_reason,r.ref
"""
_RELATION_SQL = {
    "machines": (
        "",
        _MACHINES_FROM,
        _MACHINES_FROM,
        _MACHINES_SELECT,
        "AND (instr(lower(m.machine_id), lower(:query)) > 0 OR instr(lower(m.name), lower(:query)) > 0)",
        "m.machine_id",
    ),
    "operators": (
        _OPERATORS_CTE,
        _OPERATORS_COUNT_FROM,
        _OPERATORS_PAGE_FROM,
        _OPERATORS_SELECT,
        "WHERE (instr(lower(o.operator_id), lower(:query)) > 0 OR instr(lower(o.name), lower(:query)) > 0)",
        "selected.operator_id",
    ),
    "suppliers": (
        "",
        _SUPPLIERS_COUNT_FROM,
        _SUPPLIERS_PAGE_FROM,
        _SUPPLIERS_SELECT,
        "AND (instr(lower(s.supplier_id), lower(:query)) > 0 OR instr(lower(s.name), lower(:query)) > 0)",
        "c.supplier_id",
    ),
}
_OPERATOR_SKILLS = """SELECT s.operator_id,s.op_type_id FROM OperatorSkill AS s
    WHERE s.operator_id IN (SELECT value FROM json_each(?)) ORDER BY s.operator_id,s.op_type_id,s.id"""
_OPERATOR_AUTHORIZATIONS = """SELECT a.operator_id,m.status AS machine_status,
    EXISTS (SELECT 1 FROM MachineOpTypes AS c
            WHERE c.machine_id=a.machine_id AND c.op_type_id=?) AS supports_op_type
    FROM OperatorMachine AS a
    CROSS JOIN Machines AS m ON m.machine_id=a.machine_id
    WHERE a.operator_id IN (SELECT value FROM json_each(?))"""


class WorkbenchResourceRelationRepository(BaseRepository):
    def parent(self, ref: str):
        return self.fetchone(
            "SELECT r.ref, r.entity_key, r.revision, o.category "
            "FROM WorkbenchEntityRefs AS r "
            "CROSS JOIN OpTypes AS o ON o.op_type_id = r.entity_key "
            "WHERE r.ref = ? AND r.kind = 'op_type' AND r.active = 1",
            (ref,),
        )

    def page(
        self, code: str, relation: str, query: str = "", *, offset: int, limit: int
    ) -> Tuple[List[Dict[str, Any]], int]:
        cte, count_from, page_from, select_sql, search_clause, order_col = _RELATION_SQL[relation]
        params: Dict[str, Any] = {"op_type": code}
        extra_where = ""
        if query:
            extra_where = " " + search_clause
            params["query"] = query
        page_params = {**params, "limit": limit, "offset": offset}
        rows = self.fetchall(
            cte
            + select_sql.rstrip()
            + ", COUNT(*) OVER() AS _total\n"
            + page_from
            + extra_where
            + f" ORDER BY {order_col} ASC LIMIT :limit OFFSET :offset",
            page_params,
        )
        if rows:
            total = int(rows[0]["_total"])
            for row in rows:
                del row["_total"]
            return rows, total
        if offset == 0:
            return [], 0
        total = int(self.fetchvalue(cte + " SELECT COUNT(*) " + count_from + extra_where, params))
        return [], total

    def operator_facts(self, codes, op_type_id):
        """这一页人员的技能与设备授权（含是否支持 ``op_type_id``）；``codes`` 为非空列表。"""
        encoded = json.dumps(codes)
        return {
            "skills": self.fetchall(_OPERATOR_SKILLS, (encoded,)),
            "authorizations": self.fetchall(_OPERATOR_AUTHORIZATIONS, (op_type_id, encoded)),
        }
