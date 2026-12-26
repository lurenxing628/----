"""Compare saved production conditions by business responsibility and identity.

These projections read verified historical packets only. Archive revisions,
capture times and journal identities locate evidence; they are not production
conditions. Experimental settings have their own projection and objective gate.

``_MISSING`` (an unknown row) only states a business unknown: a permanent
identity the source never recorded, a referenced record outside the saved
scope (a stage's operation, a removed work type or supplier), a setting the
source kind does not record, a calendar day without effective windows, a
statistics window not yet fixed, a source issue, or an objective basis that
does not apply. Tables, columns and keys every saved
source carries are indexed directly: one missing is a corrupt archive and
fails the read, never an unknown condition.
"""

from __future__ import annotations

import hashlib
from collections import Counter, defaultdict, deque
from decimal import Decimal
from typing import Any, Dict, Iterator, List, Mapping, MutableMapping, NamedTuple, Optional, Tuple, Union

from core.models.duration import bp_to_ratio, us_to_days, us_to_hours
from core.models.enums import SKILL_LEVEL_RANKS, RetentionReason
from core.models.resource_capabilities import (
    authorization_applies,
    has_work_type_qualification,
    machine_type_index,
    supports_source,
)
from core.models.resource_identity import resource_display_label
from core.models.workbench_preflight import default_hold_window, window_text
from core.services.personnel.operator_qualification import OperatorQualificationService
from core.services.workbench.facts.export_cells import local_time_text
from core.shared.local_datetime import LocalWindow, row_interval
from core.shared.pagination import page_dict
from core.shared.strict_json import canonical_json

from .conditions_source import ConditionSource, outside_execution_facts, window_dependent_outside
from .packets import EmptyComparisonPacket, RunPacket, TrialPacket

_MISSING = object()
_CATEGORIES = (
    ("scope", "排产范围"),
    ("batch", "批次交期与数量"),
    ("requirements", "工序标准需求"),
    ("materials_outsource", "物料与外协"),
    ("calendar_downtime", "有效日历与停机"),
    ("resource_qualifications", "资源与人员资格"),
    ("execution_baseline", "报工与正式原安排"),
    ("freeze", "不重排时段与工序"),
)
_CONFIG_KEYS = (
    "sort_strategy",
    "priority_weight",
    "due_weight",
    "ready_weight",
    "dispatch_mode",
    "dispatch_rule",
    "algo_mode",
    "search_depth_tier",
    "objective",
    "graph_analysis_mode",
)
_SELECTION_OPTION_KEYS = ("primary_objective", "target_objectives")
# The chosen candidate's own settings, as its artifact records them (candidate_artifact.PLAN_FIELDS).
_CHOSEN_KEYS = ("algo_mode", "objective_name", "search_depth_tier", "sort_strategy", "dispatch_mode")
_PLANNING_FIELDS = (
    "start_date",
    "end_date",
    "ready_check",
    "missing_resource_policy",
    "completed_policy",
    "material_strategy",
)
#: 条件按存储单位比对与入摘要（工时、周期是整数微秒，效率是万分比）；对照行公开时换回既有字段名与小时、天、比值。
_PUBLIC_FIELDS = {
    "setup_us": ("setup_hours", us_to_hours),
    "unit_us": ("unit_hours", us_to_hours),
    "ext_us": ("ext_days", us_to_days),
    "total_us": ("total_days", us_to_days),
    "default_ext_us": ("default_days", us_to_days),
    "efficiency_bp": ("efficiency", bp_to_ratio),
}


def _reason(code="not_recorded", message="当时未保存这项资料，条件待确认。"):
    return {"code": code, "message": message}


def _operation_label(row: Mapping[str, Any]) -> str:
    return f"{row['op_code']} · {row['op_type_name']}"


def _op_label(source: ConditionSource, ref: str) -> str:
    return _operation_label(source.execution_operations[ref])


def _is_known(value, *, nullable: bool, present: bool) -> bool:
    return bool(value is not _MISSING and (value is not None or nullable or not present))


def _row(value, label, path, family, *, origin, nullable, reason=None, present=True, dot_field=False):
    known = _is_known(value, nullable=nullable, present=present)
    return (known, value if known else None, bool(present), family, label, path, origin, reason, bool(dot_field))


class _Fact(NamedTuple):
    """One saved report fact, which has no identity of its own across snapshots: its physical value (``token``, the
    fields' ``_condition_token`` in order), the report it was recorded on, its start and its compared rows by field."""

    token: Tuple[Any, ...]
    report_ref: str
    start: Optional[str]
    rows: Dict[str, Tuple[Any, ...]]


class _Projection:
    def __init__(self, source: ConditionSource):
        self.source = source
        self.rows: MutableMapping = {}
        # Each group's report facts (an operation's reports, or its actual occupancy outside the selection) by
        # ``(category, group)``: they are compared by pairing them with the other side's (``_paired_facts``).
        self.facts: MutableMapping = defaultdict(list)
        self.families: MutableMapping = {}
        self.category_bases: MutableMapping = {}
        self.category_unknowns: MutableMapping = {}

    def declare(self, category, family, path, known, *, origin="environment", reason=None):
        self.families[family] = (bool(known), path, origin, reason)
        if not known:
            if category not in self.category_unknowns:
                self.category_unknowns[category] = (False, path, origin, reason)
            self.add(category, family, "保存资料", "availability", _MISSING, path, family, origin=origin, reason=reason)

    def add(
        self,
        category,
        entity,
        label,
        field,
        value,
        path,
        family,
        *,
        origin="environment",
        nullable=False,
        reason=None,
        present=True,
        dot_field=False,
    ):
        self.rows[category, entity, field] = _row(
            value,
            label,
            path,
            family,
            origin=origin,
            nullable=nullable,
            reason=reason,
            present=present,
            dot_field=dot_field,
        )

    def fact(self, category, group, label, values, paths, report_ref, *, nullable):
        rows = {
            field: _row(value, label, paths[field], "execution", origin="execution", nullable=field in nullable)
            for field, value in values.items()
        }
        token = tuple(_condition_token(value) for value in values.values())
        self.facts[category, group].append(_Fact(token, report_ref, values["actual_start"], rows))

    def fields(self, category, entity, label, row, fields, path, family, *, origin="environment", nullable=()):
        for field in fields:
            self.add(
                category,
                entity,
                label,
                field,
                row[field],
                path,
                family,
                origin=origin,
                nullable=field in nullable,
                dot_field=True,
            )

    def resolve_family(self, family_key):
        family = self.families.get(family_key)
        if family is not None:
            return family
        if family_key.startswith("windows:"):
            cal_family = self.families.get("calendar_resources")
            if cal_family is not None and cal_family[0]:
                return (True, "tables", "environment", None)
        base = self.category_bases.get(family_key)
        if base is not None:
            if family_key in self.category_unknowns:
                return self.category_unknowns[family_key]
            return (True, base[0], base[1], None)
        return None

    def absent(self, family_key):
        family = self.resolve_family(family_key)
        if family is None:
            known, source, reason = False, self.source.source(""), None
        else:
            known, path, origin, reason = family
            source = self.source.source(path, origin)
        return {
            "present": False,
            "state": "known" if known else "unknown",
            "value": None,
            "display_value": None,
            "source": source,
            "reason": None if known else reason or _reason(),
        }


