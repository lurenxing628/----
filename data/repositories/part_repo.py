from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, cast

from core.models.part import Part

from .base_repo import BaseRepository
from .workbench_identity_repo import WorkbenchIdentityRepository

_PROCESS_READINESS_SQL = """
WITH part_flags AS (
    SELECT
        (p.route_confirmed_at IS NOT NULL) AS r_conf,
        (p.source_confirmed_at IS NOT NULL) AS s_conf,
        (p.hours_confirmed_at IS NOT NULL) AS h_conf
    FROM Parts p
)
SELECT
    COALESCE(SUM(CASE WHEN NOT r_conf THEN 1 ELSE 0 END), 0),
    COALESCE(SUM(CASE WHEN r_conf AND NOT s_conf THEN 1 ELSE 0 END), 0),
    COALESCE(SUM(CASE WHEN s_conf AND NOT h_conf THEN 1 ELSE 0 END), 0),
    COALESCE(SUM(r_conf), 0),
    COALESCE(SUM(s_conf), 0),
    COALESCE(SUM(h_conf), 0)
FROM part_flags
"""


class PartRepository(BaseRepository):
    """零件仓库（Parts）。"""

    def exists(self, part_no: str) -> bool:
        """检查指定图号是否已存在。"""
        return self.fetchone("SELECT 1 FROM Parts WHERE part_no = ?", (part_no,)) is not None

    def create(self, part: Part) -> str:
        self.execute(
            "INSERT INTO Parts (part_no, part_name, route_raw, route_parsed, remark) VALUES (?, ?, ?, ?, ?)",
            (part.part_no, part.part_name, part.route_raw, part.route_parsed, part.remark),
        )
        return cast(
            str,
            self.fetchvalue(
                "SELECT ref FROM WorkbenchEntityRefs WHERE kind='part' AND active=1 AND entity_key=?",
                (part.part_no,),
            ),
        )

    def create_many(self, parts: Sequence[Part]) -> Dict[str, str]:
        if not parts:
            return {}
        self.executemany(
            "INSERT INTO Parts (part_no, part_name, route_raw, route_parsed, remark) VALUES (?, ?, ?, ?, ?)",
            ((part.part_no, part.part_name, part.route_raw, part.route_parsed, part.remark) for part in parts),
        )
        identities = WorkbenchIdentityRepository(self.conn).active_map("part", [part.part_no for part in parts])
        return {part.part_no: identities[part.part_no].ref for part in parts}

    def update(self, part_no: str, updates: Dict[str, Any]) -> None:
        set_parts = [f"{k} = ?" for k in updates] + ["updated_at = CURRENT_TIMESTAMP"]
        params = [*updates.values(), part_no]
        sql = f"UPDATE Parts SET {', '.join(set_parts)} WHERE part_no = ?"
        self.execute(sql, tuple(params))
        if "part_name" in updates:
            self.execute(
                "UPDATE Batches SET part_name = ? WHERE part_no = ?",
                (updates["part_name"], part_no),
            )

    def delete(self, part_no: str) -> None:
        self.execute("DELETE FROM Parts WHERE part_no = ?", (part_no,))

    def write_confirmations(self, stamps_by_part: Mapping[str, Mapping[str, Optional[str]]]) -> None:
        """工艺结算器写零件确认章的原语：按零件号给出三枚章（键是列名）写后的值，一条语句写定每件零件的三枚章，
        表上“归属章依赖路线章、工时章依赖归属章”的 CHECK 只看写后的整行。"""
        if not stamps_by_part:
            return
        self.executemany(
            "UPDATE Parts SET route_confirmed_at=?, source_confirmed_at=?, hours_confirmed_at=? WHERE part_no=?",
            (
                (stamps["route_confirmed_at"], stamps["source_confirmed_at"], stamps["hours_confirmed_at"], part_no)
                for part_no, stamps in stamps_by_part.items()
            ),
        )

    def process_readiness_counts(self) -> Tuple[int, ...]:
        return tuple(self.execute(_PROCESS_READINESS_SQL).fetchone())
