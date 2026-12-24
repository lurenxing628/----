"""Deterministic business wording for the existing coverage-aware differences, and the one way the recommendation
and the dashboard name each difference's supporting detail targets."""

from collections import Counter, defaultdict
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, Mapping, cast

from core.models.resource_identity import resource_display_label
from core.models.workbench_resource_file import DISPLAY_NAMES
from core.services.workbench.facts.resource_summary import supporting_resource_refs

from .decision_changeovers import changeover_event_drill, changeover_event_ref
from .decision_export_scope import DETAIL_TITLES
from .decision_impact import drill_target

_GROUP_PRIORITY = {"completeness": 0, "delivery": 1, "resources": 2, "preparation": 3, "stability": 4, "time": 5}
# One changeover on a machine: both operations and types with their report segments. The first four fields alone name
# one operation pair changing types, whatever segments it falls on.
_EVENT_IDENTITY = (
    "previous_operation_ref",
    "next_operation_ref",
    "previous_type_ref",
    "next_type_ref",
    "previous_segment_index",
    "next_segment_index",
)


def format_operation_label(labels: Mapping[str, Any]) -> str:
    """Readable operation text ``批次号 · 工序号 工序名（分件 X）`` (no parentheses without piece_id)."""
    step = " ".join(str(v) for v in (labels["sequence"], labels["process_label"]) if v is not None and v != "")
    piece_id = labels["piece_id"]
    piece = f"（分件 {piece_id}）" if piece_id is not None and piece_id != "" else ""
    return " · ".join(part for part in (labels["batch_label"], step + piece) if part)


def _resource_support_label(source, kind: str, ref: str, name: str) -> str:
    code = source.resource_business_codes((ref,)).get(ref)
    return f"{DISPLAY_NAMES[kind]} · {resource_display_label(code, name)}"


def detail_drill(source, candidate_ref, tab, query):
    """Open ``candidate_ref``'s comparison detail ``tab`` filtered by ``query`` in ``source``'s view context."""
    return {
        "run_ref": source.run["run_ref"],
        "candidate_ref": candidate_ref,
        "selected_candidate_ref": candidate_ref,
        "comparison_mode": source.comparison_mode,
        "reference_candidate_ref": source.reference_ref,
        "range_start": source.scope["range_start"],
        "range_end": source.scope["range_end"],
        "resource_view": source.resource_view,
        "comparison_tab": tab,
        "detail_query": query,
    }


def detail_support(source, candidate_ref, kind, ref, tab, query, *, label: str):
    return {
        "kind": kind,
        "ref": ref,
        "label": label,
        "candidate_ref": candidate_ref,
        "side": "selected",
        "drill": detail_drill(source, candidate_ref, tab, query),
    }


def batch_support(source, candidate_ref, ref):
    """One batch in the batch detail with every delivery state listed."""
    support = detail_support(
        source,
        candidate_ref,
        "batch",
        ref,
        "batches",
        {"batch_ref": ref, "delivery_filter": "all"},
        label=source.batch_label(ref),
    )
    support["drill"]["batch_ref"] = ref
    return support


def resource_supports(source, candidate_ref, definition, delta, before_window, after_window):
    """The resources whose own change moves ``definition`` the way ``delta`` went (``supporting_resource_refs`` over
    the common catalog and ``before_window(ref)`` / ``after_window(ref)``, called only for comparable non-zero
    per-resource differences), each opening its resource detail."""
    kind = definition["key"].split("_", 1)[0]
    names_by_ref = {row["ref"]: row["label"] for row in source.resource_catalog if row["kind"] == kind}
    return [
        detail_support(
            source,
            candidate_ref,
            "resource",
            ref,
            "resources",
            {"resource_kind": kind, "resource_ref": ref},
            label=_resource_support_label(source, kind, ref, names_by_ref[ref]),
        )
        for ref in supporting_resource_refs(source.resource_catalog, before_window, after_window, definition, delta)
    ]


def operation_support(source, candidate_ref, ref, *, row_ref, task_bounds, batch_ref, before):
    """One operation's gantt location on the side holding its arrangement (``before``: the reference), its task
    widening the window (``drill_target``); callers name no closed-out operation on the candidate's side."""
    # operations excludes unavailable baselines before calling with before=True.
    drill = cast(
        Dict[str, Any],
        drill_target(
            source,
            batch_ref=batch_ref,
            operation_ref=ref,
            before=before,
            window_bounds=source.window_bounds,
            task_bounds=task_bounds,
        ),
    )
    if not before or source.comparison_mode == "admission_official":
        drill["candidate_ref"] = candidate_ref
    drill.update(resource_view=source.resource_view, selected_row_ref=row_ref)
    return {
        "kind": "operation",
        "ref": ref,
        "label": format_operation_label(source.operation_labels((ref,))[ref]),
        "candidate_ref": candidate_ref,
        "side": "reference" if before else "selected",
        "drill": drill,
    }


