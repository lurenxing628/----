"""Pure table calculations over one caller-owned projected process snapshot."""

from typing import Dict

from core.models.workbench_process_query import PROCESS_STAGES
from core.services.workbench.facts.table_cells import TableCell, count_cell, text_cell
from core.services.workbench.facts.table_index import ResourceTableIndex
from core.shared.pagination import page_count

_STAGE_LABELS = dict(zip(PROCESS_STAGES, ("待完善路线", "待定归属", "待填工时", "已就绪")))


def process_table_cells(entity):
    workflow = entity["workflow"]
    stage = workflow["stage"]
    cell = text_cell(_STAGE_LABELS[stage])
    return {"business_code": text_cell(entity["business_code"]), "label": text_cell(entity["label"]),
            "operation_count": count_cell(entity["relationships"]["operation_count"]),
            "stage": TableCell(cell.key, cell.label, (1, PROCESS_STAGES.index(stage)))}


def business_code_facet_index(codes) -> ResourceTableIndex:
    rows = {code: code for code in codes}
    cells = {code: {"business_code": text_cell(code)} for code in codes}
    return ResourceTableIndex(rows, cells)


class ProcessTable:
    """No repository or connection: pass all project_part entities from one snapshot.

    Rebuild after a facts/workflow snapshot changes; do not mutate the input while
    using this table. matching_rows is the complete, ordered export selection.
    """

    def __init__(self, entities):
        self.rows, self.cells = {}, {}
        for entity in entities:
            ref = entity["ref"]
            self.rows[ref] = entity
            self.cells[ref] = process_table_cells(entity)

    def _matching_refs(self, query, exclude_column=None):
        filters = [(column, rule["mode"], set(rule["values"])) for column, rule in query.column_filters.items()
                   if column != exclude_column]
        return [ref for ref in self.rows
                if all((self.cells[ref][column].key in values) == (mode == "include")
                       for column, mode, values in filters)]

    def matching_rows(self, query):
        """Filter and sort the entire snapshot; query.number/size do not limit it."""
        refs = self._matching_refs(query)
        refs.sort(key=lambda ref: (self.cells[ref]["business_code"].order, ref))
        # Stable passes from lowest to highest priority preserve the ASC tie break.
        for item in reversed(query.ordering()):
            column = item["field"]
            refs.sort(key=lambda ref: self.cells[ref][column].order, reverse=item["direction"] == "desc")
        return [self.rows[ref] for ref in refs]

    def page(self, query):
        rows = self.matching_rows(query)
        counts: Dict[str, int] = dict.fromkeys(PROCESS_STAGES, 0)
        for row in rows:
            counts[row["workflow"]["stage"]] += 1
        counts["total"] = len(rows)
        start = (query.number - 1) * query.size
        return {"entities": rows[start:start + query.size], "page": {
            "number": query.number, "size": query.size, "total": len(rows),
            "pages": page_count(len(rows), query.size), "sort": query.ordering()},
            "metrics": {"scope": "filtered", "counts": counts}}

    def facet_index(self, query, column):
        """Facets of a column count the rows passing every other column's filter (process_facet_scope binds that scope)."""
        refs = self._matching_refs(query, exclude_column=column)
        return ResourceTableIndex({ref: self.rows[ref] for ref in refs}, self.cells)
