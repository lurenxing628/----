"""In-memory read source over an admitted run archive, sharing ``ProductionFactsCapture``'s business views."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping

from .production_capture import FactsCaptureBase, table_rows


class ArchivedFactsCapture(FactsCaptureBase):
    """Read-only in-memory capture backed solely by an already-admitted production facts archive
    (``validate_production_archive``): a run's ``conditions_archive_json`` or a trial draft's admission facts. One
    archive is decoded by one instance, which every reader of it shares; ``archive`` keeps the stored rows."""

    def __init__(self, archive: Mapping[str, Any]):
        super().__init__()
        self.archive = archive

    @property
    def revisions(self) -> Dict[str, int]:
        return self.archive["revisions"]

    def _read_table(self, name: str) -> List[Dict[str, Any]]:
        return table_rows(self.archive, name)

    def holds(self, name: str) -> bool:
        """An admitted archive is held in memory whole."""
        return True