class _DigestProjection:
    """Slim projection for condition digests: retains only known-ness, clean values and fact tokens."""

    def __init__(self, source: ConditionSource):
        self.source = source
        self.rows: Dict[Tuple[str, str, str], Tuple[bool, Any, bool]] = {}
        self.facts: Dict[Tuple[str, str], List[Tuple[bool, Tuple[Any, ...]]]] = defaultdict(list)
        self.families: Dict[str, bool] = {}
        self.category_bases: Dict[str, Any] = {}

    def declare(self, category, family, path, known, *, origin="environment", reason=None):
        is_known = bool(known)
        self.families[family] = is_known
        if not is_known:
            self.rows[category, family, "availability"] = (False, None, True)

    def add(
        self,
        category,
        entity,
        label,
        field,
        value,
        path,
        family,
        *,
        origin="environment",
        nullable=False,
        reason=None,
        present=True,
        dot_field=False,
    ):
        known = _is_known(value, nullable=nullable, present=present)
        self.rows[category, entity, field] = (known, value if known else None, bool(present))

    def fact(self, category, group, label, values, paths, report_ref, *, nullable):
        all_known = all(_is_known(value, nullable=field in nullable, present=True) for field, value in values.items())
        token = tuple(_condition_token(value) for value in values.values())
        self.facts[category, group].append((all_known, token))

    def fields(self, category, entity, label, row, fields, path, family, *, origin="environment", nullable=()):
        for field in fields:
            value = row[field]
            known = _is_known(value, nullable=field in nullable, present=True)
            self.rows[category, entity, field] = (known, value if known else None, True)


_ConditionProjection = Union[_Projection, _DigestProjection]


def _state(counts):
    return "different" if counts["different"] else "unknown" if counts["unknown"] else "equal"


def _materialize_cell(projection: _Projection, row_tuple, category, entity, field, fallback_family, public_value):
    if row_tuple is None:
        return projection.absent(fallback_family)
    known, clean_value, present, _family, _label, path, origin, reason, dot_field = row_tuple
    full_path = f"{path}.{field}" if dot_field else path
    value = clean_value if public_value is None or clean_value is None else public_value(clean_value)
    display_value = (
        projection.source.display_value(
            category=category, entity=entity, field=field, value=value, origin=origin, path=path
        )
        if known and present and value is not None
        else None
    )
    return {
        "present": present,
        "state": "known" if known else "unknown",
        "value": value,
        "display_value": display_value,
        "source": projection.source.source(full_path, origin),
        "reason": None if known else reason or _reason(),
    }


def _materialize_row(before: _Projection, after: _Projection, key, state, paired):
    category, entity, field = key
    # A compared key is held on at least one side: a fact pair has a fact on one side, a row missing before is after's.
    if key in paired:
        left, right = paired[key]
        row = right if left is None else left
    else:
        left, right = before.rows.get(key), after.rows.get(key)
        row = after.rows[key] if left is None else left
    family, label = row[3], row[4]
    public_field, public_value = _PUBLIC_FIELDS.get(field, (field, None))
    return {
        "category": category,
        "entity": {"key": entity, "label": label},
        "field": public_field,
        "state": state,
        "before": _materialize_cell(before, left, category, entity, field, family, public_value),
        "after": _materialize_cell(after, right, category, entity, field, family, public_value),
    }


def _pair_facts(left, right):
    """One group's facts of the two sides as ``(before, after)`` pairs, ``None`` on the side a fact is missing from.

    Facts of equal physical value cancel one for one in saved order, each keeping its own evidence. The rest pair by
    their report (a correction keeps its report ref; an operation lists each report once), then by a start that only
    one remaining fact has on each side; the others are removals and additions. A report ref only finds a
    correction: a report deleted and recorded again with equal values has already cancelled."""
    waiting = defaultdict(deque)
    for fact in right:
        waiting[fact.token].append(fact)
    rest_right = {fact.report_ref: fact for fact in right}
    pairs, rest_left = [], []
    for fact in left:
        same = waiting[fact.token]
        if same:
            match = same.popleft()
            del rest_right[match.report_ref]
            pairs.append((fact, match))
        else:
            rest_left.append(fact)
    unmatched = []
    for fact in rest_left:
        match = rest_right.pop(fact.report_ref, None)
        if match is None:
            unmatched.append(fact)
        else:
            pairs.append((fact, match))
    left_starts, right_starts = (
        Counter(fact.start for fact in unmatched),
        Counter(fact.start for fact in rest_right.values()),
    )
    by_start = {
        fact.start: fact for fact in rest_right.values() if fact.start is not None and right_starts[fact.start] == 1
    }
    for fact in unmatched:
        match = by_start.pop(fact.start) if fact.start in by_start and left_starts[fact.start] == 1 else None
        if match is not None:
            del rest_right[match.report_ref]
        pairs.append((fact, match))
    pairs.extend((None, fact) for fact in rest_right.values())
    return pairs


def _paired_facts(before: _Projection, after: _Projection):
    """The report facts of both sides as comparison rows, ``(left, right)`` by ``(category, entity, field)``.

    A pair's entity is its group, the start of its before fact (else its after fact) and its rank among the pairs
    from that start: recording an earlier report renames no other pair."""
    paired = {}
    for group_key in before.facts.keys() | after.facts.keys():
        category, group = group_key
        ranks = Counter()
        pairs = _pair_facts(before.facts.get(group_key, ()), after.facts.get(group_key, ()))
        for left, right in sorted(pairs, key=lambda pair: (pair[1] if pair[0] is None else pair[0]).token):
            fact = right if left is None else left
            start = "no_start" if fact.start is None else fact.start
            entity = group + ":" + start + ":" + str(ranks[start])
            ranks[start] += 1
            for field in fact.rows:
                paired[category, entity, field] = (
                    None if left is None else left.rows[field],
                    None if right is None else right.rows[field],
                )
    return paired


def _side(projection: _Projection, row, family):
    """A side's ``(known, value, present)``: its row, or absence from its family there (known if the family is)."""
    if row is not None:
        return row[0], row[1], row[2]
    resolved = projection.resolve_family(family)
    return resolved is not None and resolved[0], None, False


def _row_state(before: _Projection, after: _Projection, family, left, right):
    b_known, b_val, b_present = _side(before, left, family)
    a_known, a_val, a_present = _side(after, right, family)
    if not (b_known and a_known):
        return "unknown"
    return (
        "equal"
        if b_present == a_present and (type(b_val) is bool) == (type(a_val) is bool) and b_val == a_val
        else "different"
    )


