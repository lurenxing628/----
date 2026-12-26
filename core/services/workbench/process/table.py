"""Pure table calculations over one caller-owned projected process snapshot."""

from typing import Dict

from core.models.workbench_process_table_query import PROCESS_STAGES
from core.services.workbench.facts.table_cells import TableCell, count_cell, text_cell
from core.services.workbench.facts.table_index import ResourceTableIndex
from core.shared.pagination import page_count

_STAGE_LABELS: Dict[str, str] = dict(zip(PROCESS_STAGES, ("待完善路线", "待定归属", "待填工时", "已就绪")))


def _stage_cell(stage: str) -> TableCell:
    cell = text_cell(_STAGE_LABELS[stage])
    return TableCell(cell.key, cell.label, (1, PROCESS_STAGES.index(stage)))


def process_table_cells(entity):
    return {
        "business_code": text_cell(entity["business_code"]),
        "label": text_cell(entity["label"]),
        "operation_count": count_cell(entity["relationships"]["operation_count"]),
        "stage": _stage_cell(entity["workflow"]["stage"]),
    }


def _identity_cells(row, *, include_op_count: bool):
    cells = {
        "business_code": text_cell(row["part_no"]),
        "label": text_cell(row["part_name"]),
        "stage": _stage_cell(PROCESS_STAGES[row["stage_idx"]]),
    }
    if include_op_count:
        cells["operation_count"] = count_cell(row["op_count"])
    return cells


def _matching_refs(rows, cells, query, *, exclude_column=None):
    filters = [
        (column, rule["mode"], set(rule["values"]))
        for column, rule in query.column_filters.items()
        if column != exclude_column
    ]
    if not filters:
        return list(rows)
    return [
        ref
        for ref in rows
        if all((cells[ref][column].key in values) == (mode == "include") for column, mode, values in filters)
    ]


def _sort_refs(refs, cells, ordering):
    refs.sort(key=lambda ref: (cells[ref]["business_code"].order, ref))
    # Stable passes from lowest to highest priority preserve the ASC tie break.
    for item in reversed(ordering):
        column = item["field"]
        refs.sort(key=lambda ref: cells[ref][column].order, reverse=item["direction"] == "desc")
    return refs


def filter_part_identities(rows, query, *, include_op_count: bool, ordered: bool):
    """Filter (and optionally sort) lightweight part identity rows using the same cell semantics as ``ProcessTable``."""
    by_ref = {row["ref"]: row for row in rows}
    cells = {row["ref"]: _identity_cells(row, include_op_count=include_op_count) for row in rows}
    refs = _matching_refs(by_ref, cells, query)
    if ordered:
        _sort_refs(refs, cells, query.ordering())
    return [by_ref[ref] for ref in refs]


def business_code_facet_index(codes) -> ResourceTableIndex:
    rows = {code: code for code in codes}
    cells = {code: {"business_code": text_cell(code)} for code in codes}
    return ResourceTableIndex(rows, cells)


class ProcessTable:
    """No repository or connection: pass all ``project_part_counts`` entities from one snapshot.

    Rebuild after a facts/workflow snapshot changes; do not mutate the input while
    using this table. matching_rows is the complete, ordered export selection.
    """

    def __init__(self, entities):
        self.rows, self.cells = {}, {}
        for entity in entities:
            ref = entity["ref"]
            self.rows[ref] = entity
            self.cells[ref] = process_table_cells(entity)

    def matching_rows(self, query):
        """Filter and sort the entire snapshot; query.number/size do not limit it."""
        refs = _sort_refs(_matching_refs(self.rows, self.cells, query), self.cells, query.ordering())
        return [self.rows[ref] for ref in refs]

    def page(self, query):
        rows = self.matching_rows(query)
        counts: Dict[str, int] = dict.fromkeys(PROCESS_STAGES, 0)
        for row in rows:
            counts[row["workflow"]["stage"]] += 1
        counts["total"] = len(rows)
        start = (query.number - 1) * query.size
        return {
            "entities": rows[start : start + query.size],
            "page": {
                "number": query.number,
                "size": query.size,
                "total": len(rows),
                "pages": page_count(len(rows), query.size),
                "sort": query.ordering(),
            },
            "metrics": {"scope": "filtered", "counts": counts},
        }

    def facet_index(self, query, column):
        """Facets of a column count the rows passing every other column's filter (process_facet_scope binds that scope)."""
        refs = _matching_refs(self.rows, self.cells, query, exclude_column=column)
        return ResourceTableIndex({ref: self.rows[ref] for ref in refs}, self.cells)
