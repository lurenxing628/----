from __future__ import annotations

from typing import Any, Dict, Tuple, cast

from core.models.part import Part

from .base_repo import BaseRepository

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
            "INSERT INTO Parts (part_no, part_name, route_raw, route_parsed, remark) "
            "VALUES (?, ?, ?, ?, ?)",
            (part.part_no, part.part_name, part.route_raw, part.route_parsed, part.remark),
        )
        return cast(
            str,
            self.fetchvalue(
                "SELECT ref FROM WorkbenchEntityRefs WHERE kind='part' AND active=1 AND entity_key=?",
                (part.part_no,),
            ),
        )

    def update(self, part_no: str, updates: Dict[str, Any]) -> None:
        set_parts = [f"{k} = ?" for k in updates] + ["updated_at = CURRENT_TIMESTAMP"]
        params = [*updates.values(), part_no]
        sql = f"UPDATE Parts SET {', '.join(set_parts)} WHERE part_no = ?"
        self.execute(sql, tuple(params))

    def delete(self, part_no: str) -> None:
        self.execute("DELETE FROM Parts WHERE part_no = ?", (part_no,))

    def set_stage_confirmed_at(self, part_no: str, stage: str, stamp: str) -> None:
        if stage == "route":
            self.execute("UPDATE Parts SET route_confirmed_at=? WHERE part_no=?", (stamp, part_no))
        elif stage == "source":
            self.execute("UPDATE Parts SET source_confirmed_at=? WHERE part_no=?", (stamp, part_no))
        elif stage == "hours":
            self.execute("UPDATE Parts SET hours_confirmed_at=? WHERE part_no=?", (stamp, part_no))
        else:
            raise ValueError(f"Unsupported stage: {stage}")

    def reset_confirmations_from(self, part_no: str, stage: str) -> None:
        if stage == "route":
            self.execute(
                """UPDATE Parts
                   SET route_confirmed_at=NULL, source_confirmed_at=NULL, hours_confirmed_at=NULL
                   WHERE part_no=?
                     AND (route_confirmed_at IS NOT NULL
                          OR source_confirmed_at IS NOT NULL
                          OR hours_confirmed_at IS NOT NULL)""",
                (part_no,),
            )
        elif stage == "source":
            self.execute(
                """UPDATE Parts
                   SET source_confirmed_at=NULL, hours_confirmed_at=NULL
                   WHERE part_no=? AND (source_confirmed_at IS NOT NULL OR hours_confirmed_at IS NOT NULL)""",
                (part_no,),
            )
        elif stage == "hours":
            self.execute(
                "UPDATE Parts SET hours_confirmed_at=NULL WHERE part_no=? AND hours_confirmed_at IS NOT NULL",
                (part_no,),
            )
        else:
            raise ValueError(f"Unsupported stage: {stage}")

    def process_readiness_counts(self) -> Tuple[int, ...]:
        return tuple(self.execute(_PROCESS_READINESS_SQL).fetchone())
