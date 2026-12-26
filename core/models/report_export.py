"""Report download payload."""

from __future__ import annotations

from dataclasses import dataclass
from typing import BinaryIO


@dataclass
class ReportExport:
    filename: str
    content_type: str
    data: BinaryIO
    estimated_rows: int
