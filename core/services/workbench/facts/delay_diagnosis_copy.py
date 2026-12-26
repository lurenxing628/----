"""Unified Chinese projection for delay diagnosis across all carriers and exports.

Every visible label complies with tools/ui_copy_glossary.json and keeps 48-char permanent
refs isolated inside ``references``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from core.infrastructure.wire_codec import (
    DELAY_EVIDENCE_CALENDAR_UNKNOWN,
    DELAY_EVIDENCE_GATE_FIXED,
    DELAY_EVIDENCE_GATE_MATERIAL,
    DELAY_EVIDENCE_GATE_PAUSE,
    DELAY_EVIDENCE_GATE_READY,
    DELAY_EVIDENCE_GATE_UNKNOWN,
    DELAY_EVIDENCE_MACHINE_BUSY,
    DELAY_EVIDENCE_MACHINE_DOWNTIME,
    DELAY_EVIDENCE_NON_WORKING,
    DELAY_EVIDENCE_OCCUPANCY_UNKNOWN,
    DELAY_EVIDENCE_OPERATOR_SATURATED,
    DELAY_EVIDENCE_RESOURCE_INACTIVE,
    DELAY_EVIDENCE_RESOURCE_MISSING,
    DELAY_FOCUS_DOWNTIME,
    DELAY_FOCUS_FINISH,
    DELAY_FOCUS_GATE,
    DELAY_FOCUS_INTEGRITY,
    DELAY_FOCUS_MACHINE,
    DELAY_FOCUS_OPERATOR,
    DELAY_FOCUS_PROCESS,
    DELAY_MISSING_CALENDAR,
    DELAY_MISSING_CAPACITY,
    DELAY_MISSING_DOWNTIME,
    DELAY_MISSING_EFFORT,
    DELAY_MISSING_EXECUTION,
    DELAY_MISSING_OCCUPANCY,
    DELAY_MISSING_RELEASE,
    DELAY_MISSING_TOPOLOGY,
    DELAY_PHASE_ACTUAL_OCCUPIED,
    DELAY_PHASE_CONTINUATION,
    DELAY_PHASE_EXTERNAL_CYCLE,
    DELAY_PHASE_GAP,
    DELAY_PHASE_PLANNED_CALENDAR_UNKNOWN,
    DELAY_PHASE_PLANNED_NON_WORKING,
    DELAY_PHASE_PLANNED_WORKING,
    DELAY_PHASE_UNRESOLVED,
    DELAY_PROOF_INSUFFICIENT_BEFORE_BARRIER,
    DELAY_PROOF_SUFFICIENT_CAPACITY,
    DELAY_ROLE_ACTUAL,
    DELAY_ROLE_EXTERNAL_ACTUAL,
)
from core.models.duration import HOUR_US, rounded_hours
from core.models.enums import DeferredOperationReason, DeliveryCompletionState, DeliveryRisk, DueState
from core.shared.local_datetime import format_local_datetime, us_to_datetime

from .delay_diagnosis_nav import build_check_targets

if TYPE_CHECKING:
    from .delay_diagnosis import DelayArrangementMeta, DelayNodeSpec, DelaySegmentResources

MINUTE_US = 60_000_000
TIED_PATH_SATURATION = 0xFFFFFFFF

PHASE_SPECS: Dict[int, Tuple[str, str]] = {
    DELAY_PHASE_GAP: ("gap", "工序前后或工序内间隔"),
    DELAY_PHASE_PLANNED_WORKING: ("planned_working", "计划加工时段"),
    DELAY_PHASE_PLANNED_NON_WORKING: ("planned_non_working", "计划跨休息时段"),
    DELAY_PHASE_PLANNED_CALENDAR_UNKNOWN: ("planned_calendar_unknown", "班次不明的计划时段"),
    DELAY_PHASE_ACTUAL_OCCUPIED: ("actual_occupied", "实际报工占用"),
    DELAY_PHASE_CONTINUATION: ("continuation", "在加工继续占机"),
    DELAY_PHASE_EXTERNAL_CYCLE: ("external_cycle", "外协周期"),
    DELAY_PHASE_UNRESOLVED: ("unresolved", "暂时无法分清的时段"),
}

CONFIRMED_EVIDENCE_SPECS: Tuple[Tuple[int, str, str], ...] = (
    (DELAY_EVIDENCE_GATE_READY, "gate_ready", "未到齐套日期"),
    (DELAY_EVIDENCE_GATE_MATERIAL, "gate_material", "本序物料未到齐"),
    (DELAY_EVIDENCE_GATE_PAUSE, "gate_pause", "暂停后未到可重排时间"),
    (DELAY_EVIDENCE_GATE_FIXED, "gate_fixed", "固定前序尚未完工"),
    (DELAY_EVIDENCE_MACHINE_DOWNTIME, "machine_downtime", "设备停机"),
    (DELAY_EVIDENCE_MACHINE_BUSY, "machine_busy", "设备有其他安排"),
    (DELAY_EVIDENCE_OPERATOR_SATURATED, "operator_saturated", "人员同时看机已满"),
    (DELAY_EVIDENCE_RESOURCE_INACTIVE, "resource_inactive", "设备或人员已停用"),
    (DELAY_EVIDENCE_NON_WORKING, "non_working", "班次不允许加工"),
)

UNKNOWN_EVIDENCE_SPECS: Tuple[Tuple[int, str, str], ...] = (
    (DELAY_EVIDENCE_CALENDAR_UNKNOWN, "calendar_unknown", "班次资料不足"),
    (DELAY_EVIDENCE_OCCUPANCY_UNKNOWN, "occupancy_unknown", "占用记录不全"),
    (DELAY_EVIDENCE_GATE_UNKNOWN, "gate_unknown", "可开工时间待确认"),
    (DELAY_EVIDENCE_RESOURCE_MISSING, "resource_missing", "设备或人员资料缺失"),
)

MISSING_DOMAIN_SPECS: Tuple[Tuple[int, str, str], ...] = (
    (DELAY_MISSING_TOPOLOGY, "missing_topology", "缺少完整的工艺先后关系资料，部分衔接时段无法拆分。"),
    (DELAY_MISSING_CALENDAR, "missing_calendar", "部分日期缺少班次资料或超出可读取范围，相关时段按班次资料不足单列。"),
    (DELAY_MISSING_DOWNTIME, "missing_downtime", "缺少对应时点的设备停机记录，未按当前停机记录推断。"),
    (DELAY_MISSING_CAPACITY, "missing_capacity", "缺少对应时点的人员同时看机上限资料，未按当前人员设置推断。"),
    (DELAY_MISSING_OCCUPANCY, "missing_occupancy", "缺少完整的同方案其他工序占用记录，未推断资源占用。"),
    (DELAY_MISSING_RELEASE, "missing_release", "缺少可开工时间或齐套放行记录，开排前等待原因待确认。"),
    (DELAY_MISSING_EFFORT, "missing_effort", "缺少对应时点的工序工时资料，未做障碍前工时核算。"),
    (DELAY_MISSING_EXECUTION, "missing_execution", "缺少完整的现场报工记录，实际占用与首开时刻待核对。"),
)

FOCUS_KIND_NAMES: Dict[int, str] = {
    DELAY_FOCUS_FINISH: "finish",
    DELAY_FOCUS_PROCESS: "process",
    DELAY_FOCUS_MACHINE: "machine",
    DELAY_FOCUS_OPERATOR: "operator",
    DELAY_FOCUS_DOWNTIME: "downtime",
    DELAY_FOCUS_GATE: "gate",
    DELAY_FOCUS_INTEGRITY: "integrity",
}

_PUBLIC_DIAGNOSIS_KEYS = (
    "kind",
    "basis",
    "summary",
    "explanation",
    "gap_text",
    "suggestion",
    "confirmed_items",
    "possible_clues",
    "ledger_items",
    "data_gaps",
)


def needs_delay_diagnosis(row: Mapping[str, Any]) -> bool:
    """Whether a delivery row carries a delay, incompleteness, or due-date issue requiring diagnosis."""
    if row["risk"] == DeliveryRisk.OVERDUE.value:
        return True
    if row["due_state"] == DueState.INVALID.value:
        return True
    return row["completion_state"] in (
        DeliveryCompletionState.DEFERRED.value,
        DeliveryCompletionState.INCOMPLETE.value,
        DeliveryCompletionState.UNKNOWN.value,
    )


def format_duration_text(duration_us: int) -> str:
    """Human-readable Chinese duration text; positive sub-minute durations never display as 0.0 hours."""
    if duration_us <= 0:
        return "0 小时"
    if duration_us < MINUTE_US:
        return "不到一分钟"
    return f"{rounded_hours(duration_us, ndigits=2)} 小时"


def _duration_hours(duration_us: int) -> float:
    """Numeric hours without pre-truncating positive sub-minute durations to 0.0."""
    if duration_us <= 0:
        return 0.0
    if duration_us < MINUTE_US:
        return duration_us / HOUR_US
    return rounded_hours(duration_us, ndigits=2)


def format_delay_duration_text(delay_us: int) -> str:
    if delay_us == 0:
        return "已到交期截止时刻，超期时长为零。"
    if 0 < delay_us < MINUTE_US:
        return "超期时长不到一分钟"
    return f"{rounded_hours(delay_us, ndigits=2)} 小时"


def format_us_time(ts_us: int) -> str:
    return format_local_datetime(us_to_datetime(ts_us))


def _ref_entry(label: str, value: Optional[str]) -> Optional[Dict[str, str]]:
    if not value:
        return None
    return {"label": label, "value": value}


def _collect_refs(*pairs: Tuple[str, Optional[str]]) -> List[Dict[str, str]]:
    refs: List[Dict[str, str]] = []
    seen = set()
    for label, value in pairs:
        entry = _ref_entry(label, value)
        if entry is None:
            continue
        key = (label, entry["value"])
        if key not in seen:
            seen.add(key)
            refs.append(entry)
    return refs


def _make_item(
    code: str,
    label: str,
    detail: str,
    *,
    duration_us: Optional[int] = None,
    references: Optional[Sequence[Dict[str, str]]] = None,
) -> Dict[str, Any]:
    return {
        "code": code,
        "label": label,
        "detail": detail,
        "duration_hours": None if duration_us is None else _duration_hours(duration_us),
        "duration_text": None if duration_us is None else format_duration_text(duration_us),
        "references": list(references or ()),
    }


def _compose_explanation(confirmed: Sequence[Mapping[str, Any]], clues: Sequence[Mapping[str, Any]]) -> str:
    parts: List[str] = []
    if confirmed:
        confirmed_text = "；".join(item["detail"].rstrip("。") for item in confirmed[:4])
        parts.append("已确认：" + confirmed_text + "。")
    if clues:
        clue_text = "；".join(item["detail"].rstrip("。") for item in clues[:3])
        parts.append("可能线索：" + clue_text + "。")
    return "".join(parts) if parts else "暂无进一步核对明细。"


def _compose_gap_text(gaps: Sequence[Mapping[str, Any]]) -> str:
    if not gaps:
        return "无"
    return "；".join(item["message"].rstrip("。") for item in gaps) + "。"


def _assemble_stored_diagnosis(
    *,
    kind: str,
    basis: str,
    summary: str,
    confirmed_items: List[Dict[str, Any]],
    possible_clues: List[Dict[str, Any]],
    ledger_items: List[Dict[str, Any]],
    data_gaps: List[Dict[str, Any]],
    suggestion: str,
    nav_facts: Dict[str, Any],
) -> Dict[str, Any]:
    return {
        "kind": kind,
        "basis": basis,
        "summary": summary,
        "explanation": _compose_explanation(confirmed_items, possible_clues),
        "gap_text": _compose_gap_text(data_gaps),
        "suggestion": suggestion,
        "confirmed_items": confirmed_items,
        "possible_clues": possible_clues,
        "ledger_items": ledger_items,
        "data_gaps": data_gaps,
        "nav_facts": nav_facts,
    }


def attach_check_targets(
    stored: Optional[Mapping[str, Any]],
    *,
    carrier: str,
    nav_context: Mapping[str, Any],
) -> Optional[Dict[str, Any]]:
    """Strip internal nav hints and attach dynamically built ``check_targets`` for ``carrier``."""
    if stored is None:
        return None
    public = {key: stored[key] for key in _PUBLIC_DIAGNOSIS_KEYS}
    public["check_targets"] = build_check_targets(
        stored["nav_facts"],
        carrier=carrier,
        kind=stored["kind"],
        nav_context=nav_context,
    )
    return public


def build_legacy_unrecorded_diagnosis(
    *,
    basis: str,
    batch_ref: Optional[str],
) -> Dict[str, Any]:
    return _assemble_stored_diagnosis(
        kind="legacy_unrecorded",
        basis=basis,
        summary="这次排产未保存超期分析。",
        confirmed_items=[],
        possible_clues=[],
        ledger_items=[],
        data_gaps=[{"code": "legacy_unrecorded", "message": "历史排产记录未保存超期分析，无法补算当时的过程明细。"}],
        suggestion="如需查看详细核对依据，请重新执行排产或到正式计划核对。",
        nav_facts={"batch_ref": batch_ref, "focuses": []},
    )


def admit_public_delay_diagnosis(
    delivery_row: Mapping[str, Any],
    *,
    basis: str,
    carrier: str,
    nav_context: Mapping[str, Any],
) -> Optional[Dict[str, Any]]:
    """Admit a delivery row's ``delay_diagnosis`` for public output (never persists ``check_targets``).

    Live producers always write the ``delay_diagnosis`` key; a persisted historical row needing diagnosis
    without that key (or with ``None``) degrades honestly to ``legacy_unrecorded``.
    """
    if not needs_delay_diagnosis(delivery_row):
        return None
    raw = delivery_row.get("delay_diagnosis")
    if raw is None:
        stored = build_legacy_unrecorded_diagnosis(basis=basis, batch_ref=delivery_row["batch_ref"])
        return attach_check_targets(stored, carrier=carrier, nav_context=nav_context)
    return attach_check_targets(raw, carrier=carrier, nav_context=nav_context)


_ACTUAL_OVERDUE_BASIS_TEXT: Dict[str, str] = {
    "fixed": "按现场报工确认完工（已报完工固定）",
    "live": "按现场报工确认整批完工",
    "closed_out": "按现场报工确认整批完工（已结案退出）",
}


def build_actual_overdue_diagnosis(
    *,
    basis: str,
    delay_us: int,
    finish_text: Optional[str],
    actual_basis: str,
    batch_ref: Optional[str],
    focus_ops: Sequence[Mapping[str, Any]] = (),
) -> Dict[str, Any]:
    if delay_us == 0:
        summary = "报工确认完工已到交期截止时刻，超期时长为零。"
    elif 0 < delay_us < MINUTE_US:
        summary = "报工确认完工实际超期，超期时长不到一分钟。"
    else:
        summary = f"报工确认完工实际超期 {format_duration_text(delay_us)}。"
    detail = _ACTUAL_OVERDUE_BASIS_TEXT[actual_basis]
    if finish_text:
        detail += f"，完工时间 {finish_text.replace('T', ' ')}"
    detail += "。"
    focus_labels: List[str] = []
    seen_labels = set()
    ref_pairs: List[Tuple[str, Optional[str]]] = [("批次编号", batch_ref)]
    focuses: List[Dict[str, Any]] = []
    for op in focus_ops[:3]:
        op_label = op["label"]
        if op_label and op_label not in seen_labels:
            seen_labels.add(op_label)
            focus_labels.append(op_label)
        op_ref = op["operation_ref"]
        report_ref = op["report_ref"]
        ref_pairs.append(("工序编号", op_ref))
        ref_pairs.append(("报工编号", report_ref))
        focuses.append(
            {
                "focus_kind": "actual",
                "is_actual": True,
                "is_external": False,
                "label": op_label,
                "operation_ref": op_ref,
                "task_ref": op["task_ref"],
                "row_ref": None,
                "report_ref": report_ref,
            }
        )
    if focus_labels:
        detail += "最晚完工工序为" + "、".join(focus_labels) + "。"
    refs = _collect_refs(*ref_pairs)
    confirmed = [
        _make_item(
            "actual_completion_overdue",
            "按实际报工确认超期",
            detail,
            duration_us=delay_us,
            references=refs,
        )
    ]
    return _assemble_stored_diagnosis(
        kind="actual_overdue",
        basis=basis,
        summary=summary,
        confirmed_items=confirmed,
        possible_clues=[],
        ledger_items=[],
        data_gaps=[],
        suggestion="建议到现场实际甘特或现场记录核对报工时间与偏差。",
        nav_facts={"batch_ref": batch_ref, "focuses": focuses},
    )


def build_due_changed_planned_overdue_diagnosis(
    *,
    delay_us: int,
    finish_time: Optional[str],
    due_date: str,
    batch_ref: str,
) -> Dict[str, Any]:
    """Build report-live planned-overdue diagnosis when live due date differs from published plan."""
    duration_text = format_delay_duration_text(delay_us)
    summary = (
        duration_text
        if delay_us == 0
        else f"按当前批次交期核对预计超期，{duration_text}。"
        if delay_us < MINUTE_US
        else f"按当前批次交期核对预计超期 {duration_text}。"
    )
    detail = f"当前正式计划完工时间 {finish_time or '未知'} 晚于当前交期 {due_date}。"
    gap_msg = "当前交期与正式计划发布时的交期不一致，未按历史发布交期复用过程明细。"
    return _assemble_stored_diagnosis(
        kind="planned_overdue",
        basis="report_live",
        summary=summary,
        confirmed_items=[
            _make_item(
                "report_live_planned_overdue",
                "按当前交期预计超期",
                detail,
                duration_us=delay_us,
                references=_collect_refs(("批次编号", batch_ref)),
            )
        ],
        possible_clues=[],
        ledger_items=[],
        data_gaps=[{"code": "due_date_changed_since_publish", "message": gap_msg}],
        suggestion="建议先在正式计划甘特核对该批次完工工序，或到批次管理确认交期。",
        nav_facts={"batch_ref": batch_ref, "focuses": []},
    )


@dataclass(frozen=True)
class _DeferredFlags:
    after_window: bool
    not_ready: bool
    scheduled_in_window: bool
    unconfirmed: bool
    now_ready: bool
    unknown: bool


def _deferred_op_name(op: Mapping[str, Any]) -> str:
    mat_date = op.get("material_ready_date")
    return f"{op['label']}（预计 {mat_date} 到齐）" if mat_date else op["label"]


def _build_deferred_items(
    deferred_ops: Sequence[Mapping[str, Any]],
    deferred_count: int,
    batch_ref: Optional[str],
) -> Tuple[List[Dict[str, Any]], _DeferredFlags]:
    """Build confirmed items distinguishing ``material_after_window``, ``material_not_ready``,
    ``material_scheduled_in_window``, ``material_readiness_unconfirmed``, ``source_deferred_now_ready``,
    and neutral ``material_deferred``."""
    items: List[Dict[str, Any]] = []
    after_window = [
        op for op in deferred_ops if op.get("reason") == DeferredOperationReason.MATERIAL_AFTER_WINDOW.value
    ]
    not_ready = [op for op in deferred_ops if op.get("reason") == DeferredOperationReason.MATERIAL_NOT_READY.value]
    in_window = [op for op in deferred_ops if op.get("reason") == "material_scheduled_in_window"]
    unconfirmed = [op for op in deferred_ops if op.get("reason") == "material_readiness_unconfirmed"]
    now_ready = [op for op in deferred_ops if op.get("reason") == "source_deferred_now_ready"]
    known_reasons = (
        DeferredOperationReason.MATERIAL_AFTER_WINDOW.value,
        DeferredOperationReason.MATERIAL_NOT_READY.value,
        "material_scheduled_in_window",
        "material_readiness_unconfirmed",
        "source_deferred_now_ready",
    )
    unknown_reason = [op for op in deferred_ops if op.get("reason") not in known_reasons]
    if after_window:
        names = "、".join(_deferred_op_name(op) for op in after_window[:3])
        refs = _collect_refs(
            ("批次编号", batch_ref), *(("工序编号", op.get("operation_ref")) for op in after_window[:3])
        )
        items.append(
            _make_item(
                "material_after_window",
                "物料到齐晚于排产范围",
                f"有 {len(after_window)} 道工序物料到齐时间晚于本次排产范围（含 {names}）。",
                references=refs,
            )
        )
    if not_ready:
        names = "、".join(op["label"] for op in not_ready[:3])
        refs = _collect_refs(("批次编号", batch_ref), *(("工序编号", op.get("operation_ref")) for op in not_ready[:3]))
        items.append(
            _make_item(
                "material_not_ready",
                "因物料未齐暂未安排",
                f"有 {len(not_ready)} 道工序因物料未齐暂未安排（含 {names}）。",
                references=refs,
            )
        )
    if in_window:
        names = "、".join(_deferred_op_name(op) for op in in_window[:3])
        refs = _collect_refs(("批次编号", batch_ref), *(("工序编号", op.get("operation_ref")) for op in in_window[:3]))
        items.append(
            _make_item(
                "material_scheduled_in_window",
                "物料预计排产范围内到齐",
                f"有 {len(in_window)} 道工序在来源计划中因待料未安排，物料预计在排产范围内到齐（含 {names}）。",
                references=refs,
            )
        )
    if unconfirmed:
        names = "、".join(op["label"] for op in unconfirmed[:3])
        refs = _collect_refs(
            ("批次编号", batch_ref), *(("工序编号", op.get("operation_ref")) for op in unconfirmed[:3])
        )
        items.append(
            _make_item(
                "material_readiness_unconfirmed",
                "物料齐套待确认",
                f"有 {len(unconfirmed)} 道工序在来源计划中因待料未安排，当前物料齐套资料待复核确认（含 {names}）。",
                references=refs,
            )
        )
    if now_ready:
        names = "、".join(op["label"] for op in now_ready[:3])
        refs = _collect_refs(("批次编号", batch_ref), *(("工序编号", op.get("operation_ref")) for op in now_ready[:3]))
        items.append(
            _make_item(
                "source_deferred_now_ready",
                "来源待料现已到齐",
                f"有 {len(now_ready)} 道工序在来源计划中因待料未安排，现场物料现已到齐，请重新排产（含 {names}）。",
                references=refs,
            )
        )
    if unknown_reason:
        names = "、".join(op["label"] for op in unknown_reason[:3])
        refs = _collect_refs(
            ("批次编号", batch_ref), *(("工序编号", op.get("operation_ref")) for op in unknown_reason[:3])
        )
        items.append(
            _make_item(
                "material_deferred",
                "因待料暂未安排",
                f"有 {len(unknown_reason)} 道工序因待料暂未安排（含 {names}）。",
                references=refs,
            )
        )
    if not items and deferred_count > 0:
        items.append(
            _make_item(
                "material_deferred",
                "因待料暂未安排",
                f"有 {deferred_count} 道工序因待料暂未安排。",
                references=_collect_refs(("批次编号", batch_ref)),
            )
        )
    flags = _DeferredFlags(
        after_window=bool(after_window),
        not_ready=bool(not_ready),
        scheduled_in_window=bool(in_window),
        unconfirmed=bool(unconfirmed),
        now_ready=bool(now_ready),
        unknown=bool(unknown_reason),
    )
    return items, flags


def _deferred_summary(deferred_count: int, flags: _DeferredFlags) -> str:
    if flags.now_ready and not (
        flags.after_window or flags.not_ready or flags.scheduled_in_window or flags.unconfirmed or flags.unknown
    ):
        return f"本批有 {deferred_count} 道工序在来源计划中因待料未安排，现场物料现已到齐，请重新排产。"
    if flags.scheduled_in_window and not (
        flags.after_window or flags.not_ready or flags.now_ready or flags.unconfirmed or flags.unknown
    ):
        return f"本批有 {deferred_count} 道工序在来源计划中因待料未安排，物料预计在排产范围内到齐，到齐后可重新排产。"
    if flags.unconfirmed and not (
        flags.after_window or flags.not_ready or flags.now_ready or flags.scheduled_in_window or flags.unknown
    ):
        return f"本批有 {deferred_count} 道工序在来源计划中因待料未安排，当前物料齐套状态待确认，暂无法核算整批完工。"
    if flags.after_window and not (
        flags.not_ready or flags.now_ready or flags.scheduled_in_window or flags.unconfirmed or flags.unknown
    ):
        return f"本批有 {deferred_count} 道工序物料到齐时间晚于排产范围，暂无法核算整批完工。"
    if flags.not_ready and not (
        flags.after_window or flags.now_ready or flags.scheduled_in_window or flags.unconfirmed or flags.unknown
    ):
        return f"本批有 {deferred_count} 道工序因物料未齐暂未安排，暂无法核算整批完工。"
    if (
        flags.now_ready
        and flags.scheduled_in_window
        and not (flags.after_window or flags.not_ready or flags.unconfirmed or flags.unknown)
    ):
        return f"本批有 {deferred_count} 道工序在来源计划中因待料未安排，部分现场已到齐、部分预计在排产范围内到齐，请结合到齐时间重新排产。"
    if (
        flags.after_window
        and flags.not_ready
        and not (flags.scheduled_in_window or flags.unconfirmed or flags.now_ready or flags.unknown)
    ):
        return f"本批有 {deferred_count} 道工序因物料未齐或到齐晚于排产范围暂未安排，暂无法核算整批完工。"
    parts: List[str] = []
    if flags.not_ready:
        parts.append("部分物料未齐")
    if flags.after_window:
        parts.append("部分到齐晚于排产范围")
    if flags.unconfirmed:
        parts.append("部分齐套状态待确认")
    if flags.scheduled_in_window:
        parts.append("部分预计排产范围内到齐")
    if flags.now_ready:
        parts.append("部分现场已到齐")
    if len(parts) >= 2:
        return f"本批有 {deferred_count} 道工序在来源计划中因待料未安排（{'，'.join(parts)}），暂无法核算整批完工。"
    return f"本批有 {deferred_count} 道工序因待料暂未安排，暂无法核算整批完工。"


def _deferred_suggestion(flags: _DeferredFlags, has_any_deferred: bool) -> str:
    if flags.now_ready and not (
        flags.after_window or flags.not_ready or flags.scheduled_in_window or flags.unconfirmed or flags.unknown
    ):
        return "现场物料已到齐，建议重新执行排产将该工序纳入计划。"
    if flags.scheduled_in_window and not (flags.after_window or flags.not_ready or flags.unconfirmed or flags.unknown):
        return "物料预计在排产范围内到齐，建议核对到料时间并在到齐后重新执行排产。"
    if flags.unconfirmed and not (flags.after_window or flags.not_ready):
        return "建议先到批次管理复核物料齐套资料。"
    if flags.after_window and flags.not_ready:
        return "建议先核对未到齐物料并评估调整排产日期范围。"
    if flags.after_window:
        return "建议核对物料预计到齐时间，并评估调整排产日期范围。"
    if flags.not_ready or flags.unconfirmed or has_any_deferred:
        return "建议先核对待料工序与物料到料计划。"
    return "建议先核对未安排工序与设备、人员资源条件。"


def build_unscheduled_overdue_diagnosis(
    *,
    basis: str,
    delay_us: int,
    as_of_text: str,
    batch_ref: Optional[str],
    missing_operation_breakdown: bool = False,
) -> Dict[str, Any]:
    if delay_us == 0:
        summary = f"截至 {as_of_text} 尚未排齐，已到交期截止时刻，超期时长为零。"
    elif 0 < delay_us < MINUTE_US:
        summary = f"截至 {as_of_text} 尚未排齐，超期时长不到一分钟。"
    else:
        summary = f"截至 {as_of_text} 尚未排齐，已超期 {format_duration_text(delay_us)}。"
    confirmed = [
        _make_item(
            "unscheduled_overdue",
            "整批尚未排齐",
            f"截至 {as_of_text} 本批未全部排入当前正式计划。",
            duration_us=delay_us,
            references=_collect_refs(("批次编号", batch_ref)),
        )
    ]
    gaps = (
        [{"code": "missing_operation_breakdown", "message": "当前清单仅含批次级状态，缺少逐道工序明细。"}]
        if missing_operation_breakdown
        else []
    )
    return _assemble_stored_diagnosis(
        kind="unscheduled_overdue",
        basis=basis,
        summary=summary,
        confirmed_items=confirmed,
        possible_clues=[],
        ledger_items=[],
        data_gaps=gaps,
        suggestion="建议到正式计划或批次管理核对未安排工序与物料齐套情况。",
        nav_facts={"batch_ref": batch_ref, "focuses": []},
    )


def build_non_kernel_diagnosis(
    row: Mapping[str, Any],
    *,
    basis: str,
    deferred_ops: Sequence[Mapping[str, Any]] = (),
    unplanned_ops: Sequence[Mapping[str, Any]] = (),
    unresolved_reason: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Build diagnosis for invalid_due / incomplete / unresolved rows without kernel gap scan."""
    if not needs_delay_diagnosis(row):
        return None
    batch_ref = row.get("batch_ref")
    due_state = row["due_state"]
    state = row["completion_state"]
    issues = tuple(row.get("issues") or ())

    if due_state == DueState.INVALID.value:
        missing = "due_date_missing" in issues
        code = "due_date_missing" if missing else "due_date_invalid"
        return _assemble_stored_diagnosis(
            kind="invalid_due",
            basis=basis,
            summary="未填写交期，无法判断是否超期。" if missing else "交期填写无效，无法核算超期时长。",
            confirmed_items=[
                _make_item(
                    code,
                    "未填写交期" if missing else "交期无效",
                    "未填写交期，无法核算交期截止时刻。" if missing else "批次交期格式无效，无法核算交期截止时刻。",
                    references=_collect_refs(("批次编号", batch_ref)),
                )
            ],
            possible_clues=[],
            ledger_items=[],
            data_gaps=[
                {
                    "code": code,
                    "message": "未填写交期，无法判断是否超期。" if missing else "批次交期填写无效，无法判断是否超期。",
                }
            ],
            suggestion="建议先到批次管理补填交期。" if missing else "建议先到批次管理修正交期。",
            nav_facts={"batch_ref": batch_ref, "focuses": []},
        )

    if state == DeliveryCompletionState.UNKNOWN.value:
        if unresolved_reason == "stale_batch":
            return _assemble_stored_diagnosis(
                kind="unresolved",
                basis=basis,
                summary="批次数量或工序资料已变化，暂无法按当前试调安排核算整批完工。",
                confirmed_items=[
                    _make_item(
                        "trial_batch_stale",
                        "批次资料已变化",
                        "批次数量或工序资料已变化，暂无法按当前试调安排核算整批完工。",
                        references=_collect_refs(("批次编号", batch_ref)),
                    )
                ],
                possible_clues=[],
                ledger_items=[],
                data_gaps=[{"code": "trial_batch_stale", "message": "批次数量或工序资料已变化，待重新排产核对。"}],
                suggestion="建议先到批次管理核对最新数量与工序，必要时重新发起试调。",
                nav_facts={"batch_ref": batch_ref, "focuses": []},
            )
        if unresolved_reason == "precedence_violation":
            return _assemble_stored_diagnosis(
                kind="unresolved",
                basis=basis,
                summary="工序有时间冲突，暂无法核算整批完工。",
                confirmed_items=[
                    _make_item(
                        "trial_precedence_blocked",
                        "工序先后顺序冲突",
                        "工序有时间冲突，请核对先后顺序与约束提示。",
                        references=_collect_refs(("批次编号", batch_ref)),
                    )
                ],
                possible_clues=[],
                ledger_items=[],
                data_gaps=[
                    {"code": "trial_precedence_blocked", "message": "存在未解决的先后顺序冲突，未核算整批完工时间。"}
                ],
                suggestion="建议先核对本批工序的先后顺序与约束提示。",
                nav_facts={"batch_ref": batch_ref, "focuses": []},
            )
        if "trial_constraints_blocked" in issues:
            return _assemble_stored_diagnosis(
                kind="unresolved",
                basis=basis,
                summary="存在未解决的排程约束问题，暂无法核算整批完工。",
                confirmed_items=[
                    _make_item(
                        "trial_constraints_blocked",
                        "排程约束未满足",
                        "存在未解决的排程约束问题，暂无法核算整批完工。",
                        references=_collect_refs(("批次编号", batch_ref)),
                    )
                ],
                possible_clues=[],
                ledger_items=[],
                data_gaps=[
                    {"code": "trial_constraints_blocked", "message": "存在未解决的排程约束问题，未核算整批完工时间。"}
                ],
                suggestion="建议先查看本批工序的约束提示并调整安排。",
                nav_facts={"batch_ref": batch_ref, "focuses": []},
            )
        if "no_admission_baseline" in issues:
            return _assemble_stored_diagnosis(
                kind="unresolved",
                basis=basis,
                summary="排产时没有正式计划可供对照，暂无法核算原计划超期。",
                confirmed_items=[],
                possible_clues=[],
                ledger_items=[],
                data_gaps=[{"code": "no_admission_baseline", "message": "排产时没有正式计划可供对照。"}],
                suggestion="建议先确认对比方案或查看本次排产候选结果。",
                nav_facts={"batch_ref": batch_ref, "focuses": []},
            )
        return _assemble_stored_diagnosis(
            kind="unresolved",
            basis=basis,
            summary="排程资料不完整，暂无法完成超期核算。",
            confirmed_items=[],
            possible_clues=[],
            ledger_items=[],
            data_gaps=[
                {"code": "schedule_incomplete", "message": "保存的工序安排资料不完整，暂无法核算整批完工时间。"}
            ],
            suggestion="建议先核对本批工序的排程记录与完整度。",
            nav_facts={"batch_ref": batch_ref, "focuses": []},
        )

    if state in (DeliveryCompletionState.DEFERRED.value, DeliveryCompletionState.INCOMPLETE.value):
        deferred_count = row.get("deferred_operation_count") or len(deferred_ops)
        ordinary_count = row.get("ordinary_unscheduled_operation_count") or len(unplanned_ops)
        confirmed, flags = _build_deferred_items(deferred_ops, deferred_count, batch_ref)
        if ordinary_count:
            names = "、".join(op["label"] for op in unplanned_ops[:3])
            suffix = f"（含 {names}）" if names else ""
            refs = _collect_refs(
                ("批次编号", batch_ref), *(("工序编号", op.get("operation_ref")) for op in unplanned_ops[:3])
            )
            confirmed.append(
                _make_item(
                    "operations_unscheduled",
                    "尚有工序未安排",
                    f"有 {ordinary_count} 道工序尚未安排{suffix}。",
                    references=refs,
                )
            )
        if not confirmed:
            confirmed.append(
                _make_item(
                    "incomplete_schedule",
                    "工序未排齐",
                    "本批尚有工序未排入计划，无法核算整批完工时间。",
                    references=_collect_refs(("批次编号", batch_ref)),
                )
            )
        if state == DeliveryCompletionState.DEFERRED.value:
            summary = _deferred_summary(deferred_count, flags)
        else:
            total_missing = deferred_count + ordinary_count or (row.get("unscheduled_operation_count") or 0)
            summary = f"本批有 {total_missing} 道工序尚未排齐，暂无法核算整批完工。"
        suggestion = _deferred_suggestion(flags, bool(deferred_count))
        return _assemble_stored_diagnosis(
            kind="incomplete",
            basis=basis,
            summary=summary,
            confirmed_items=confirmed,
            possible_clues=[],
            ledger_items=[],
            data_gaps=[],
            suggestion=suggestion,
            nav_facts={
                "batch_ref": batch_ref,
                "focuses": [],
                "deferred_op_refs": [op["operation_ref"] for op in deferred_ops if op.get("operation_ref")],
                "unplanned_op_refs": [op["operation_ref"] for op in unplanned_ops if op.get("operation_ref")],
            },
        )

    return None