def _analyze_comparison(before: _Projection, after: _Projection, categories):
    summary = {"equal": 0, "different": 0, "unknown": 0}
    category_order = tuple(key for key, _ in categories)
    category_counts = {key: {"equal": 0, "different": 0, "unknown": 0} for key in category_order}
    buckets = {state: {key: [] for key in category_order} for state in ("different", "unknown", "equal")}

    def count(key, family, left, right):
        state = _row_state(before, after, family, left, right)
        summary[state] += 1
        category_counts[key[0]][state] += 1
        buckets[state][key[0]].append(key)

    b_rows, a_rows = before.rows, after.rows
    matched_in_a = 0
    for key, left in b_rows.items():
        right = a_rows.get(key)
        matched_in_a += right is not None
        count(key, left[3], left, right)
    if matched_in_a < len(a_rows):
        for key, right in a_rows.items():
            if key not in b_rows:
                count(key, right[3], None, right)
    paired = _paired_facts(before, after)
    for key, (left, right) in paired.items():
        count(key, (right if left is None else left)[3], left, right)
    groups = [
        {"key": key, "label": label, "state": _state(category_counts[key]), "summary": category_counts[key]}
        for key, label in categories
    ]
    return {
        "state": _state(summary),
        "summary": summary,
        "categories": groups,
        "buckets": buckets,
        "paired": paired,
        "category_order": category_order,
        "total": sum(summary.values()),
    }


def _materialize_comparison(before: _Projection, after: _Projection, analysis, *, all_rows, page: int, size: int):
    buckets, paired, category_order, total = (
        analysis["buckets"],
        analysis["paired"],
        analysis["category_order"],
        analysis["total"],
    )
    rows = []
    if all_rows:
        for cat in category_order:
            cat_items = [(key, state) for state in ("different", "unknown", "equal") for key in buckets[state][cat]]
            cat_items.sort(key=lambda item: item[0])
            for key, state in cat_items:
                rows.append(_materialize_row(before, after, key, state, paired))
        has_more = False
    else:
        start, end = (page - 1) * size, page * size
        offset = 0
        for state in ("different", "unknown", "equal"):
            state_buckets = buckets[state]
            for cat in category_order:
                bucket = state_buckets[cat]
                count = len(bucket)
                if not count:
                    continue
                next_offset = offset + count
                if next_offset > start and offset < end:
                    for key in sorted(bucket)[max(0, start - offset) : min(count, end - offset)]:
                        rows.append(_materialize_row(before, after, key, state, paired))
                offset = next_offset
                if offset >= end:
                    break
            if offset >= end:
                break
        has_more = end < total
    return {
        "state": analysis["state"],
        "summary": analysis["summary"],
        "categories": analysis["categories"],
        "rows": rows,
        "page": page_dict(page, size, total, has_more=has_more),
    }


def _compare(before, after, categories):
    # A whole comparison is one page as long as its rows (at least one).
    analysis = _analyze_comparison(before, after, categories)
    return _materialize_comparison(before, after, analysis, all_rows=True, page=1, size=max(1, analysis["total"]))


def _reference(source, kind, key, *, original=False):
    if key is None:
        return None
    refs = source.original_entity_refs if original else source.entity_refs
    return refs.get((kind, str(key)), _MISSING)


def _ref_key(value, fallback):
    return value if type(value) is str else "unknown:" + str(fallback)


def _ref_field(
    projection: _ConditionProjection, category, entity, label, row, field, kind, path, family, *, original=False
):
    value = _reference(projection.source, kind, row[field], original=original)
    projection.add(
        category,
        entity,
        label,
        field,
        value,
        path,
        family,
        origin="original" if original else "environment",
        nullable=True,
        dot_field=True,
    )


def _scope(projection: _ConditionProjection):
    source = projection.source
    inputs = source.input.settings
    # 这个来源负责的工作（ConditionSource.scope_*）：运行是受理的批次与它们的工序，试调是建稿时没退出的成员；
    # 试调建稿时已退出的来源成员只作只读背景。
    selected = source.scope_batch_refs
    # 运行的批次范围记在它受理的输入（batch_refs）里；试调的输入不记批次清单，范围是来源成员所在的批次，凭据指向这些批次的原样。
    run = source.kind == "run"
    member_origin = "input" if run else "original"
    projection.declare(
        "scope", "selected_batches", "batch_refs" if run else "tables.Batches", True, origin=member_origin
    )
    batches = {ref: source.batches[ref] for ref in selected}
    operations = {ref: row for ref, row in source.operations.items() if ref in source.scope_operation_refs}
    projection.declare("scope", "selected_operations", "tables.BatchOperations", True, origin="original")
    for ref, row in batches.items():
        projection.add(
            "scope",
            ref,
            row["batch_id"],
            "batch_member",
            True,
            "batch_refs" if run else "batches." + ref,
            "selected_batches",
            origin=member_origin,
        )
    for ref, row in operations.items():
        projection.add(
            "scope",
            ref,
            _operation_label(row),
            "operation_member",
            True,
            "operations." + ref,
            "selected_operations",
            origin="original",
        )
    for field in _PLANNING_FIELDS:
        # A run input carries every planning field. A trial reads its source's settings, and an official plan
        # source records only the material policy and run dates: its two run policies are not recorded.
        recorded = source.kind == "run" or field in inputs
        projection.add(
            "scope",
            "planning",
            "本次排产",
            field,
            inputs[field] if recorded else _MISSING,
            field if recorded else None,
            "planning",
            origin="input",
            present=recorded,
        )
    projection.declare("scope", "planning", "", True, origin="input")
    return batches, operations


def _work(projection: _ConditionProjection, batches, operations):
    projection.declare("batch", "batch_facts", "tables.Batches", True, origin="original")
    projection.declare("batch", "batch_pins", "tables.Batches", True)
    projection.declare("requirements", "operation_facts", "tables.BatchOperations", True, origin="original")
    batch_pins = projection.source.batch_pinned
    for ref, row in batches.items():
        projection.fields(
            "batch",
            ref,
            row["batch_id"],
            row,
            ("quantity", "due_date", "priority", "ready_status", "ready_date"),
            "batches." + ref,
            "batch_facts",
            origin="original",
            nullable=("due_date", "ready_date"),
        )
        _ref_field(
            projection,
            "batch",
            ref,
            row["batch_id"],
            row,
            "part_no",
            "part",
            "batches." + ref,
            "batch_facts",
            original=True,
        )
        pinned, pin_path = batch_pins[ref]
        projection.add("batch", ref, row["batch_id"], "pinned", pinned, pin_path, "batch_pins")
    for ref, row in operations.items():
        label, path = _operation_label(row), "operations." + ref
        projection.fields(
            "requirements",
            ref,
            label,
            row,
            ("piece_id", "seq", "source"),
            path,
            "operation_facts",
            origin="original",
            nullable=("piece_id",),
        )
        # External work has a saved cycle, rather than factory standard hours.
        external = row["source"] == "external"
        for field in ("setup_us", "unit_us"):
            projection.add(
                "requirements",
                ref,
                label,
                field,
                None if external else row[field],
                path,
                "operation_facts",
                origin="original",
                nullable=external,
                dot_field=True,
            )
        for field, kind in (
            ("op_type_id", "op_type"),
            ("machine_id", "machine"),
            ("operator_id", "operator"),
            ("supplier_id", "supplier"),
        ):
            _ref_field(projection, "requirements", ref, label, row, field, kind, path, "operation_facts", original=True)
        if external:
            projection.add(
                "requirements",
                ref,
                label,
                "ext_us",
                row["ext_us"],
                path,
                "operation_facts",
                origin="original",
                nullable=True,
                dot_field=True,
            )


