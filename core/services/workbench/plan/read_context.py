"""Thin snapshot reader over structured ScheduleHistory and self-contained Schedule."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime
from functools import cached_property, partial
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union, cast

from core.infrastructure.connection_guards import query_only
from core.models.content import read_stored_json
from core.models.schedule_plan_resolution import SchedulePlanResolution
from core.services.common.plan_catalog import PlanCatalog, PlanIdentityBindings
from core.services.common.plan_query import SchedulePlanQueryService
from core.services.workbench.facts.history_documents import HistoryDocuments
from core.services.workbench.facts.source_revisions import PLAN_SOURCE_KEYS, read_source_revisions
from core.shared.local_datetime import LocalWindow, us_to_iso
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository

from .calendar_context import SelectedPlanContext


def overlaps_us(row: Dict[str, Any], bounds_us: Tuple[int, int]) -> bool:
    """计划行与半开时间窗 ``bounds_us`` 相交；点事件落在窗内才算。"""
    range_start_us, range_end_us = bounds_us
    if row["is_point_event"]:
        return range_start_us <= row["start_us"] < range_end_us
    return row["start_us"] < range_end_us and row["end_us"] > range_start_us


class PlanReadContext:
    def __init__(self, conn, logger=None, *, references=None, entities=None):
        self.catalog = PlanCatalog(conn, logger=logger, references=references)
        self.conn, self.logger = conn, logger
        self.references = self.catalog.references
        self.entities = entities if entities is not None else WorkbenchIdentityRepository(conn, logger=logger)
        self.repo = self.catalog.repo
        self._selected: Dict[str, Tuple[SchedulePlanResolution, Dict[str, Union[str, bool]]]] = {}
        self._selected_windows: Dict[str, LocalWindow] = {}
        self._version_rows: Dict[int, List[Dict[str, Any]]] = {}
        self._scoped: Dict[Tuple[int, Optional[LocalWindow]], List[Dict[str, Any]]] = {}
        self._entities: Dict[str, Dict[str, Any]] = {}
        self._entity_by_ref: Dict[str, Any] = {}
        self._calendar_selections: Dict[Tuple[str, Optional[LocalWindow]], SelectedPlanContext] = {}
        self._history_documents: Dict[int, HistoryDocuments] = {}
        self._gantt_graphs: Dict[int, Dict[str, Any]] = {}

    @property
    def bindings(self) -> PlanIdentityBindings:
        return self.catalog.bindings

    @cached_property
    def state(self) -> Dict[str, int]:
        """计划明细读票的事实指纹：精确绑定计划明细实际读取的来源修订（``PLAN_SOURCE_KEYS``）。"""
        return read_source_revisions(self.conn, PLAN_SOURCE_KEYS)

    @contextmanager
    def read_scope(self):
        with query_only(self.conn):
            yield self

    def _ensure_history_row(self, plan_ref: str) -> Dict[str, Any]:
        self.bindings.check_snapshot()
        cached_version = self.repo.cached_version_by_ref(plan_ref)
        if cached_version is not None:
            return cast(Dict[str, Any], self.repo.get_history_row(cached_version))
        row = self.references.fetch_plan_history_row(plan_ref)
        self.repo.cache_history_row(row)
        return row

    def resolve(self, plan_ref: str) -> int:
        return self._ensure_history_row(plan_ref)["version"]

    def resolve_plans(self, plan_refs: Iterable[str]) -> Dict[str, int]:
        return self.bindings.resolve_plans(plan_refs)

    def selected(self, plan_ref) -> Tuple[SchedulePlanResolution, Dict[str, Union[str, bool]]]:
        """可查看的已选计划目录项与它的公开时间跨度；同一读作用域每个计划只投影一次。"""
        if plan_ref not in self._selected:
            history = self._ensure_history_row(plan_ref)
            entry = self.plan_query.resolve_existing_plan(history)
            span = entry.time_span
            public_span: Dict[str, Union[str, bool]] = {
                "start": span["start_time"],
                "end": span["end_time"],
            }
            if span["end_includes_point"]:
                public_span["end_inclusive"] = True
            self._selected[plan_ref] = (entry, public_span)
        return self._selected[plan_ref]

    def selected_window(self, plan_ref) -> LocalWindow:
        """已选计划的完整时间跨度；仅在需要 ``LocalWindow`` 时按需解析并缓存。"""
        if plan_ref not in self._selected_windows:
            entry, _ = self.selected(plan_ref)
            span = entry.time_span
            self._selected_windows[plan_ref] = LocalWindow(
                datetime.fromisoformat(span["start_time"]),
                datetime.fromisoformat(span["end_time"]),
                end_inclusive=span["end_includes_point"],
            )
        return self._selected_windows[plan_ref]

    def selected_window_days(self, plan_ref) -> Tuple[date, date]:
        window = self.selected_window(plan_ref)
        return window.start.date(), window.last_date

    def history(self, version: int) -> Optional[Dict[str, Any]]:
        """这一版的计划头行；仓储按版本缓存，同一读作用域每个版本只查一次。"""
        return self.repo.get_history_row(int(version))

    def history_documents(self, version: int) -> HistoryDocuments:
        """已选中版本的 History 文档：同一读作用域每个版本一份，按需仅查所读单列，每份文档最多解码一次。"""
        normalized = int(version)
        if normalized not in self._history_documents:
            self._history_documents[normalized] = HistoryDocuments.lazy(
                partial(self.repo.get_history_document_column, normalized)
            )
        return self._history_documents[normalized]

    @property
    def plan_query(self) -> SchedulePlanQueryService:
        return self.catalog.plan_query

    def gantt_graph(self, version: int) -> Dict[str, Any]:
        """工序图不在计划头行里（体积大，单独读），同样按版本解码一次。"""
        normalized = int(version)
        if normalized not in self._gantt_graphs:
            self._gantt_graphs[normalized] = read_stored_json(self.repo.get_gantt_graph_json(normalized), dict)
        return self._gantt_graphs[normalized]

    def schedule_rows(self, version: int) -> List[Dict[str, Any]]:
        normalized = int(version)
        if normalized not in self._version_rows:
            self._version_rows[normalized] = self.repo.list_schedule_rows(version=normalized)
        return self._version_rows[normalized]

    def cached_schedule_rows(self, version: int) -> Optional[List[Dict[str, Any]]]:
        """若本读作用域已整版读出该版本排程行则直接复用，否则返回 None。"""
        return self._version_rows.get(int(version))

    def scoped_rows(self, entry, scope) -> List[Dict[str, Any]]:
        """The plan rows overlapping the scope's range, read once per read scope: pushed into SQL, or filtered
        with the same overlap when the whole version is already in memory."""
        version = entry.version
        window = scope.window
        key = (version, window)
        if key not in self._scoped:
            if window is None:
                self._scoped[key] = self.schedule_rows(version)
            elif version in self._version_rows:
                self._scoped[key] = [row for row in self._version_rows[version] if overlaps_us(row, window.bounds_us)]
            else:
                self._scoped[key] = self.repo.list_schedule_rows(version=version, window=window)
        return self._scoped[key]

    def scoped_window_seed_rows(self, entry, scope) -> List[Dict[str, Any]]:
        """窗口内用于计数、起止跨度、续页游标与整窗执行种子扫描的窄行。"""
        return self.repo.list_schedule_window_seed_rows(
            version=entry.version, window=scope.window
        )

    def scoped_page_rows(
        self, entry, scope, *, from_key: Tuple[int, int], limit: int
    ) -> List[Dict[str, Any]]:
        """窗口内从 ``from_key=(start_us, id)`` 索引游标起跳的单页宽行联查。"""
        return self.repo.list_schedule_rows(
            version=entry.version,
            window=scope.window,
            page=(from_key, limit),
        )

    def active_map(self, kind, keys):
        cache = self._entities.setdefault(kind, {})
        keys = list(dict.fromkeys(keys))
        missing = [key for key in keys if key not in cache]
        if missing:
            found = self.entities.active_map(kind, missing)
            cache.update((key, found.get(key)) for key in missing)
        return {key: cache[key] for key in keys if cache[key] is not None}

    def entity_by_ref(self, ref: str):
        """The identity a permanent ref names, in any state, or None; an active one also answers ``active_map``
        for its business key, which has at most one active identity."""
        if ref not in self._entity_by_ref:
            identity = self.entities.get(ref)
            self._entity_by_ref[ref] = identity
            if identity is not None and identity.active:
                self._entities.setdefault(identity.kind, {})[identity.entity_key] = identity
        return self._entity_by_ref[ref]

    def resource_identities(self, rows):
        return {
            kind: self.active_map(kind, (row[kind + "_id"] for row in rows if row[kind + "_id"] is not None))
            for kind in ("machine", "operator")
        }

    @staticmethod
    def rows_span(rows) -> Optional[Dict[str, str]]:
        if not rows:
            return None
        return {
            "start": us_to_iso(min(row["start_us"] for row in rows)),
            "end": us_to_iso(max(row["end_us"] for row in rows)),
        }

    def calendar_selection(self, entry, scope) -> SelectedPlanContext:
        """日历与占用投影的所选范围：请求给了时间窗就用它，否则按需取 ``selected_window`` 的计划完整跨度。"""
        key = (scope.plan_ref, scope.window)
        if key not in self._calendar_selections:
            _, plan_span = self.selected(scope.plan_ref)
            window = self.selected_window(scope.plan_ref) if scope.window is None else scope.window
            self._calendar_selections[key] = SelectedPlanContext(
                self.scoped_rows(entry, scope),
                window,
                scope.time_scope(plan_span),
            )
        return self._calendar_selections[key]