def _planned_summary(
    *,
    delay_us: int,
    delay_before_us: int,
    delay_within_us: int,
    pre_anchor_finished: bool,
) -> str:
    if delay_us == 0:
        return "已到交期截止时刻，超期时长为零。"
    if pre_anchor_finished:
        if delay_us < MINUTE_US:
            return "排产起日前已完工，超期时长不到一分钟。"
        return f"排产起日前已完工，预计超期 {format_duration_text(delay_us)}。"
    if delay_us < MINUTE_US:
        return "预计超期，超期时长不到一分钟。"
    total_text = format_duration_text(delay_us)
    if delay_before_us > 0 and delay_within_us > 0:
        before_part = (
            "开排前已超期不到一分钟"
            if delay_before_us < MINUTE_US
            else f"开排前已超期 {format_duration_text(delay_before_us)}"
        )
        within_part = (
            "排产期间新增不到一分钟"
            if delay_within_us < MINUTE_US
            else f"排产期间新增 {format_duration_text(delay_within_us)}"
        )
        return f"预计超期 {total_text}（{before_part}，{within_part}）。"
    if delay_before_us > 0 and delay_within_us == 0:
        before_part = (
            "开排前已超期不到一分钟"
            if delay_before_us < MINUTE_US
            else f"开排前已超期 {format_duration_text(delay_before_us)}"
        )
        return f"预计超期 {total_text}（{before_part}）。"
    return f"预计超期 {total_text}。"