def _materials(projection: _ConditionProjection, batches, operations):
    """The selected batches' material requirements and arrivals, and the selected outsourcing's saved contexts and
    suppliers."""
    _material_requirements(projection, batches, operations)
    _outsourcing(projection, operations)


def _material_requirements(projection: _ConditionProjection, batches, operations):
    source, category = projection.source, "materials_outsource"
    requirements = source.table("BatchMaterials")
    projection.declare(category, "materials", "tables.BatchMaterials", True)
    projection.declare(category, "material_arrivals", "tables.BatchMaterialArrivals", True)
    stage_index = {row["requirement_id"]: (index, row) for index, row in enumerate(source.table("BatchMaterialStages"))}
    arrivals_by_requirement = defaultdict(list)
    for arrival in source.table("BatchMaterialArrivals"):
        arrivals_by_requirement[arrival["requirement_id"]].append(arrival)
    for index, row in enumerate(requirements):
        # 物料需求按现场批次的永久编号归到本方案的批次：同号重建的新批次不是来源里的那一批。捕获读进的每条物料需求
        # 都属于一个现存批次，它的有效身份随同一捕获读进。
        batch_ref = source.entity_refs[("batch", row["batch_id"])]
        if batch_ref not in batches:
            continue
        # 物料需求引用的物料有外键，它的永久编号随同一捕获读进。
        material = source.entity_refs[("material", row["material_id"])]
        stage = stage_index.get(row["id"])
        # 一批里同一物料在同一用料位置只有一条需求（开工前，或阶段真实绑定的那道工序），这就是它跨快照的身份：
        # 阶段工序在比较范围外也用它的永久编号，两道范围外工序上的需求不会挤到一起。需求与到货的自增主键只在本快照
        # 里联结，数组下标只留在出处。
        if stage is None:
            stage_ref, stage_path = None, "tables.BatchMaterialStages"
        else:
            stage_ref, stage_path = (
                source.operation_refs_by_id[stage[1]["operation_id"]],
                "tables.BatchMaterialStages[" + str(stage[0]) + "].operation_id",
            )
        entity = batch_ref + ":material:" + material + ":stage:" + ("before_start" if stage_ref is None else stage_ref)
        label, path = row["material_id"], "tables.BatchMaterials[" + str(index) + "]"
        projection.add(category, entity, label, "material_ref", material, path + ".material_id", "materials")
        projection.fields(
            category, entity, label, row, ("required_qty", "available_qty", "ready_status"), path, "materials"
        )
        projection.add(
            category,
            entity,
            label,
            "reviewed_quantity",
            row["reviewed_batch_quantity"],
            path + ".reviewed_batch_quantity",
            "materials",
            nullable=True,
        )
        projection.add(
            category,
            entity,
            label,
            "quantity_review_required",
            bool(row["quantity_review_required"]),
            path + ".quantity_review_required",
            "materials",
        )
        # A stage bound to an operation outside the saved scope cannot be compared.
        use_ref = _MISSING if stage_ref is not None and stage_ref not in operations else stage_ref
        projection.add(category, entity, label, "use_operation_ref", use_ref, stage_path, "materials", nullable=True)
        amounts = defaultdict(Decimal)
        for arrival in arrivals_by_requirement[row["id"]]:
            amounts[arrival["arrival_date"]] += Decimal(str(arrival["quantity"]))
        for day, amount in sorted(amounts.items()):
            projection.add(
                category,
                entity + ":arrival:" + day,
                label + " " + day,
                "quantity",
                float(amount),
                "tables.BatchMaterialArrivals",
                "material_arrivals",
            )


def _outsourcing(projection: _ConditionProjection, operations):
    source, category = projection.source, "materials_outsource"
    contexts = source.original_table("BatchExternalContexts")
    external = {row["id"]: ref for ref, row in operations.items() if row["source"] == "external"}
    context_path = "tables.BatchExternalContexts"
    projection.declare(category, "external_contexts", context_path, True, origin="original")
    # 外协工序由 TemplateLineageWriter 直写其冻结上下文，归档随所选工序带上它。
    positions = {row["operation_id"]: index for index, row in enumerate(contexts)}
    for key, ref in external.items():
        index = positions[key]
        row, path = contexts[index], context_path + "[" + str(index) + "]"
        label = _operation_label(operations[ref])
        for field in ("part_no", "sequence", "start_sequence", "end_sequence", "merge_mode", "total_us", "group_ref"):
            projection.add(
                category,
                ref,
                label,
                field,
                row[field],
                path + "." + field,
                "external_contexts",
                origin="original",
                nullable=field in ("start_sequence", "end_sequence", "merge_mode", "total_us", "group_ref"),
            )
        projection.add(
            category,
            ref,
            label,
            "supplier_id",
            _reference(source, "supplier", row["supplier_id"], original=True),
            path + ".supplier_id",
            "external_contexts",
            origin="original",
            nullable=True,
        )
    suppliers = source.table("Suppliers")
    selected_suppliers = {row["supplier_id"] for row in operations.values() if row["source"] == "external"}
    selected_suppliers.update(contexts[positions[key]]["supplier_id"] for key in external)
    selected_suppliers.discard(None)
    projection.declare(category, "suppliers", "tables.Suppliers", True)
    if selected_suppliers:
        # A context keeps the supplier of its creation, which need not still exist.
        saved_suppliers = {row["supplier_id"] for row in suppliers}
        for key in selected_suppliers - saved_suppliers:
            projection.add(
                category,
                _ref_key(_reference(source, "supplier", key), key),
                key,
                "supplier_facts",
                _MISSING,
                "tables.Suppliers",
                "suppliers",
                reason=_reason("supplier_not_saved", "选中外协供应商的原资料未保存。"),
            )
    for index, row in enumerate(suppliers):
        if row["supplier_id"] in selected_suppliers:
            ref = _reference(source, "supplier", row["supplier_id"])
            projection.fields(
                category,
                _ref_key(ref, row["supplier_id"]),
                resource_display_label(row["supplier_id"], row["name"]),
                row,
                ("status", "default_ext_us"),
                "tables.Suppliers[" + str(index) + "]",
                "suppliers",
            )


