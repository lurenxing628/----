"""Two-stage SQL pagination, bounded selection/facets and single-batch detail."""

from collections import defaultdict
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Set, Tuple

from core.models.enums import BATCH_PRIORITY_RANKS, BATCH_STATUS_RANKS, READY_STATUS_RANKS
from core.models.target_quantity import target_quantity
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_BATCHES
from core.services.material.stage_availability import MaterialReadiness
from core.services.workbench.facts.source_revisions import BATCH_SOURCE_KEYS, read_source_revisions
from core.shared.pagination import page_count

from .facts import BatchFacts, read_transaction, unsplit_facts
from .projection import (
    BatchExportProjection,
    BatchOperationInspector,
    BatchProjection,
    batch_action_policy,
    batch_choices,
    batch_detail_action_policy,
)
from .resource_choices import OperationChoiceResources, operation_choices, operator_machine_links
from .scope import BatchFactScope, facts_fingerprint
from .template_validation import template_status

#: 优先级、齐套、状态按业务先后排，与 SQL 排序（workbench_batch_list_repo）用同一份序号；其余列按原值排。
_BUSINESS_RANKS = {"priority": BATCH_PRIORITY_RANKS, "ready_status": READY_STATUS_RANKS, "status": BATCH_STATUS_RANKS}


def _business_order(field: str, value: Any) -> Any:
    ranks = _BUSINESS_RANKS.get(field)
    return value if ranks is None or value is None else ranks[value]


def _candidate_cell(row: Mapping[str, Any], key: str) -> Any:
    if key == "business_code":
        return row["batch_id"]
    if key == "plan_code":
        return row["plan_code"]
    if key == "part_no":
        return row["part_no"]
    if key == "quantity":
        return row["quantity"]
    if key == "due_date":
        return row["norm_due"]
    if key == "priority":
        return row["priority"]
    if key == "ready_status":
        return row["display_ready_status"]
    return row["derived_status"]


def _filters_by_readiness(query: Mapping[str, Any]) -> bool:
    return bool(query["ready_status"] or query["focus"] == "unready" or "ready_status" in query["column_filters"])


def _list_needs_readiness(query: Mapping[str, Any]) -> bool:
    return bool(_filters_by_readiness(query) or query["sort"] == "ready_status")


def _facet_needs_readiness(query: Mapping[str, Any], field: str) -> bool:
    return bool(_filters_by_readiness(query) or field == "ready_status")


def _attach_candidate_readiness(
    repo,
    candidates: List[Dict[str, Any]],
    material_day: str,
    *,
    retain_stage2: bool,
) -> Tuple[Optional[Dict[str, Any]], Optional[MaterialReadiness]]:
    """给候选批次统一用轻量 ``batch_status`` 挂上有效齐套 ``display_ready_status``；分页二阶段才保留齐套两表与 ``MaterialReadiness`` 供当页切片诊断复用。"""
    tables = repo.material_readiness_tables(
        [row["batch_id"] for row in candidates if row["has_materials"]],
        ordered=retain_stage2,
    )
    availability = MaterialReadiness.from_tables(tables)
    for row in candidates:
        row["display_ready_status"] = (
            availability.batch_status(row, material_day) if row["has_materials"] else row["ready_status"]
        )
    return (tables, availability) if retain_stage2 else (None, None)


