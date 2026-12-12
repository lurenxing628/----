"""In-memory read source over an admitted run archive, sharing ``ProductionFactsCapture``'s business views."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping

from .production_capture import FactsCaptureBase, table_rows


class ArchivedFactsCapture(FactsCaptureBase):
    """Read-only in-memory capture backed solely by an already-admitted ``conditions_archive_json`` payload."""

    def __init__(self, archive: Mapping[str, Any]):
        super().__init__()
        self._archive = archive

    @property
    def revisions(self) -> Dict[str, int]:
        return self._archive["revisions"]

    def _read_table(self, name: str) -> List[Dict[str, Any]]:
        return table_rows(self._archive, name)