def _resources(projection: _ConditionProjection, operations):
    source, category = projection.source, "resource_qualifications"
    machines, operators, types = source.table("Machines"), source.table("Operators"), source.table("OpTypes")
    capabilities = source.table("MachineOpTypes")
    links, profiles, skills = (
        source.table("OperatorMachine"),
        source.table("WorkbenchOperatorProfiles"),
        source.table("OperatorSkill"),
    )
    needed = {row["op_type_id"] for row in operations.values() if row["source"] == "internal"}
    assigned_machines = {row["machine_id"] for row in operations.values()} - {None}
    assigned_operators = {row["operator_id"] for row in operations.values()} - {None}
    projection.declare(category, "OpTypes", "tables.OpTypes", True)
    type_rows = {row["op_type_id"]: row for row in types}
    supported = {key for key in needed if key in type_rows and supports_source(type_rows[key]["category"], "internal")}
    for key in sorted(needed - {None}):
        # An operation's work type has no foreign key; one no longer saved cannot prove internal work.
        row, ref = type_rows.get(key), _reference(source, "op_type", key)
        eligible = supports_source(row["category"], "internal") if row is not None else _MISSING
        projection.add(
            category,
            _ref_key(ref, key),
            resource_display_label(key, row["name"]) if row is not None else key,
            "internal_work_type_eligible",
            eligible,
            "tables.OpTypes",
            "OpTypes",
        )
    machine_index = {row["machine_id"]: row for row in machines}
    machine_types = machine_type_index(machines, capabilities)
    relevant_machines = {
        row["machine_id"]
        for row in machines
        if row["machine_id"] in assigned_machines
        or (row["status"] == "active" and machine_types[row["machine_id"]] & supported)
    }
    operator_index = {row["operator_id"]: row for row in operators}
    # An operator without a profile row has not declared skills.
    declared = {row["operator_id"]: row["skills_declared"] for row in profiles}
    qualifications = OperatorQualificationService.project_facts(
        [{"operator_id": operator_id, "skills_declared": declared.get(operator_id)} for operator_id in operator_index],
        skills,
    )
    # Whether a saved authorization counts is not which work types a machine supports: one on a machine whose work
    # types were cleared still counts for an operator who declared no skills.
    relevant_links = [
        (index, row)
        for index, row in enumerate(links)
        if row["machine_id"] in relevant_machines
        and operator_index[row["operator_id"]]["status"] == "active"
        and authorization_applies(qualifications[row["operator_id"]], machine_types[row["machine_id"]] & supported)
    ]
    relevant_operators = assigned_operators | {row["operator_id"] for _, row in relevant_links}
    # An internal operation without a saved work type leaves its eligible resources unknown.
    known = None not in needed and all(key in type_rows for key in needed)
    projection.declare(category, "resources", "tables.Machines", known)
    result = []
    for kind, rows, selected in (("machine", machines, relevant_machines), ("operator", operators, relevant_operators)):
        for index, row in enumerate(rows):
            saved_id = row[kind + "_id"]
            if saved_id not in selected:
                continue
            ref, label, path = (
                _reference(source, kind, saved_id),
                resource_display_label(saved_id, row["name"]),
                "tables." + ("Machines" if kind == "machine" else "Operators") + "[" + str(index) + "]",
            )
            entity = _ref_key(ref, kind + ":" + saved_id)
            projection.add(category, entity, label, "resource_ref", ref, path + "." + kind + "_id", "resources")
            projection.fields(
                category,
                entity,
                label,
                row,
                ("status", "max_concurrent_machines") if kind == "operator" else ("status",),
                path,
                "resources",
            )
            if ref is not _MISSING:
                result.append({"kind": kind, "ref": ref, "label": label, "saved_id": saved_id})
            if kind == "machine":
                for key in sorted(machine_types[saved_id] & supported):
                    type_ref = _reference(source, "op_type", key)
                    type_label = resource_display_label(key, type_rows[key]["name"])
                    projection.add(
                        category,
                        entity + ":type:" + _ref_key(type_ref, key),
                        f"{label} / {type_label}",
                        "work_type_ref",
                        type_ref,
                        "tables.MachineOpTypes",
                        "resources",
                    )
            else:
                # Legacy authorization and declared skills can permit the same work. Compare that permission, rather than registration mode.
                for key in sorted(supported):
                    type_ref = _reference(source, "op_type", key)
                    type_label = resource_display_label(key, type_rows[key]["name"])
                    eligible = has_work_type_qualification(qualifications[saved_id], key)
                    projection.add(
                        category,
                        entity + ":skill:" + _ref_key(type_ref, key),
                        f"{label} / {type_label}",
                        "work_type_eligible",
                        eligible,
                        "tables",
                        "resources",
                    )
    projection.declare(category, "authorizations", "tables.OperatorMachine", known)
    for index, row in relevant_links:
        machine, operator = (
            _reference(source, "machine", row["machine_id"]),
            _reference(source, "operator", row["operator_id"]),
        )
        entity = _ref_key(machine, row["machine_id"]) + ":operator:" + _ref_key(operator, row["operator_id"])
        path = "tables.OperatorMachine[" + str(index) + "]"
        operator_label = resource_display_label(row["operator_id"], operator_index[row["operator_id"]]["name"])
        machine_label = resource_display_label(row["machine_id"], machine_index[row["machine_id"]]["name"])
        pair_label = f"{operator_label} / {machine_label}"
        projection.add(
            category,
            entity,
            pair_label,
            "authorization",
            True,
            path,
            "authorizations",
        )
        for field, value in (("is_primary", row["is_primary"]), ("skill_rank", SKILL_LEVEL_RANKS[row["skill_level"]])):
            projection.add(
                category,
                entity,
                pair_label,
                field,
                value,
                path + "." + ("skill_level" if field == "skill_rank" else field),
                "authorizations",
            )
    return result, known


def _calendar(projection: _ConditionProjection, resources, known, window: Optional[LocalWindow]):
    source, category = projection.source, "calendar_downtime"
    projection.category_bases[category] = ("tables.WorkCalendar", "environment")
    missing_window = window is None
    projection.declare(
        category,
        "calendar_resources",
        "tables.WorkCalendar",
        known and not missing_window,
        reason=_reason("history_window_start_missing", "统计时段尚未确认，请选择记录后核对班表。")
        if missing_window
        else None,
    )
    if window is None:
        return
    for resource, calendar in source.calendar.project(resources, window.start, window.end).resources:
        ref, label = resource["ref"], resource["label"]
        for day in calendar["days"]:
            entity = ref + ":day:" + day["date"]
            available = day["state"] == "available"
            reason = _reason("calendar_unknown", "当时未保存该设备或人员当日的可用班表。")
            projection.declare(category, "windows:" + entity, "tables", available, reason=reason)
            projection.add(
                category,
                entity,
                label + " " + day["date"],
                "effective_hours",
                day["effective_hours"] if available else _MISSING,
                "tables",
                "calendar_resources",
                reason=reason,
            )
            # Every proven window is compared: an unavailable day's are the pieces a previous day's valid shift carries
            # into it, while its own windows stay unknown (its windows family). Coalesce equal adjacent actual windows;
            # provenance and policy dates do not change capacity.
            windows = []
            for row in day["known_windows"]:
                value = {key: row[key] for key in ("start", "end", "efficiency_bp", "allow_normal", "allow_urgent")}
                if (
                    windows
                    and windows[-1]["end"] == value["start"]
                    and all(windows[-1][key] == value[key] for key in ("efficiency_bp", "allow_normal", "allow_urgent"))
                ):
                    windows[-1]["end"] = value["end"]
                else:
                    windows.append(value)
            for row in windows:
                wired_row = {**row, "start": row["start"].isoformat(), "end": row["end"].isoformat()}
                key = entity + ":window:" + wired_row["start"] + ":" + wired_row["end"]
                window_label = (
                    f"{label} · 工作时段 · {local_time_text(wired_row['start'])} 至 {local_time_text(wired_row['end'])}"
                )
                for field in ("start", "end", "efficiency_bp", "allow_normal", "allow_urgent"):
                    projection.add(category, key, window_label, field, wired_row[field], "tables", "windows:" + entity)
            if not available:
                # Downtime is projected on known days only.
                continue
            for row in day["downtime_windows"]:
                wired_row = {"start": row["start"].isoformat(), "end": row["end"].isoformat()}
                key = entity + ":downtime:" + wired_row["start"] + ":" + wired_row["end"]
                downtime_label = (
                    f"{label} · 停机时段 · {local_time_text(wired_row['start'])} 至 {local_time_text(wired_row['end'])}"
                )
                for field in ("start", "end"):
                    projection.add(
                        category,
                        key,
                        downtime_label,
                        field,
                        wired_row[field],
                        "tables.MachineDowntimes",
                        "windows:" + entity,
                    )