def _cancelled(events, other, fields):
    """``events`` less, one for one, those whose ``fields`` match one of ``other``'s, earliest first."""
    left = Counter(tuple(event[name] for name in fields) for event in other)
    kept = []
    for event in events:
        key = tuple(event[name] for name in fields)
        if left[key]:
            left[key] -= 1
        else:
            kept.append(event)
    return kept


def _unpaired(target, other):
    """``target``'s events on one machine that ``other``'s there do not account for: the same changeover cancels
    first, then the rest of one operation pair and types one for one."""
    rest = _cancelled(other, target, _EVENT_IDENTITY)
    return _cancelled(_cancelled(target, other, _EVENT_IDENTITY), rest, _EVENT_IDENTITY[:4])


def _event_order(event):
    segment = event["next_segment_index"]
    return (
        event["next_start"],
        event["machine_ref"],
        event["next_operation_ref"],
        event["next_row_ref"],
        -1 if segment is None else segment,
    )


def _by_machine(events):
    machines = defaultdict(list)
    for event in events:
        machines[event["machine_ref"]].append(event)
    return machines


def changeover_supports(source, candidate_ref, definition, delta, events, bounds):
    """The changeovers behind a non-zero comparable ``delta`` of ``definition`` (``type_changeover_count`` or
    ``changed_machine_count``) between the two sides' events of one window, ``events(side)`` (``"reference"`` /
    ``"selected"``) read only then: an increase points at the selected side, a decrease at the reference.

    A type-count change names up to three of the events left, once both sides' same changeovers cancel
    (``_unpaired``), on the machines whose own count moved that way, each at its next operation's gantt location with
    the task bounds ``bounds(side, operation_refs)`` gives; a machine-count change opens the changeover details of up
    to three machines changing over on that side alone. Anything else names none: the caller lists the collection."""
    if delta["state"] != "comparable" or delta["value"] == 0:
        return []
    side = "selected" if delta["value"] > 0 else "reference"
    reference, selected = (_by_machine(events(name)) for name in ("reference", "selected"))
    target, other = (selected, reference) if side == "selected" else (reference, selected)
    if definition["key"] == "changed_machine_count":
        return [
            detail_support(
                source,
                candidate_ref,
                "resource",
                ref,
                "changeovers",
                {"machine_ref": ref, "event_side": side},
                label=_resource_support_label(source, "machine", ref, target[ref][0]["machine_label"]),
            )
            for ref in sorted(set(target) - set(other))[:3]
        ]
    rows = sorted(
        (
            event
            for ref, values in target.items()
            if len(values) > len(other.get(ref, []))
            for event in _unpaired(values, other.get(ref, []))
        ),
        key=_event_order,
    )[:3]
    next_refs = list(dict.fromkeys(row["next_operation_ref"] for row in rows))
    found = bounds(side, next_refs)
    machine_codes = source.resource_business_codes({row["machine_ref"] for row in rows})
    op_labels = source.operation_labels(next_refs)
    return [
        {
            "kind": "changeover",
            "ref": changeover_event_ref(side, row),
            "label": (
                f"{resource_display_label(machine_codes.get(row['machine_ref']), row['machine_label'])}："
                f"{format_operation_label(op_labels[row['next_operation_ref']])}"
            ),
            "candidate_ref": candidate_ref,
            "side": side,
            "drill": changeover_event_drill(
                source,
                row,
                prefix="next",
                side=side,
                candidate_ref=candidate_ref,
                batch_ref=source.operation_batch_ref(row["next_operation_ref"]),
                operation_ref=row["next_operation_ref"],
                row_ref=row["next_row_ref"],
                window_bounds=source.window_bounds,
                task_bounds=found[row["next_operation_ref"]],
            ),
        }
        for row in rows
    ]


def collection_support(source, candidate_ref, definition):
    """The whole detail collection of ``definition``, a resource metric's narrowed to its resource kind."""
    group = definition["group"]
    tab = (
        "changeovers"
        if definition["source"] == "archived_changeover_events"
        else "batches"
        if group in ("delivery", "completeness")
        else "resources"
        if group == "resources"
        else "preparation"
        if group == "preparation"
        else "operations"
    )
    query = {"resource_kind": definition["key"].split("_", 1)[0]} if group == "resources" else {}
    label = (
        f"{DETAIL_TITLES['resources']}（{DISPLAY_NAMES[query['resource_kind']]}）"
        if tab == "resources"
        else DETAIL_TITLES[tab]
    )
    return detail_support(source, candidate_ref, "collection", None, tab, query, label=label)


