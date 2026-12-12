"""Server-owned source file facts; database-dependent proposals are rebuilt separately."""

import uuid
from dataclasses import dataclass, replace
from operator import itemgetter
from typing import Any, Callable


@dataclass(frozen=True)
class PreparedImportSource:
    _request: dict
    _rows: list
    _notices: list
    _row_number: Callable[[Any], int]

    @classmethod
    def build(cls, request, rows, notices, *, row_number: Callable[[Any], int] = itemgetter("row")):
        """Take ownership of the decoder's private rows and notices.

        ``row_number`` reads a retained row's original file line: decoded rows are dicts keyed ``"row"``;
        a table that retains its own row objects passes how to read theirs."""
        return cls({**request, "actual_source_ref": uuid.uuid4().hex}, rows, notices, row_number)

    def request(self):
        """The request this source was prepared for; each proposal gets its own copy to extend."""
        return dict(self._request)

    def parsed(self):
        # Each proposal owns its mutable row diagnostics; the retained file facts never change.
        return self._rows, self._notices

    def without_rows(self, numbers):
        """剔错重检用的新来源：去掉文件里这些原行号的行，留下的行原样保留、行号仍是文件里的原行号；
        请求（含这份文件的来源编号）与读文件时的提示不变。"""
        return replace(self, _rows=[item for item in self._rows if self._row_number(item) not in numbers])