def _add_open_pause(projection: _ConditionProjection, category, ref, label, row, path):
    open_pause = row["open_pause"]
    if open_pause is None:
        pause_ref, paused_at, ref_path, at_path = None, None, path + ".open_pause", path + ".open_pause"
    else:
        pause_ref, paused_at = open_pause["pause_ref"], open_pause["paused_at"]
        ref_path, at_path = path + ".open_pause.pause_ref", path + ".open_pause.paused_at"
    projection.add(
        category, ref, label, "open_pause_ref", pause_ref, ref_path, "execution", origin="execution", nullable=True
    )
    projection.add(
        category, ref, label, "open_pause_at", paused_at, at_path, "execution", origin="execution", nullable=True
    )


_OUTSIDE_NULLABLE = ("actual_end", "actual_machine_ref", "actual_operator_ref")


def _resource_refs(resources):
    return {resource["ref"] for resource in resources}


def _outside_facts(projection: _ConditionProjection, refs, consulted_actual_keys):
    """The side's outside actuals (``outside_execution_facts``), each report one fact of its operation's group."""
    for report in outside_execution_facts(projection.source, refs, consulted_actual_keys=consulted_actual_keys):
        projection.fact(
            "execution_baseline",
            report.operation_ref + ":outside_actual",
            _op_label(projection.source, report.operation_ref),
            report.values,
            report.paths,
            report.report_ref,
            nullable=_OUTSIDE_NULLABLE,
        )


def _execution(projection: _ConditionProjection, operations, resources):
    source, category = projection.source, "execution_baseline"
    execution = source.execution
    projection.declare(category, "execution", "", True, origin="execution")
    refs = _resource_refs(resources)
    # Admission saves the execution of every selected operation (run_execution_projections, trial read_live_context);
    # outside the selection, work in progress on a selected resource keeps its state here, and the reports a side
    # compares are its outside facts: the protecting ones here, with the window's (``_window_conditions``) on both sides.
    selected = {ref: execution[ref] for ref in operations}
    outside = {
        ref: row
        for ref, row in execution.items()
        if ref not in selected
        and row["execution_state"] in ("partial", "started")
        and source.execution_operations[ref]["source"] != "external"
        and any(
            report["actual_machine_ref"] in refs or report["actual_operator_ref"] in refs for report in row["reports"]
        )
    }
    _outside_work(projection, outside, refs)
    _outside_facts(projection, refs, frozenset())
    _selected_execution(projection, selected, operations)
    projection.declare(category, "formal_arrangements", "tables.Schedule", True)
    # Work admitted before any official plan has no baseline version; the official scope is that version's own
    # Schedule rows (``version_archive``), at most one per operation.
    if source.baseline["version"] is not None:
        _formal_arrangements(projection, selected, outside, operations)


def _outside_work(projection: _ConditionProjection, outside, refs):
    """Outside work in progress on a selected resource: its state, open pause and the selected resources it holds."""
    category, paths = "execution_baseline", projection.source.execution_paths
    for ref, row in outside.items():
        path, label = paths[ref], _op_label(projection.source, ref)
        projection.fields(
            category,
            ref,
            label,
            row,
            ("first_actual_start", "execution_state", "finish_estimate"),
            path,
            "execution",
            origin="execution",
            nullable=("first_actual_start", "finish_estimate"),
        )
        _add_open_pause(projection, category, ref, label, row, path)
        for kind in ("machine", "operator"):
            for resource_ref in sorted(
                {
                    report["actual_" + kind + "_ref"]
                    for report in row["reports"]
                    if report["actual_" + kind + "_ref"] in refs
                }
            ):
                projection.add(
                    category,
                    ref + ":actual:" + resource_ref,
                    label,
                    "actual_" + kind + "_ref",
                    resource_ref,
                    path,
                    "execution",
                    origin="execution",
                )


def _selected_execution(projection: _ConditionProjection, selected, operations):
    """The selected operations' execution and every report's physical content; report identity and journal times are
    bookkeeping."""
    category, paths = "execution_baseline", projection.source.execution_paths
    fields = (
        "actual_start",
        "actual_end",
        "actual_machine_ref",
        "actual_operator_ref",
        "completed_quantity",
        "effective_processing_hours",
    )
    for ref, row in selected.items():
        path, label = paths[ref], _operation_label(operations[ref])
        projection.fields(
            category,
            ref,
            label,
            row,
            (
                "target_quantity",
                "target_basis",
                "known_completed_quantity",
                "remaining_quantity",
                "quantity_complete",
                "records_complete",
                "first_actual_start",
                "confirmed_finish",
                "execution_state",
                "finish_estimate",
            ),
            path,
            "execution",
            origin="execution",
            nullable=("first_actual_start", "confirmed_finish", "finish_estimate"),
        )
        _add_open_pause(projection, category, ref, label, row, path)
        for index, report in enumerate(row["reports"]):
            report_path = path + ".reports[" + str(index) + "]."
            projection.fact(
                category,
                ref + ":reports",
                label,
                {field: report[field] for field in fields},
                {field: report_path + field for field in fields},
                report["report_ref"],
                nullable=("actual_end", "actual_machine_ref", "actual_operator_ref", "effective_processing_hours"),
            )


def _formal_arrangements(projection: _ConditionProjection, selected, outside, operations):
    """The baseline version's arrangements of the selected operations, and the wall hours it reserved for outside
    work in progress."""
    category = "execution_baseline"
    for index, row in enumerate(projection.source.baseline["rows"]):
        ref = row["operation_ref"]
        if ref not in selected and ref not in outside:
            continue
        entity, path = ref + ":formal:0", "tables.Schedule[" + str(index) + "]"
        start, end = row_interval(row)
        if ref in outside:
            duration = (end - start).total_seconds() / 3600
            projection.add(
                category,
                entity,
                _op_label(projection.source, ref),
                "reserved_wall_hours",
                duration,
                path,
                "formal_arrangements",
            )
            continue
        label = _operation_label(operations[ref])
        for field, value in (("start_time", start), ("end_time", end)):
            projection.add(
                category, entity, label, field, value.isoformat(), path, "formal_arrangements", dot_field=True
            )
        for field, kind in (("machine_id", "machine"), ("operator_id", "operator")):
            _ref_field(projection, category, entity, label, row, field, kind, path, "formal_arrangements")


