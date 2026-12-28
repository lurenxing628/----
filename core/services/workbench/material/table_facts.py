"""Material cells reuse the same canonical cell and index logic as resources."""

from dataclasses import dataclass
from typing import Any, Dict

from core.services.workbench.facts.table_columns import index_columns
from core.services.workbench.facts.table_index import ResourceTableIndex


@dataclass(frozen=True)
class MaterialRow:
    """A stored Materials row joined with its active identity; stock_qty is constrained by table CHECK."""

    raw: Dict[str, Any]
    ref: str
    stock: Any


def material_row(raw):
    """Wrap a read Materials row joined with its active identity."""
    return MaterialRow(raw, raw["ref"], raw["stock_qty"])


def material_table_index(rows):
    """Index toolbar rows that already passed ``material_row``; each record is that ``MaterialRow``."""
    columns = index_columns("material")
    records, cells = {}, {}
    for row in rows:
        code = row.raw["material_id"]
        records[code] = row
        cells[code] = {column.name: column.cell(row) for column in columns}
    return ResourceTableIndex(records, cells)
