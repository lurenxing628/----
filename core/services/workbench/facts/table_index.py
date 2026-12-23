"""Whole-cell AND/OR filtering and distincts over the rows a table hands in, independent of SQL.

Facets count the rows of this index: resources and materials index their toolbar scope, process and calibration
tables index the rows that pass every other column's filter. The facet envelope is the same for all four tables.
"""

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_resource_table_query import MAX_FACET_KEYS
from core.shared.pagination import page_count


def _ordered(options):
    """Facet options in their column's display order; label, then key, break ties."""
    options.sort(key=lambda value: (value["order"], value["label"], value["key"]))
    return options


class ResourceTableIndex:
    def __init__(self, rows, cells):
        self.rows, self.cells = rows, cells

    def filter_keys(self, query):
        filters = [
            (column, condition["mode"], set(condition["values"])) for column, condition in query.column_filters.items()
        ]
        return [
            code
            for code in self.rows
            if all((self.cells[code][column].key in values) == (mode == "include") for column, mode, values in filters)
        ]

    def order_keys(self, keys, query):
        # Stable two-pass ordering retains business-code ASC for equal cell values in either direction.
        ordered = sorted(keys)
        ordered.sort(key=lambda code: self._order(code, query), reverse=query.direction == "desc")
        return ordered

    def matching_keys(self, query):
        return self.order_keys(self.filter_keys(query), query)

    def _order(self, code, query):
        return self.cells[code][query.sort].order

    def _options(self, column, search):
        """The column's distinct values whose label contains ``search``, with their row counts, not yet ordered."""
        options = {}
        for code in self.rows:
            cell = self.cells[code][column]
            if cell.key not in options:
                options[cell.key] = {"key": cell.key, "label": cell.label, "count": 0, "order": cell.order}
            options[cell.key]["count"] += 1
        needle = search.casefold()
        return [value for value in options.values() if needle in value["label"].casefold()]

    def facets(self, column, search, number, size):
        """``column``/``search``/``number``/``size`` were validated at the request boundary."""
        selected = _ordered(self._options(column, search))
        total = len(selected)
        pages = page_count(total, size)
        if number > pages:
            raise WorkbenchCommandRejected("snapshot_stale", "翻页位置已失效，请回到第 1 页重新查询。")
        values = [
            {key: row[key] for key in ("key", "label", "count")}
            for row in selected[(number - 1) * size : number * size]
        ]
        return {
            "column": column,
            "options": values,
            "row_count": len(self.rows),
            "page": {"number": number, "size": size, "total": total, "pages": pages},
        }

    def facet_selection(self, column, search):
        # 超上限在排序前就拒绝；没超时全选的值仍按筛选列表的顺序给出。
        options = self._options(column, search)
        if len(options) > MAX_FACET_KEYS:
            raise WorkbenchCommandRejected(
                "capacity_exceeded", "搜索命中的不同值超过50000个，请缩小范围后重试；未截断结果。", 413
            )
        keys = [row["key"] for row in _ordered(options)]
        return {"column": column, "keys": keys, "total": len(keys)}
