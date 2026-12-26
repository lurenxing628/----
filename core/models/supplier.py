from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass
class Supplier:
    supplier_id: str
    name: str
    default_ext_us: int
    status: str
    remark: Optional[str] = None
    inactive_reason: Optional[str] = None