def _filter_by_readiness(query: Mapping[str, Any], candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    ready_filter = query["ready_status"]
    unready_only = query["focus"] == "unready"
    col_values = query["column_filters"].get("ready_status")
    result = []
    for row in candidates:
        state = row["display_ready_status"]
        if ready_filter and state != ready_filter:
            continue
        if unready_only and state == "yes":
            continue
        if col_values is not None and state not in col_values:
            continue
        result.append(row)
    return result


def _operation_has_execution_gap(op: Mapping[str, Any], quantity: int) -> bool:
    """台账读模型上的工序缺口，与台账投影的 ``data_gaps`` 逐项对应：有报工但必填项没填齐、累计完工超过目标数量。
    目标数量缺失与来源非法分别由 Batches 数量与 BatchOperations 来源的 CHECK 排除；工序的有效身份由插入触发器维护，
    读模型按身份连接，与详情一样不把身份当缺口。报了一部分、还在加工的工序不是缺口。"""
    _, target = target_quantity(op["piece_id"], quantity)
    return (op["rep_cnt"] > 0 and op["records_complete"] != 1) or op["known_qty"] > target


class _GapEvaluation(NamedTuple):
    """列表“工序缺项”筛选已读出的 ``gap_check_tables``、已建好的检查器及已算工序的记录问题。"""

    tables: Dict[str, Any]
    inspector: BatchOperationInspector
    record_issues: Dict[int, List[Dict[str, str]]]


def _batches_with_gaps(
    repo, candidates: List[Dict[str, Any]], *, retain_stage2: bool
) -> Tuple[Set[str], Optional[_GapEvaluation]]:
    """有工序缺项的批次：工序的判定与批次详情的待补齐工序同一规则；还没生成工序的批次也算缺项。
    分页二阶段（``retain_stage2=True``）连同判定读出的 ``gap_check_tables``、检查器与已判工序的记录问题一起交回。"""
    matched = {row["batch_id"] for row in candidates if row["op_cnt"] == 0}
    non_empty = [row for row in candidates if row["op_cnt"] > 0]
    if not non_empty:
        return matched, None
    gap_tables = repo.gap_check_tables([row["batch_id"] for row in non_empty])
    inspector = BatchOperationInspector(gap_tables, {row["batch_id"]: row["part_no"] for row in non_empty})
    ops_by_batch: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for op in gap_tables["BatchOperations"]:
        ops_by_batch[op["batch_id"]].append(op)
    record_issues: Optional[Dict[int, List[Dict[str, str]]]] = {} if retain_stage2 else None
    for cand in non_empty:
        for op in ops_by_batch[cand["batch_id"]]:
            op_issues = inspector.operation_record_issues(cand, op)
            if record_issues is not None:
                record_issues[op["id"]] = op_issues
            if op_issues or _operation_has_execution_gap(op, cand["quantity"]):
                matched.add(cand["batch_id"])
                break
    return matched, (_GapEvaluation(gap_tables, inspector, record_issues) if record_issues is not None else None)


class _Candidates(NamedTuple):
    """范围内的候选批次，连同判定它们时读出的工序、齐套事实与已建齐套实例：同一读事务里的分页闭包直接复用，不再重读重算。"""

    rows: List[Dict[str, Any]]
    #: 判有效齐套读出的 ``material_readiness_tables``，覆盖候选里挂着物料需求的批次；不判齐套为 ``None``。
    readiness: Optional[Dict[str, Any]]
    #: 判有效齐套建好的 ``MaterialReadiness``（供分页切片后的当页批次构造齐套诊断）；不判齐套为 ``None``。
    availability: Optional[MaterialReadiness]
    #: focus=gaps 判工序缺项读出的 ``gap_check_tables``、检查器与记录问题；没读为 ``None``。
    gaps: Optional[_GapEvaluation]


def _sort_candidates(candidates: List[Dict[str, Any]], query: Mapping[str, Any]) -> None:
    if len(candidates) <= 1:
        return
    sort_field = query["sort"]
    candidates.sort(key=lambda row: row["batch_id"])
    if sort_field == "business_code" and query["direction"] == "asc":
        return

    def order(row):
        value = _candidate_cell(row, sort_field)
        return value is None, _business_order(sort_field, value)

    # Stable sort on top of batch_id ASC preserves batch_id ASC ties in either direction.
    candidates.sort(key=order, reverse=query["direction"] == "desc")


def _selection_limit_exceeded() -> WorkbenchCommandRejected:
    return WorkbenchCommandRejected("invalid_input", f"当前范围超过 {MAX_WINDOW_BATCHES} 批，请缩小范围后再选择。", 422)


def _export_limit_exceeded(total: int, max_rows: int) -> WorkbenchCommandRejected:
    return WorkbenchCommandRejected(
        "invalid_input",
        f"当前筛选有 {total} 批，一次最多导出 {max_rows} 批，没有开始下载。请缩小筛选范围后再点「下载批次清单」。",
        422,
    )


def _evaluate_candidates(
    facts_service: BatchFacts,
    query: Mapping[str, Any],
    *,
    material_day: str,
    need_readiness: bool,
    need_derived: bool,
    ordered: bool,
    retain_stage2: bool,
) -> _Candidates:
    candidates = facts_service.listing.query_candidates_stage1(query, need_derived=need_derived)
    if not candidates:
        return _Candidates([], None, None, None)
    readiness = None
    availability = None
    if need_readiness:
        readiness, availability = _attach_candidate_readiness(
            facts_service.listing, candidates, material_day, retain_stage2=retain_stage2
        )
        candidates = _filter_by_readiness(query, candidates)
    gaps = None
    if query["focus"] == "gaps" and candidates:
        gap_ids, gaps = _batches_with_gaps(facts_service.listing, candidates, retain_stage2=retain_stage2)
        candidates = [row for row in candidates if row["batch_id"] in gap_ids]
    if ordered:
        _sort_candidates(candidates, query)
    return _Candidates(candidates, readiness, availability, gaps)


class WorkbenchBatchQueryService:
    def __init__(self, conn, logger=None, *, as_of: datetime):
        """``as_of`` is the request's read time: its date is the material day, and the route binds snapshots at it."""
        self.as_of = as_of
        self.facts = BatchFacts(conn, logger, material_day=as_of.date().isoformat())

    def _begin_query_snapshot(self, bind: Optional[Callable[[str], Any]]) -> Tuple[Dict[str, Any], str, str]:
        day = self.facts.material_day
        revisions = read_source_revisions(self.facts.conn, BATCH_SOURCE_KEYS)
        fingerprint = facts_fingerprint(revisions, day)
        if bind is not None:
            bind(fingerprint)
        return revisions, day, fingerprint

    def _assemble_page_entities(
        self,
        closure_facts: Dict[str, Any],
        page_refs: Tuple[str, ...],
        *,
        readiness_states: Optional[Mapping[str, Tuple[Optional[str], List[Dict[str, Any]]]]] = None,
        gaps: Optional[_GapEvaluation] = None,
    ) -> List[Dict[str, Any]]:
        """这一页（非空）各批的摘要与动作能力。"""
        projection = BatchProjection(
            closure_facts,
            inspector=None if gaps is None else gaps.inspector,
            record_issues=None if gaps is None else gaps.record_issues,
        )
        by_ref = {projection.ref("batch", row["batch_id"]): row for row in closure_facts["Batches"]}
        entities = []
        for ref in page_refs:
            row = by_ref[ref]
            entity = projection.summary(
                row, readiness=None if readiness_states is None else readiness_states[row["batch_id"]]
            )
            entity["write_context"] = batch_action_policy(projection.relations[row["batch_id"]])
            entities.append(entity)
        return entities

    def read_page(
        self, query: Mapping[str, Any], *, bind: Optional[Callable[[str], Any]] = None
    ) -> Tuple[Dict[str, Any], str]:
        with read_transaction(self.facts.conn):
            revisions, day, fingerprint = self._begin_query_snapshot(bind)
            need_readiness = _list_needs_readiness(query)
            if not need_readiness and query["focus"] != "gaps":
                stage1 = self.facts.listing.query_page_stage1(query)
                total, completed, page_refs = stage1["total"], stage1["completed"], tuple(stage1["page_refs"])
                readiness = readiness_states = gaps = None
            else:
                rows, readiness, availability, gaps = _evaluate_candidates(
                    self.facts,
                    query,
                    material_day=day,
                    need_readiness=need_readiness,
                    need_derived=True,
                    ordered=True,
                    retain_stage2=True,
                )
                total = len(rows)
                completed = sum(row["derived_status"] == "completed" for row in rows)
                start = (query["page"] - 1) * query["size"]
                page_candidates = rows[start : start + query["size"]]
                page_refs = tuple(row["batch_ref"] for row in page_candidates)
                readiness_states = (
                    {
                        row["batch_id"]: (
                            availability.readiness_state(row, day)
                            if row["has_materials"]
                            else (row["ready_status"], [])
                        )
                        for row in page_candidates
                    }
                    if availability is not None
                    else None
                )
            # 空页没有要展开的批次，不读第二阶段闭包（也就不读没人用的当前计划版本）。
            raw_closure = (
                None
                if not page_refs
                else self.facts.capture_closure(
                    page_refs,
                    revisions=revisions,
                    readiness=readiness,
                    inspected=None if gaps is None else gaps.tables,
                )
            )
        entities = (
            []
            if raw_closure is None
            else self._assemble_page_entities(
                self.facts.project_captured(raw_closure, material_day=day),
                page_refs,
                readiness_states=readiness_states,
                gaps=gaps,
            )
        )
        return (
            {
                "entities": entities,
                "page": {
                    "number": query["page"],
                    "size": query["size"],
                    "total": total,
                    "pages": page_count(total, query["size"]),
                    "sort": [{"field": query["sort"], "direction": query["direction"]}],
                },
                "metrics": {
                    "scope": "filtered",
                    "total": total,
                    "completed": completed,
                },
                "create_context": None,
            },
            fingerprint,
        )

    def read_facets(
        self, query: Mapping[str, Any], field: str, *, bind: Optional[Callable[[str], Any]] = None
    ) -> Tuple[Dict[str, Any], str]:
        need_readiness = _facet_needs_readiness(query, field)
        with read_transaction(self.facts.conn):
            _, day, fingerprint = self._begin_query_snapshot(bind)
            if not need_readiness and query["focus"] != "gaps":
                values = self.facts.listing.query_facet_values_stage1(query, field, max_values=5000)
            else:
                rows = _evaluate_candidates(
                    self.facts,
                    query,
                    material_day=day,
                    need_readiness=need_readiness,
                    need_derived=(query["focus"] == "gaps" or field == "status"),
                    ordered=False,
                    retain_stage2=False,
                ).rows
                seen: Dict[Any, None] = {}
                for row in rows:
                    val = _candidate_cell(row, field)
                    if val not in seen:
                        seen[val] = None
                        if len(seen) > 5000:
                            break
                values = list(seen)
        if len(values) > 5000:
            raise WorkbenchCommandRejected(
                "invalid_input", "这一列的可选值超过 5000 项，没有全部列出。请在搜索框里先输入关键字缩小范围。", 422
            )
        if field in _BUSINESS_RANKS:
            values.sort(key=lambda value: (value is None, _business_order(field, value)))
        else:
            values.sort(key=lambda value: (value is None, str(value)))
        return {"field": field, "values": values, "count": len(values)}, fingerprint

    def read_selection(
        self, query: Mapping[str, Any], *, bind: Optional[Callable[[str], Any]] = None
    ) -> Tuple[Dict[str, Any], str]:
        need_readiness = _list_needs_readiness(query)
        with read_transaction(self.facts.conn):
            _, day, fingerprint = self._begin_query_snapshot(bind)
            if not need_readiness and query["focus"] != "gaps":
                total, refs = self.facts.listing.query_export_refs_stage1(query, max_rows=MAX_WINDOW_BATCHES)
                if total > MAX_WINDOW_BATCHES:
                    raise _selection_limit_exceeded()
                return {"refs": refs, "count": len(refs)}, fingerprint
            if not _filters_by_readiness(query) and query["focus"] != "gaps":
                total = self.facts.listing.count_stage1(query)
                if total > MAX_WINDOW_BATCHES:
                    raise _selection_limit_exceeded()
                if total == 0:
                    return {"refs": [], "count": 0}, fingerprint
            rows = _evaluate_candidates(
                self.facts,
                query,
                material_day=day,
                need_readiness=need_readiness,
                need_derived=(query["focus"] == "gaps" or query["sort"] == "status"),
                ordered=False,
                retain_stage2=False,
            ).rows
            if len(rows) > MAX_WINDOW_BATCHES:
                raise _selection_limit_exceeded()
        _sort_candidates(rows, query)
        refs = [row["batch_ref"] for row in rows]
        return {"refs": refs, "count": len(refs)}, fingerprint

    def read_export_selection(
        self,
        query: Mapping[str, Any],
        *,
        max_rows: int,
        bind: Optional[Callable[[str], Any]] = None,
    ) -> Tuple[List[str], str]:
        need_readiness = _list_needs_readiness(query)
        with read_transaction(self.facts.conn):
            _, day, fingerprint = self._begin_query_snapshot(bind)
            if not need_readiness and query["focus"] != "gaps":
                total, refs = self.facts.listing.query_export_refs_stage1(query, max_rows=max_rows)
                if total > max_rows:
                    raise _export_limit_exceeded(total, max_rows)
                return refs, fingerprint
            if not _filters_by_readiness(query) and query["focus"] != "gaps":
                total = self.facts.listing.count_stage1(query)
                if total > max_rows:
                    raise _export_limit_exceeded(total, max_rows)
                if total == 0:
                    return [], fingerprint
            rows = _evaluate_candidates(
                self.facts,
                query,
                material_day=day,
                need_readiness=need_readiness,
                need_derived=(query["focus"] == "gaps" or query["sort"] == "status"),
                ordered=False,
                retain_stage2=False,
            ).rows
            if len(rows) > max_rows:
                raise _export_limit_exceeded(len(rows), max_rows)
        _sort_candidates(rows, query)
        return [row["batch_ref"] for row in rows], fingerprint

    def detail(self, scope: BatchFactScope, ref):
        """Expand complete operation details for the requested batch, with its ``split_lineage``; its ``write_context``
        carries the action capabilities and blocked reasons, and the route signs the write token for the allowed ones."""
        facts = scope.load()
        row = scope.batch(ref)
        projection = BatchProjection(facts)
        entity = projection.entity(row)
        entity["materials"] = projection.materials(row)
        entity["template"] = template_status(facts, projection.inspector.resources.catalogs["op_type"])
        entity["split_lineage"] = projection.split_lineage(row)
        entity["write_context"] = batch_detail_action_policy(
            row,
            projection.relations[row["batch_id"]],
            entity["template"],
            facts["split_parent_is_child"],
            unsplit_facts(facts, facts["split_parent_gates"]),
        )
        return entity

    def export_entities(self, scope: BatchFactScope, refs):
        """批次清单导出的各行（``BatchExportProjection.export_entity``），按 ``refs`` 的顺序；``scope`` 按 ``batch_export``
        只读导出要的表。"""
        facts = scope.load()
        rows = [scope.batch(ref) for ref in refs]
        projection = BatchExportProjection(facts)
        return [projection.export_entity(row) for row in rows]

    def choices_catalog(self):
        facts = self.facts.load_choices()
        return batch_choices(facts, operator_machine_links(facts))

    def operation_choices(self, batch_ref: str, operation_ref: str):
        """The creation catalog with every resource marked eligible or not for this operation of its batch."""
        facts = self.facts.operation_choice_facts(batch_ref, operation_ref)
        resources = OperationChoiceResources(facts.catalogs)
        return operation_choices(facts.operation, batch_choices(facts.catalogs, resources.links), resources)