def _focus_detail_and_nav(
    focus: Any,
    *,
    node: DelayNodeSpec,
    member_metas: Sequence[Union[DelayArrangementMeta, DelayNodeSpec]],
    seg_resources: DelaySegmentResources,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    op_label = node.label
    op_ref = node.operation_ref
    kind_name = FOCUS_KIND_NAMES[focus.kind]
    is_actual = node.role in (DELAY_ROLE_ACTUAL, DELAY_ROLE_EXTERNAL_ACTUAL)
    is_external = (not is_actual) and node.source == "external"
    report_ref = node.report_ref if is_actual else None
    start_text = format_us_time(focus.start_us)
    at_text = format_us_time(focus.at_us)
    refs = _collect_refs(
        ("工序编号", op_ref),
        ("任务编号", node.task_ref),
        ("安排编号", node.row_ref),
        ("报工编号", report_ref),
    )
    focus_machine_ref = seg_resources.machine_ref
    focus_machine_label = seg_resources.machine_label
    focus_operator_ref = seg_resources.operator_ref
    focus_operator_label = seg_resources.operator_label
    nav: Dict[str, Any] = {
        "focus_kind": kind_name,
        "is_actual": is_actual,
        "is_external": is_external,
        "label": op_label,
        "operation_ref": op_ref,
        "task_ref": node.task_ref,
        "row_ref": node.row_ref,
        "report_ref": report_ref,
        "machine_ref": focus_machine_ref
        if focus.kind in (DELAY_FOCUS_DOWNTIME, DELAY_FOCUS_MACHINE)
        else node.machine_ref,
        "operator_ref": focus_operator_ref if focus.kind == DELAY_FOCUS_OPERATOR else node.operator_ref,
    }
    if seg_resources.segment_index is not None:
        nav["segment_index"] = seg_resources.segment_index
    if focus.kind == DELAY_FOCUS_DOWNTIME:
        machine_name = focus_machine_label or "指定设备"
        refs.extend(_collect_refs(("设备编号", focus_machine_ref)))
        detail = f"{op_label} 在 {start_text} 至 {at_text} 受 {machine_name} 停机影响。"
        return _make_item("focus_downtime", "设备停机", detail, references=refs), nav
    if focus.kind == DELAY_FOCUS_MACHINE:
        machine_name = focus_machine_label or "指定设备"
        others = [m.label for m in member_metas[:3] if m.label]
        refs.extend(
            _collect_refs(
                ("设备编号", focus_machine_ref),
                *(("占用工序", m.operation_ref) for m in member_metas[:3]),
            )
        )
        other_suffix = f"（同时占用含 {'、'.join(others)}）" if others else ""
        detail = f"{op_label} 在 {start_text} 至 {at_text} 受 {machine_name} 其他安排占用{other_suffix}。"
        return _make_item("focus_machine", "设备有其他安排", detail, references=refs), nav
    if focus.kind == DELAY_FOCUS_OPERATOR:
        op_name = focus_operator_label or "指定人员"
        cap_note = f"（同时看机 {focus.active_count}/{focus.cap_limit} 台）" if focus.cap_limit > 0 else ""
        others = [m.label for m in member_metas[:3] if m.label]
        refs.extend(
            _collect_refs(
                ("人员编号", focus_operator_ref),
                *(("占用工序", m.operation_ref) for m in member_metas[:3]),
            )
        )
        other_suffix = f"，涉及 {'、'.join(others)}" if others else ""
        detail = f"{op_label} 在 {start_text} 至 {at_text} 人员 {op_name} 同时看机已满{cap_note}{other_suffix}。"
        return _make_item("focus_operator", "人员同时看机已满", detail, references=refs), nav
    if focus.kind == DELAY_FOCUS_GATE:
        ev = focus.evidence
        if ev & DELAY_EVIDENCE_GATE_PAUSE:
            nav["gate_kind"] = "pause"
            detail = f"{op_label} 暂停后最早可重排时间为 {at_text}。"
            return _make_item("focus_gate_pause", "暂停后未到可重排时间", detail, references=refs), nav
        if ev & DELAY_EVIDENCE_GATE_MATERIAL:
            nav["gate_kind"] = "material"
            detail = f"{op_label} 本序物料预计到齐时间为 {at_text}。"
            return _make_item("focus_gate_material", "本序物料未到齐", detail, references=refs), nav
        if ev & DELAY_EVIDENCE_GATE_READY:
            nav["gate_kind"] = "ready"
            detail = f"{op_label} 批次齐套日期为 {at_text}。"
            return _make_item("focus_gate_ready", "未到齐套日期", detail, references=refs), nav
        nav["gate_kind"] = "fixed"
        detail = f"{op_label} 受固定前序完工时间 {at_text} 限制。"
        return _make_item("focus_gate_fixed", "固定前序尚未完工", detail, references=refs), nav
    if focus.kind == DELAY_FOCUS_FINISH:
        detail = f"重点完工工序 {op_label}，安排结束时间为 {at_text}。"
        return _make_item("focus_finish", "最晚完工工序", detail, references=refs), nav
    if focus.kind == DELAY_FOCUS_PROCESS:
        pred = member_metas[0]
        refs.extend(_collect_refs(("前序工序", pred.operation_ref)))
        detail = f"前序 {pred.label} 完工后衔接 {op_label}，衔接时间为 {at_text}。"
        return _make_item("focus_process", "前后工序衔接", detail, references=refs), nav
    detail = f"{op_label} 在 {start_text} 附近存在资料缺项或状态异常，需核对。"
    return _make_item("focus_integrity", "资料待核对", detail, references=refs), nav


def _pick_suggestion(
    *,
    focuses: Sequence[Any],
    nav_focuses: Sequence[Mapping[str, Any]],
    insufficient_barrier_mask: int,
    actionable_calendar_gap: bool,
) -> str:
    focus_kinds = {focus.kind for focus in focuses}
    gate_focus_ev = 0
    for focus in focuses:
        if focus.kind == DELAY_FOCUS_GATE:
            gate_focus_ev |= focus.evidence
    if DELAY_FOCUS_DOWNTIME in focus_kinds:
        return "建议先核对设备停机安排及受影响工序的可选设备。"
    if gate_focus_ev & (DELAY_EVIDENCE_GATE_MATERIAL | DELAY_EVIDENCE_GATE_READY):
        return "建议先到批次管理核对齐套日期与物料到料计划。"
    if gate_focus_ev & DELAY_EVIDENCE_GATE_PAUSE:
        return "建议先到现场记录核对暂停工序的恢复安排。"
    if DELAY_FOCUS_MACHINE in focus_kinds or DELAY_FOCUS_OPERATOR in focus_kinds:
        return "建议先核对重点工序所在设备与人员的同时期安排。"
    if insufficient_barrier_mask != 0:
        if insufficient_barrier_mask == DELAY_EVIDENCE_MACHINE_DOWNTIME:
            return "建议先核对设备停机安排及受影响工序的可选设备。"
        return "建议先核对停机或占用前的可用工时，评估调整班次或改派资源。"
    if any(item["is_external"] for item in nav_focuses):
        return "建议先核对外协周期与收发进度。"
    if any(item["is_actual"] for item in nav_focuses):
        return "建议先到现场记录核对已完工工序的实际报工时间。"
    if actionable_calendar_gap:
        return "建议先到基础资料核对对应日期的工作日历与班次设置。"
    return "建议先在甘特图定位最晚完工工序，按先后顺序逐段核对。"


def format_kernel_planned_diagnosis(
    *,
    basis: str,
    batch_ref: Optional[str],
    delay_us: int,
    result: Any,
    buckets: Sequence[Any],
    proofs: Sequence[Any],
    focuses: Sequence[Any],
    focus_members_by_focus: Sequence[Sequence[Union[DelayArrangementMeta, DelayNodeSpec]]],
    nodes: Sequence[DelayNodeSpec],
    focus_resources_by_focus: Sequence[DelaySegmentResources],
) -> Dict[str, Any]:
    """Turn one Go ``BitDelayDiagnosis`` result into the unified structured diagnosis dict (without check_targets)."""
    phase_totals: Dict[int, int] = {}
    evidence_totals: Dict[int, int] = {}
    zero_ev_gap_us = 0
    for bucket in buckets:
        if bucket.duration_us <= 0:
            continue
        phase_totals[bucket.phase] = phase_totals.get(bucket.phase, 0) + bucket.duration_us
        if bucket.phase == DELAY_PHASE_GAP and bucket.evidence == 0:
            zero_ev_gap_us += bucket.duration_us
        ev = bucket.evidence
        if ev:
            for bit, _code, _label in CONFIRMED_EVIDENCE_SPECS:
                if ev & bit:
                    evidence_totals[bit] = evidence_totals.get(bit, 0) + bucket.duration_us
            for bit, _code, _label in UNKNOWN_EVIDENCE_SPECS:
                if ev & bit:
                    evidence_totals[bit] = evidence_totals.get(bit, 0) + bucket.duration_us

    ledger_items: List[Dict[str, Any]] = []
    for phase_code, (phase_name, phase_label) in PHASE_SPECS.items():
        dur = phase_totals.get(phase_code, 0)
        if dur > 0:
            ledger_items.append(
                {
                    "phase": phase_name,
                    "label": phase_label,
                    "duration_hours": _duration_hours(dur),
                    "duration_text": format_duration_text(dur),
                }
            )

    confirmed_items: List[Dict[str, Any]] = []
    possible_clues: List[Dict[str, Any]] = []
    nav_focuses: List[Dict[str, Any]] = []

    for bit, code, label in CONFIRMED_EVIDENCE_SPECS:
        dur = evidence_totals.get(bit, 0)
        if dur > 0:
            dur_text = format_duration_text(dur)
            detail = f"{label}涉及{dur_text}。" if dur < MINUTE_US else f"{label}涉及 {dur_text}。"
            confirmed_items.append(
                _make_item(
                    code,
                    label,
                    detail,
                    duration_us=dur,
                    references=_collect_refs(("批次编号", batch_ref)),
                )
            )

    insufficient_barrier_mask = 0
    for proof in proofs:
        node = nodes[proof.node_idx]
        refs = _collect_refs(("工序编号", node.operation_ref))
        interval_text = f"{format_us_time(proof.start_us)} 至 {format_us_time(proof.end_us)}"
        if proof.kind == DELAY_PROOF_INSUFFICIENT_BEFORE_BARRIER:
            insufficient_barrier_mask |= proof.barrier_mask
            pure_downtime = proof.barrier_mask == DELAY_EVIDENCE_MACHINE_DOWNTIME
            msg = (
                "设备停机前，可用工时不够做完这道工序。"
                if pure_downtime
                else "下次停机或其他工序占用前，可用工时不够做完这道工序。"
            )
            confirmed_items.append(
                _make_item(
                    "insufficient_before_barrier",
                    "障碍前可用工时不足",
                    f"{node.label}（{interval_text}）：{msg}",
                    references=refs,
                )
            )
        elif proof.kind == DELAY_PROOF_SUFFICIENT_CAPACITY:
            possible_clues.append(
                _make_item(
                    "sufficient_capacity",
                    "可用工时足够但未提前安排",
                    f"{node.label}（{interval_text}）：可用工时足够，未提前安排的原因待确认。",
                    references=refs,
                )
            )

    for focus, members, seg_res in zip(focuses, focus_members_by_focus, focus_resources_by_focus):
        node = nodes[focus.node_idx]
        item, nav = _focus_detail_and_nav(focus, node=node, member_metas=members, seg_resources=seg_res)
        nav_focuses.append(nav)
        if focus.kind == DELAY_FOCUS_INTEGRITY:
            possible_clues.append(item)
        else:
            confirmed_items.append(item)

    if result.tied_path_count > 1:
        count_text = (
            f"至少 {TIED_PATH_SATURATION} 条"
            if result.tied_path_count >= TIED_PATH_SATURATION
            else f"{result.tied_path_count} 条"
        )
        possible_clues.append(
            _make_item(
                "tied_latest_paths",
                "存在并列最晚路径",
                f"本批共有{count_text}并列最晚完工路径，改善单条路径不一定缩短整批完工时间。",
                references=_collect_refs(("批次编号", batch_ref)),
            )
        )

    unexplained_gap_us = zero_ev_gap_us - result.proven_explained_gap_us
    if unexplained_gap_us > 0:
        dur_text = format_duration_text(unexplained_gap_us)
        gap_detail = (
            "有不到一分钟开工前间隔未见停机或资源占用记录，需结合排程顺序核对。"
            if unexplained_gap_us < MINUTE_US
            else f"有 {dur_text} 开工前间隔未见停机或资源占用记录，需结合排程顺序核对。"
        )
        possible_clues.append(
            _make_item(
                "unexplained_gap",
                "部分间隔原因待确认",
                gap_detail,
                duration_us=unexplained_gap_us,
                references=_collect_refs(("批次编号", batch_ref)),
            )
        )

    data_gaps: List[Dict[str, str]] = []
    missing_mask = result.missing
    historical_calendar_gap = bool(missing_mask & DELAY_MISSING_CALENDAR) and basis == "official_archive"
    actionable_calendar_gap = bool(missing_mask & DELAY_MISSING_CALENDAR) and basis != "official_archive"
    for bit, code, message in MISSING_DOMAIN_SPECS:
        if missing_mask & bit:
            if bit == DELAY_MISSING_CALENDAR and historical_calendar_gap:
                message = "该版本未保存当时的工作日历与班次资料，相关时段无法按当时班次拆分。"
            data_gaps.append({"code": code, "message": message})
    for bit, code, label in UNKNOWN_EVIDENCE_SPECS:
        dur = evidence_totals.get(bit, 0)
        if dur > 0:
            dur_text = format_duration_text(dur)
            detail = f"{label}涉及{dur_text}。" if dur < MINUTE_US else f"{label}涉及 {dur_text}。"
            possible_clues.append(
                _make_item(
                    code,
                    label,
                    detail,
                    duration_us=dur,
                    references=_collect_refs(("批次编号", batch_ref)),
                )
            )
    if evidence_totals.get(DELAY_EVIDENCE_RESOURCE_MISSING, 0) > 0:
        data_gaps.append({"code": "missing_resource", "message": "设备或人员资料缺失，相关时段未做资源占用核算。"})

    calendar_date = (
        format_us_time(result.first_calendar_unknown_us)[:10]
        if actionable_calendar_gap and result.has_calendar_unknown
        else None
    )
    summary = _planned_summary(
        delay_us=delay_us,
        delay_before_us=result.delay_before_us,
        delay_within_us=result.delay_within_us,
        pre_anchor_finished=result.pre_anchor_finished,
    )
    suggestion = _pick_suggestion(
        focuses=focuses,
        nav_focuses=nav_focuses,
        insufficient_barrier_mask=insufficient_barrier_mask,
        actionable_calendar_gap=actionable_calendar_gap,
    )
    return _assemble_stored_diagnosis(
        kind="planned_overdue",
        basis=basis,
        summary=summary,
        confirmed_items=confirmed_items,
        possible_clues=possible_clues,
        ledger_items=ledger_items,
        data_gaps=data_gaps,
        suggestion=suggestion,
        nav_facts={
            "batch_ref": batch_ref,
            "focuses": nav_focuses,
            "calendar_date": calendar_date,
        },
    )