def _number(value, unit, precision):
    """差值说明里紧跟“增加 / 减少”的数，与页面差值格（``RunDecisionMetrics.jsx`` 的 ``deltaText``）同一规则、同一拼法：
    取原始差值的绝对值，百分数乘 100 成百分点（不经下载用的 ``percent_number``）；按显示位数四舍五入、半位向远离零进位，
    千位分组，只去小数部分的尾零，数前空一格；非零值舍入后为零写“不到 ”加最小步长，紧贴动词。调用方只对非零差值取数。"""
    step = Decimal(1).scaleb(-precision)
    magnitude = Decimal(str(abs(value) * 100 if unit == "%" else abs(value))).quantize(step, rounding=ROUND_HALF_UP)
    if not magnitude:
        return "不到 " + str(step)
    text = format(magnitude, ",f")
    return " " + (text.rstrip("0").rstrip(".") if precision else text)


def _change(label, value, unit, precision):
    """“〈指标名〉增加 / 减少 N〈单位〉。”，百分数的单位写“个百分点”。调用方只对非零差值取句。"""
    return (
        label
        + ("减少" if value < 0 else "增加")
        + _number(value, unit, precision)
        + " "
        + ("个百分点" if unit == "%" else unit)
        + "。"
    )


def tradeoff_entry(definition, delta, *, scope, supporting_refs, compared_batch_refs):
    """Keep different coverage and missing values visible; never rank units together.

    ``delta`` carries ``metric_delta``'s seven keys (a comparable difference, and a work-demand difference over
    different coverage from ``preparation_delta``, always has a number; each side's own state goes out with it) and an
    optional ``reason``. ``compared_batch_refs`` is the sorted common completed set (empty for non-delivery metrics);
    ``supporting_refs`` holds at most three drill targets.

    A work-demand difference over different coverage only proves that the two sides counted different operations, so
    its sentence states that and the actual change; it points to the details only when the supports name the
    recommended candidate's remaining operations (kind ``preparation``), not when they are the bare collection entry."""
    state, value = delta["state"], delta["value"]
    reason = delta.get("reason")
    label, unit, precision, source = (
        definition["label"],
        definition["unit"],
        definition["precision"],
        definition["source"],
    )
    if state == "different_coverage" and source == "runtime_operation_effort":
        text = "两侧计入的工序不同，" + (
            label + "的工时合计相同。" if value == 0 else _change(label, value, unit, precision)
        )
        if any(ref["kind"] == "preparation" for ref in supporting_refs):
            text += "推荐方案未安排工序及已保存的工时见明细。"
    elif state == "different_coverage":
        text = label + "的两侧评价范围不同，按各自范围列出。"
    elif state == "unavailable":
        text = label + "：" + reason["message"] if reason else label + "缺少可比较的保存数值。"
    elif state == "not_applicable":
        text = label + "：" + reason["message"] if reason else label + "在当前范围不适用。"
    elif value == 0:
        text = label + "与对比基准相同。"
    else:
        text = _change(label, value, unit, precision)
    return {
        "metric_key": definition["key"],
        "label": label,
        "unit": unit,
        "precision": precision,
        **{
            key: delta[key]
            for key in (
                "value",
                "reference_value",
                "selected_value",
                "state",
                "direction",
                "reference_state",
                "selected_state",
            )
        },
        "scope": scope,
        "source": source,
        "metric_version": definition["metric_version"],
        "reason": reason,
        "text": text,
        "compared_batch_count": len(compared_batch_refs),
        "sample_compared_batch_refs": compared_batch_refs[:3],
        "supporting_refs": supporting_refs,
    }


def aggregate_tradeoffs(entries, definitions):
    order = {row["key"]: (_GROUP_PRIORITY[row["group"]], index) for index, row in enumerate(definitions)}
    eligible = sorted(entries, key=lambda row: order[row["metric_key"]])
    # The actual event metric is the primary business cost. The optimizer's
    # full-span statistic stays in all differences with its own source label.
    has_actual = any(
        row["metric_key"] == "type_changeover_count" and row["direction"] in ("better", "worse") for row in entries
    )
    main = [row for row in eligible if not (has_actual and row["metric_key"] == "changeover_count")]
    return {
        "benefits": [row for row in main if row["direction"] == "better"][:3],
        "costs": [row for row in main if row["direction"] == "worse"][:3],
        "all_differences": entries,
    }
