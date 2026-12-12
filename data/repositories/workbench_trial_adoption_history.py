"""Bounded SELECT-only adoption directory entry and scenario lineage reads; no schema or write decisions."""

from typing import Any, Dict, Optional, Tuple

from .schedule_plan_query_repo import official_adoption_entry


class TrialAdoptionHistoryRepository:
    def __init__(self, conn):
        self.conn = conn

    def adoption_entry(self, scenario_ref: str) -> Optional[Dict[str, Any]]:
        """Official trial-adoption entry joined directly to ScheduleHistory via plan_version FK and receipt commit time."""
        return official_adoption_entry(
            self.conn,
            source_kind="trial_adoption",
            ref_value=scenario_ref,
        )

    def scenario_lineage(self, scenario_ref: str) -> Optional[Tuple[Any, ...]]:
        """单条 SQL 定点读取采用记录来源要的方案归档片段，不把整份 ``snapshot_json`` 拉回 Python：归档正文的 UTF-8
        字节数、归档格式，``$.snapshot`` 下 ``base`` / ``base_identity`` / ``baseline`` 的 JSON 对象文本与
        ``derivation.from_name``；归档正文不是合法 JSON 时返回 None。方案由调用方已读到的标量头保证存在。"""
        row = self.conn.execute(
            "SELECT length(CAST(snapshot_json AS BLOB)), "
            "json_extract(snapshot_json, '$.format'), "
            "json_extract(snapshot_json, '$.snapshot.base'), "
            "json_extract(snapshot_json, '$.snapshot.base_identity'), "
            "json_extract(snapshot_json, '$.snapshot.baseline'), "
            "json_extract(snapshot_json, '$.snapshot.derivation.from_name') "
            "FROM WorkbenchTrialScenarios WHERE scenario_ref = ? AND json_valid(snapshot_json)",
            (scenario_ref,),
        ).fetchone()
        return None if row is None else tuple(row)
