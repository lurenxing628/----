"""Thin snapshot reader over structured ScheduleHistory and self-contained Schedule."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime
from functools import cached_property, partial
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple, Union, cast

from core.infrastructure.connection_guards import query_only
from core.models.content import read_stored_json
from core.models.schedule_plan_resolution import SchedulePlanResolution
from core.services.common.plan_catalog import PlanCatalog, PlanIdentityBindings
from core.services.common.plan_query import SchedulePlanQueryService
from core.services.workbench.facts.history_documents import (
    FrozenSegment,
    HistoryDocuments,
    group_frozen_segments,
)
from core.services.workbench.facts.source_revisions import PLAN_SOURCE_KEYS, read_source_revisions
from core.shared.local_datetime import LocalWindow, us_to_iso
from data.repositories.schedule_version_archive_repo import ScheduleVersionArchiveRepository
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository

from .calendar_context import SelectedPlanContext
from .occupancy import EMPTY_VERSION_OCCUPANCY, VersionOccupancy, build_version_occupancy
from .projection import is_paused_remainder_row


def overlaps_us(row: Dict[str, Any], bounds_us: Tuple[int, int]) -> bool:
    """计划行与半开时间窗 ``bounds_us`` 相交；点事件落在窗内才算。"""
    range_start_us, range_end_us = bounds_us
    if row["is_point_event"]:
        return range_start_us <= row["start_us"] < range_end_us
    return row["start_us"] < range_end_us and row["end_us"] > range_start_us


def paused_efforts(documents: Optional[HistoryDocuments]) -> Optional[Mapping[str, Mapping[str, Any]]]:
    """读快照外解码 ``PlanReadContext.paused_remainder_efforts`` 已取出原文的工时账（按工序永久编号，同一版本文档只
    解码、准入一次）；没有暂停余段行或这一版没有工时账时为 None。"""
    return None if documents is None else documents.operation_effort


class _HistoryColumns:
    """一个计划读作用域取出的计划头行文档单列原文（按版本与列名），读作用域（``PlanReadContext.read_scope``）无论怎样退出
    都封存：此后只读已取出的原文。
    按需读取的文档（``PlanReadContext.history_documents``）只持有它，不持有读作用域本身。"""

    def __init__(self, repo) -> None:
        self._repo = repo
        self._columns: Dict[Tuple[int, str], Optional[str]] = {}
        self.sealed = False

    def read(self, version: int, column: str) -> Optional[str]:
        key = (version, column)
        if key not in self._columns:
            if self.sealed:
                raise RuntimeError(
                    f"计划读快照已关闭，第 {version} 版的 {column} 没有在读快照内取出。"
                    "请在 WorkbenchPlanQueryService 对应读取步骤里用 materialize_history_documents 先取原文，"
                    "不要在投影阶段补查数据库。"
                )
            self._columns[key] = self._repo.get_history_document_column(version, column)
        return self._columns[key]


class PlanReadContext:
    def __init__(
        self,
        conn,
        logger=None,
        *,
        references=None,
        entities=None,
    ):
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
        self._history_columns = _HistoryColumns(self.repo)
        self._frozen_window_ops: Dict[Tuple[int, LocalWindow], FrozenSet[str]] = {}
        self.archive = ScheduleVersionArchiveRepository(conn, logger=logger)
        self._version_batches: Dict[int, Dict[str, Dict[str, Any]]] = {}
        self._version_frozen_segments: Dict[int, Dict[str, Tuple[FrozenSegment, ...]]] = {}
        self._version_relations: Dict[int, Dict[str, List[str]]] = {}

    @property
    def bindings(self) -> PlanIdentityBindings:
        return self.catalog.bindings

    @cached_property
    def state(self) -> Dict[str, int]:
        """计划明细读票的事实指纹：精确绑定计划明细实际读取的来源修订（``PLAN_SOURCE_KEYS``）。"""
        return read_source_revisions(self.conn, PLAN_SOURCE_KEYS)

    @contextmanager
    def read_scope(self):
        """这份上下文唯一的只读作用域：退出时（含异常退出）封存文档原文，此后文档只能读已取出的原文，再要查库的访问直接
        报错。"""
        try:
            with query_only(self.conn):
                yield self
        finally:
            self._history_columns.sealed = True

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
        return self.repo.get_history_row(version)

    def history_documents(self, version: int) -> HistoryDocuments:
        """已选中版本的 History 文档：同一读作用域每个版本一份，按需仅查所读单列，每份文档最多解码一次。"""
        if version not in self._history_documents:
            self._history_documents[version] = HistoryDocuments(
                partial(self._history_columns.read, version),
            )
        return self._history_documents[version]

    def materialize_history_documents(self, version: int, columns: Iterable[str]) -> HistoryDocuments:
        """读快照内先取出投影要解码的文档原文，解码留给读快照外的投影。"""
        for column in columns:
            self._history_columns.read(version, column)
        return self.history_documents(version)

    def version_batches(self, version: int) -> Dict[str, Dict[str, Any]]:
        """这一版自有的批次头（按版本内批次号）：回看已发布版本的交期、数量、图号与零件名只读它，不反查活表。"""
        if version not in self._version_batches:
            self._version_batches[version] = self.archive.list_batches(version)
        return self._version_batches[version]

    def version_frozen_segments(self, version: int) -> Dict[str, Tuple[FrozenSegment, ...]]:
        """这一版全量的冻结历史报工分段（``ScheduleFrozenSegments``），按工序永久编号缓存。"""
        if version not in self._version_frozen_segments:
            self._version_frozen_segments[version] = group_frozen_segments(
                self.archive.list_frozen_segments(version)
            )
        return self._version_frozen_segments[version]

    def version_relations(self, version: int) -> Dict[str, List[str]]:
        """这一版冻结的工艺前驱关系（``ScheduleVersionRelations``），同一读作用域按版本只解码一次。"""
        if version not in self._version_relations:
            self._version_relations[version] = read_stored_json(
                self.archive.get_version_relations_json(version), dict
            )
        return self._version_relations[version]

    @property
    def plan_query(self) -> SchedulePlanQueryService:
        return self.catalog.plan_query

    def cached_schedule_rows(self, version: int) -> Optional[List[Dict[str, Any]]]:
        """若这一版完整排程行已在本读作用域加载到内存，返回缓存列表；否则返回 None。"""
        return self._version_rows.get(version)

    def schedule_rows(self, version: int) -> List[Dict[str, Any]]:
        if version not in self._version_rows:
            self._version_rows[version] = self.repo.list_schedule_rows(version=version)
        return self._version_rows[version]

    def frozen_window_ops(self, version: int, window: Optional[LocalWindow]) -> FrozenSet[str]:
        """版本 ``version`` 中至少有一条冻结历史段与 ``window`` 相交的工序永久编号集合（走 ``ScheduleFrozenSegments`` 索引直查）。"""
        if window is None:
            return frozenset()
        key = (version, window)
        if key not in self._frozen_window_ops:
            start_us, end_us = window.bounds_us
            self._frozen_window_ops[key] = self.archive.frozen_segment_window_ops(version, start_us, end_us)
        return self._frozen_window_ops[key]

    def version_occupancy(self, version: int, rows: Sequence[Mapping[str, Any]]) -> VersionOccupancy:
        """一版正式计划的冻结历史实占段与资源身份：优先复用已加载的版本冻结分段，否则按目标行自制工序窄查 ``ScheduleFrozenSegments``。"""
        if version in self._version_frozen_segments:
            frozen_by_op = self._version_frozen_segments[version]
        else:
            internal_ops = [row["operation_ref"] for row in rows if row["source"] == "internal"]
            if not internal_ops:
                return EMPTY_VERSION_OCCUPANCY
            frozen_by_op = group_frozen_segments(
                self.archive.list_frozen_segments(version, operation_refs=internal_ops)
            )
        return build_version_occupancy(frozen_by_op, rows, self.identities_by_refs)

    def paused_remainder_efforts(
        self,
        version: int,
        rows: Sequence[Mapping[str, Any]],
    ) -> Optional[HistoryDocuments]:
        """仅当当前页/切片存在暂停余段行时在读快照内取出该版工时账原文，交出该版文档，由投影（``paused_efforts``）
        解码；普通计划完全不触碰 operation_effort_json，交出 None。"""
        if not any(is_paused_remainder_row(row) for row in rows):
            return None
        return self.materialize_history_documents(version, ("operation_effort_json",))

    def scoped_rows(self, entry, scope) -> List[Dict[str, Any]]:
        """The plan rows whose own span or frozen history segments overlap the scope's range, read once per
        read scope."""
        version = entry.version
        window = scope.window
        key = (version, window)
        if key not in self._scoped:
            if window is None:
                self._scoped[key] = self.schedule_rows(version)
            else:
                extra_ops = self.frozen_window_ops(version, window)
                if version in self._version_rows:
                    self._scoped[key] = [
                        row
                        for row in self._version_rows[version]
                        if overlaps_us(row, window.bounds_us) or row["operation_ref"] in extra_ops
                    ]
                else:
                    self._scoped[key] = self.repo.list_schedule_rows(
                        version=version, window=window, extra_operation_refs=extra_ops
                    )
        return self._scoped[key]

    def scoped_page_rows(
        self,
        entry,
        scope,
        *,
        from_key: Tuple[int, int],
        limit: int,
        extra_operation_refs: FrozenSet[str],
    ) -> List[Dict[str, Any]]:
        """窗口内从 ``from_key=(start_us, id)`` 索引游标起跳的单页宽行联查。"""
        return self.repo.list_schedule_rows(
            version=entry.version,
            window=scope.window,
            page=(from_key, limit),
            extra_operation_refs=extra_operation_refs,
        )

    def active_map(self, kind, keys):
        cache = self._entities.setdefault(kind, {})
        keys = list(dict.fromkeys(keys))
        missing = [key for key in keys if key not in cache]
        if missing:
            found = self.entities.active_map(kind, missing)
            cache.update((key, found.get(key)) for key in missing)
        return {key: cache[key] for key in keys if cache[key] is not None}

    def identities_by_refs(self, refs: Iterable[str]) -> Dict[str, Any]:
        """按永久编号批量读取实体身份（含已失效历史身份）并缓存，同一读快照只查一次。"""
        unique = list(dict.fromkeys(refs))
        missing = [ref for ref in unique if ref not in self._entity_by_ref]
        if missing:
            found = self.entities.map_by_refs(missing)
            for ref in missing:
                identity = found.get(ref)
                self._entity_by_ref[ref] = identity
                if identity is not None and identity.active:
                    self._entities.setdefault(identity.kind, {})[identity.entity_key] = identity
        return {ref: self._entity_by_ref[ref] for ref in unique if self._entity_by_ref[ref] is not None}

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
    def rows_span(
        rows: Sequence[Mapping[str, Any]],
        frozen_by_op: Mapping[str, Tuple[FrozenSegment, ...]],
    ) -> Optional[Dict[str, str]]:
        """全窗命中工序行与全窗冻结历史段的完整起止跨度，与分页切片彻底解耦。"""
        if not rows:
            return None
        min_start_us = rows[0]["start_us"]
        max_end_us = rows[0]["end_us"]
        min_frozen: Optional[datetime] = None
        max_frozen: Optional[datetime] = None
        for row in rows:
            if row["start_us"] < min_start_us:
                min_start_us = row["start_us"]
            if row["end_us"] > max_end_us:
                max_end_us = row["end_us"]
            if frozen_by_op and row["source"] == "internal":
                for seg in frozen_by_op.get(row["operation_ref"], ()):
                    if min_frozen is None or seg.start < min_frozen:
                        min_frozen = seg.start
                    if max_frozen is None or seg.end > max_frozen:
                        max_frozen = seg.end
        start_iso = us_to_iso(min_start_us)
        end_iso = us_to_iso(max_end_us)
        min_frozen_iso = None if min_frozen is None else min_frozen.isoformat()
        max_frozen_iso = None if max_frozen is None else max_frozen.isoformat()
        return {
            "start": min_frozen_iso if min_frozen_iso is not None and min_frozen_iso < start_iso else start_iso,
            "end": max_frozen_iso if max_frozen_iso is not None and max_frozen_iso > end_iso else end_iso,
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
