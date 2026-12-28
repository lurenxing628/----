"""Server-owned one-time decoded report rows and pre-parsed timestamps."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Sequence, Tuple


@dataclass(frozen=True)
class PreparedFieldReportSource:
    _rows: Tuple[Dict[str, Any], ...]
    _parsed_times: Dict[str, datetime]

    @classmethod
    def build(
        cls,
        rows: Sequence[Dict[str, Any]],
        parsed_times: Dict[str, datetime],
    ) -> "PreparedFieldReportSource":
        """Take ownership of the rows and parsed timestamps the decoder has just built for this file."""
        return cls(tuple(rows), parsed_times)

    def parsed(self):
        # Business matching owns its mutable diagnostics; retained source rows stay untouched.
        return [{"row": r["row"], "values": r["values"], "errors": list(r["errors"])} for r in self._rows]

    def parsed_times(self) -> Dict[str, datetime]:
        return dict(self._parsed_times)