def _freeze(projection: _ConditionProjection):
    source, category = projection.source, "freeze"
    if source.kind == "trial":
        # 保存方案记下保存时实际生效的不重排时段（archive_freeze_policy）与它保留的成员（没有时段就没有成员），都已知。
        hold = source.saved["freeze_policy"]["hold_window"]
        path, origin = "saved.freeze_policy.hold_window", "saved"
        member_path, member_origin = "saved.frozen_operation_refs", "saved"
        known, members = True, set(source.saved["frozen_operation_refs"])
    else:
        run_input, has_baseline = source.input, source.baseline["version"] is not None
        # 受理时还没有正式计划（首版排产）就没有可原样保留的原安排：设下的时段不生效、成员已知为空，与排产
        # （retained_arrangements）和试调保存（prepare_frozen_arrangements）同一口径；出处仍指显式输入或交付设置。
        if run_input.hold_spec.mode != "default":
            path, origin = "hold_window", "input"
            hold = window_text(run_input.hold_spec.bounds) if has_baseline else None
        else:
            cfg = source.schedule_config
            enabled, path = cfg["freeze_window_enabled"]
            origin, hold = "environment", None
            if has_baseline:
                days, _ = cfg["freeze_window_days"]
                hold = window_text(default_hold_window(run_input.dates.start, enabled=enabled == "yes", days=int(days)))
        known, members = hold is None, set()
        if hold is not None and source.raw_tasks is not None:
            # Only ``hold_window`` tasks belong here; ``group_derived`` members are kept by actual external cycles.
            known = True
            members = {
                row["operation_ref"]
                for row in source.raw_tasks
                if row["retention_reason"] == RetentionReason.HOLD_WINDOW.value
            }
        member_path, member_origin = "", "tasks"
    projection.category_bases[category] = (path, origin)
    projection.add(
        category, "planning", "本次不重排时段", "hold_window", hold, path, "freeze_policy", origin=origin, nullable=True
    )
    projection.declare(category, "freeze_policy", path, True, origin=origin)
    projection.declare(category, "frozen_members", member_path, known, origin=member_origin)
    for ref in members:
        projection.add(
            category,
            ref,
            _op_label(source, ref),
            "frozen_member",
            True,
            member_path,
            "frozen_members",
            origin=member_origin,
        )


def _project_production_conditions(projection: _ConditionProjection):
    source = projection.source
    if not source.available:
        for category, _ in _CATEGORIES:
            projection.declare(category, category, "", False, reason=source.issue)
        return [], False
    projection.category_bases.update(
        {
            "scope": ("", "input"),
            "batch": ("tables.Batches", "original"),
            "requirements": ("tables.BatchOperations", "original"),
            "materials_outsource": ("tables.BatchMaterials", "environment"),
            "resource_qualifications": ("tables.Machines", "environment"),
            "execution_baseline": ("", "execution"),
        }
    )
    batches, operations = _scope(projection)
    _work(projection, batches, operations)
    _materials(projection, batches, operations)
    resources, known = _resources(projection, operations)
    _execution(projection, operations, resources)
    _freeze(projection)
    return resources, known


def production_conditions(source):
    projection = _Projection(source)
    resources, known = _project_production_conditions(projection)
    return projection, resources, known


def _objective_not_recorded(location):
    return {
        "present": False,
        "state": "unknown",
        "value": None,
        "display_value": None,
        "source": location,
        "reason": _reason("objective_basis_not_recorded", "当时未记录该方案的优化目标或评分规则。"),
    }


def unrecorded_objective(kind, ref):
    """The objective of a saved source that scored no candidate: a trial, or a run without this entry's saved
    candidate (a just-admitted run among them)."""
    return _objective_not_recorded({"kind": kind, "ref": ref, "path": None})


def saved_objective(packet):
    """The objective the packet's saved candidate was scored by, located by the packet's own kind and ref.

    Only a run with saved results has candidates, and every one of them is scored by the run's primary objective
    (schedule_candidate_runner); the receipt's selection records that objective and its score field order. The
    empty comparison side scored nothing and points to no saved source.
    """
    if isinstance(packet, EmptyComparisonPacket):
        return _objective_not_recorded(packet.location())
    selection = packet.selection if isinstance(packet, RunPacket) and packet.candidate is not None else None
    if selection is None:
        return unrecorded_objective(packet.kind, packet.ref)
    name = selection["primary_objective"]
    return {
        "present": True,
        "state": "known",
        "value": {"name": name, "field_order": selection["objective_field_order"][name]},
        "display_value": None,
        "source": {"kind": packet.kind, "ref": packet.ref, "path": "receipt.selection"},
        "reason": None,
    }


def _run_options(projection: _Projection, packet):
    source = projection.source
    # Only a run whose results were saved records its business selection; failed and pending runs have none.
    selection = packet.selection if isinstance(packet, RunPacket) else None
    for key in _SELECTION_OPTION_KEYS:
        if selection is None:
            projection.add(
                "algorithm",
                "run_options",
                "排产目标与搜索深度",
                key,
                None,
                None,
                "run_options",
                present=False,
            )
            continue
        value = selection[key]
        projection.add(
            "algorithm",
            "run_options",
            "排产目标与搜索深度",
            key,
            value,
            "receipt.selection." + key,
            "run_options",
        )
    # Every run input records its search depth tier; an official plan source's material policy records none.
    settings = source.input.settings
    recorded = "search_depth_tier" in settings
    projection.add(
        "algorithm",
        "run_options",
        "排产目标与搜索深度",
        "search_depth_tier",
        settings["search_depth_tier"] if recorded else None,
        "search_depth_tier" if recorded else None,
        "run_options",
        origin="input",
        present=recorded,
    )


def _experiments(source, packet):
    projection = _Projection(source)
    projection.declare("algorithm", "algorithm", "schedule_config", source.available)
    if not source.available:
        return projection
    projection.declare("algorithm", "archived_settings", "schedule_config", True)
    projection.declare("algorithm", "run_options", None, True)
    projection.declare("algorithm", "candidate_artifact", None, True)
    cfg = source.schedule_config
    for key in _CONFIG_KEYS:
        value, path = cfg[key]
        projection.add("algorithm", "archived_settings", "排产算法设置", key, value, path, "archived_settings")
    _run_options(projection, packet)
    # A trial and a run without a saved result have no chosen candidate.
    artifact = source.artifact
    if artifact is not None:
        for key in _CHOSEN_KEYS:
            projection.add(
                "algorithm",
                "chosen",
                "实际所选方案参数",
                key,
                artifact[key],
                "candidate.artifact." + key,
                "candidate_artifact",
            )
        for key, value in artifact["used_params"].items():
            # Only scalar strategy parameters become comparison rows.
            if type(value) in (str, int, float, bool) or value is None:
                projection.add(
                    "algorithm",
                    "used_params",
                    "排产规则参数",
                    key,
                    value,
                    "candidate.artifact.used_params." + key,
                    "candidate_artifact",
                    nullable=True,
                )
    return projection


def prepare_history_condition_source(packet):
    """Prepare the saved source independently of the window; experimental settings and objective build on demand."""
    return {
        "source": ConditionSource(packet),
        "packet": packet,
        "production": None,
        "configurations": None,
        "objective": None,
    }


