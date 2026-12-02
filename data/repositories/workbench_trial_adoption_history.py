"""Bounded SELECT-only adoption directory entry and scenario header reads; no schema or write decisions."""

from typing import Any, Dict, Optional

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

    def scenario_snapshot_json(self, scenario_ref):
        """Only the compact header archive JSON of an admitted scenario (no task rows, no save-time resources)."""
        row = self.conn.execute(
            "SELECT snapshot_json FROM WorkbenchTrialScenarios WHERE scenario_ref=?",
            (scenario_ref,),
        ).fetchone()
        return row[0]