def ensure_history_objective(prepared):
    """Compute and cache the saved objective once on demand without building configuration rows."""
    if prepared["objective"] is None:
        prepared["objective"] = saved_objective(prepared["packet"])
    return prepared["objective"]


def ensure_history_configurations(prepared):
    """Compute and cache experimental settings and objective once on demand."""
    if prepared["configurations"] is None:
        prepared["configurations"] = _experiments(prepared["source"], prepared["packet"])
    return prepared["configurations"], ensure_history_objective(prepared)


def _ensure_production(prepared):
    """Compute and cache the saved source's window-independent conditions (``production_conditions``) once."""
    if prepared["production"] is None:
        prepared["production"] = production_conditions(prepared["source"])
    return prepared["production"]


def _project_window_conditions(
    projection: _ConditionProjection,
    resources,
    known: bool,
    window: Optional[LocalWindow],
    consulted_actual_keys,
) -> None:
    if projection.source.available:
        _calendar(projection, resources, known, window)
        _outside_facts(projection, _resource_refs(resources), consulted_actual_keys)


def _window_conditions(prepared, window: Optional[LocalWindow], consulted_actual_keys) -> _Projection:
    """One saved source's window-dependent conditions: its calendar in ``window`` and its outside actuals, the
    protecting ones and the ones the comparison's changeover scans of ``window`` consulted (``consulted_actual_keys``)."""
    _, resources, known = _ensure_production(prepared)
    projection = _Projection(prepared["source"])
    _project_window_conditions(projection, resources, known, window, consulted_actual_keys)
    return projection


def prepare_history_condition_side(prepared, window: Optional[LocalWindow], *, consulted_actual_keys):
    """Project one saved source's production conditions for the actual comparison window: the window-independent
    conditions with that window's own (``_window_conditions``); an outside group there replaces its protecting
    subset."""
    window_part = _window_conditions(prepared, window, consulted_actual_keys)
    baseline = prepared["production"][0]
    conditions = _Projection(prepared["source"])
    conditions.rows = {**baseline.rows, **window_part.rows}
    conditions.facts = {**baseline.facts, **window_part.facts}
    conditions.families = {**baseline.families, **window_part.families}
    conditions.category_bases = {**baseline.category_bases, **window_part.category_bases}
    conditions.category_unknowns = {**baseline.category_unknowns, **window_part.category_unknowns}
    return {
        "prepared": prepared,
        "conditions": conditions,
    }


def objective_comparison_state(previous, current):
    if "unknown" in (previous["state"], current["state"]):
        return "unknown"
    return "equal" if previous["value"] == current["value"] else "different"


def _condition_token(value):
    """A compared value as a type-tagged, hashable and ordered tuple: ``0``, booleans, null and equal integral numbers
    keep their meaning (``1`` and ``1.0`` are one value, ``True`` another); encoded only at the digest's end."""
    if value is None:
        return ("null",)
    value_type = type(value)
    if value_type is bool:
        return ("bool", value)
    if value_type is int:
        return ("num_int", str(value))
    if value_type is float:
        if value.is_integer():
            return ("num_int", str(int(value)))
        return ("num_float", repr(value))
    if value_type is str:
        return ("str", value)
    if isinstance(value, (list, tuple)):
        return ("list", tuple(_condition_token(item) for item in value))
    if isinstance(value, dict):
        return ("dict", tuple((str(key), _condition_token(item)) for key, item in sorted(value.items())))
    return ("other", f"{value_type.__qualname__}:{value!r}")


_DIGEST_CHUNK_SIZE = 512


def _iter_digest_json_chunks(projection: _DigestProjection) -> Iterator[bytes]:
    """Yield UTF-8 bytes identical to ``canonical_json(items).encode('utf-8')`` in fixed-size chunks."""
    if not projection.rows and not projection.facts:
        yield b"[]"
        return
    yield b"["
    chunk: List[Any] = []
    emitted = False

    def flush() -> Iterator[bytes]:
        nonlocal emitted
        if emitted:
            yield b","
        yield canonical_json(chunk)[1:-1].encode("utf-8")
        chunk.clear()
        emitted = True

    for (category, entity, field), row in sorted(projection.rows.items()):
        chunk.append([category, entity, field, row[2], _condition_token(row[1])])
        if len(chunk) >= _DIGEST_CHUNK_SIZE:
            yield from flush()
    # 报工事实没有单侧身份：按每组物理值连同重数生成，与对比先按物理值一一抵消同一口径。
    for (category, group), facts in sorted(projection.facts.items()):
        chunk.append([category, group, sorted(token for _, token in facts)])
        if len(chunk) >= _DIGEST_CHUNK_SIZE:
            yield from flush()
    if chunk:
        yield from flush()
    yield b"]"


def projection_condition_digest(projection: _DigestProjection):
    if not all(projection.families.values()):
        return None
    if any(not row[0] for row in projection.rows.values()):
        return None
    if not all(all_known for facts in projection.facts.values() for all_known, _ in facts):
        return None
    hasher = hashlib.blake2b(digest_size=16)
    for piece in _iter_digest_json_chunks(projection):
        hasher.update(piece)
    return hasher.hexdigest()


def extract_entry_condition_digests(packet: Union[RunPacket, TrialPacket], window: LocalWindow):
    """A history entry's objective and two condition digests: its window-independent conditions, and its own default
    window's conditions (``_window_conditions``, what ``prepare_history_condition_side`` adds for that window). The
    writer holds no changeover scan, and a comparison reads every outside positive segment either side's scan consults:
    while the window-independent digest is unknown or an outside segment protects nothing, that window's digest cannot
    decide a comparison, its conditions are not projected (no calendar frame) and its comparison projects in full."""
    source = ConditionSource(packet)
    baseline = _DigestProjection(source)
    resources, known = _project_production_conditions(baseline)
    static = projection_condition_digest(baseline)
    del baseline
    if static is None or window_dependent_outside(source, _resource_refs(resources)):
        return saved_objective(packet), static, None
    window_projection = _DigestProjection(source)
    _project_window_conditions(window_projection, resources, known, window, frozenset())
    return saved_objective(packet), static, projection_condition_digest(window_projection)


def compare_history_configurations(before, after):
    before_configurations, previous = ensure_history_configurations(before)
    after_configurations, current = ensure_history_configurations(after)
    configurations = _compare(before_configurations, after_configurations, (("algorithm", "排产算法设置"),))
    objective_state = objective_comparison_state(previous, current)
    objective = {
        "category": "algorithm",
        "entity": {"key": "objective", "label": "优化目标"},
        "state": objective_state,
        "field": "objective",
        "before": previous,
        "after": current,
    }
    return configurations, objective


def analyze_prepared_history_conditions(before, after):
    """Analyze prepared sides without materializing full production condition rows."""
    cond_analysis = _analyze_comparison(before["conditions"], after["conditions"], _CATEGORIES)
    return before, after, cond_analysis


def materialize_history_conditions(before, after, cond_analysis, *, condition_page, condition_size, all_rows):
    """Materialize the requested page or all rows of production conditions."""
    return _materialize_comparison(
        before["conditions"],
        after["conditions"],
        cond_analysis,
        page=condition_page,
        size=condition_size,
        all_rows=all_rows,
    )
