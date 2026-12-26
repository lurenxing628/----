"""Fixed execution precedence over the batch route graph: fixed predecessors' finish bounds against fixed successors'
first starts, and pending predecessors against the earliest fixed successor they must finish before.

内核在排产检查那一帧里按资源准入后的终态判定（必出种子前道被跳过、固定后道倒置、待排前道赶不上固定后道、暂停后道
部分结果提醒），这里把判定复原成原文案。固定依据的说法：合并外协组成员是“所在合并外协组已按同组报工固定周期”，钉死
批次与不重排时段是“已固定保留”，完工、续占实绩是“已有实际执行记录”。"""

from datetime import timedelta
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from core.infrastructure import wire_codec
from core.infrastructure.wire_codec import PfChainRow, PreflightResponse
from core.models.duration import us_to_days
from core.models.workbench_preflight import issue
from core.services.workbench.facts.table_cells import number_text
from core.shared.local_datetime import us_to_datetime

#: 必出种子（被跳过前道的下游种子）的固定说法。
_SEED_DESCRIPTIONS = {
    wire_codec.FIXED_BASIS_ACTUAL: "已有实际执行记录",
    wire_codec.FIXED_BASIS_MERGED_EXTERNAL_GROUP: "所在合并外协组已按同组报工固定周期",
    wire_codec.FIXED_BASIS_BATCH_PINNED: "已固定保留",
    wire_codec.FIXED_BASIS_HOLD_WINDOW: "已固定保留",
}


def _identity(row: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "operation_ref": row["operation_ref"],
        "operation_code": row["operation_code"],
        "batch_ref": row["batch_ref"],
        "batch_id": row["batch_id"],
    }


def _pending_successor_blocker_copy(
    *,
    lower_text: str,
    external_lead: Optional[Tuple[float, str]],
    succ_seq: int,
    succ_label: str,
    succ_start_text: str,
    succ_basis: int,
    mandatory_seed: Optional[Tuple[int, str, int]],
) -> str:
    if succ_basis == wire_codec.FIXED_BASIS_BATCH_PINNED:
        succ_desc = f"同批后道第 {succ_seq} 道（{succ_label}）因所在批次已钉死保持从 {succ_start_text} 开工"
    elif succ_basis == wire_codec.FIXED_BASIS_HOLD_WINDOW:
        succ_desc = f"同批后道第 {succ_seq} 道（{succ_label}）因不重排时段保持从 {succ_start_text} 开工"
    elif succ_basis == wire_codec.FIXED_BASIS_MERGED_EXTERNAL_GROUP:
        succ_desc = f"同批后道第 {succ_seq} 道（{succ_label}）合并外协组已固定从 {succ_start_text} 开始"
    elif succ_basis == wire_codec.FIXED_BASIS_PAUSED:
        succ_desc = f"同批后道第 {succ_seq} 道（{succ_label}）已在 {succ_start_text} 实际开工（当前已暂停）"
    else:
        succ_desc = f"同批后道第 {succ_seq} 道（{succ_label}）已在 {succ_start_text} 实际开工"
    seed_clause = ""
    if mandatory_seed is not None:
        seed_seq, seed_label, seed_basis = mandatory_seed
        seed_clause = (
            f"；同时同批后道第 {seed_seq} 道（{seed_label}）{_SEED_DESCRIPTIONS[seed_basis]}依赖该前道，不能跳过"
        )
    if external_lead is not None:
        lead_days, earliest_end_text = external_lead
        return (
            f"这道工序最早只能从 {lower_text} 开始，按外协周期 {number_text(lead_days)} 天最早 {earliest_end_text} 才能完工，"
            f"但{succ_desc}，前道无法在后道开工前完工{seed_clause}。"
            "请到现场记录补齐前道实际报工、更正或撤销误登记的后道报工，或把排产开始日期调早、调整保留设置。"
        )
    return (
        f"这道工序从 {lower_text} 起按可用班次和工时推算，无法在后道开工前完工；{succ_desc}{seed_clause}。"
        "请到现场记录补齐前道实际报工、更正或撤销误登记的后道报工，或把排产开始日期调早、调整保留设置。"
    )


def _pending_paused_warning_copy(
    *,
    batch_id: str,
    seq: int,
    label: str,
    lower_text: str,
    external_lead: Optional[Tuple[float, str]],
    succ_seq: int,
    succ_label: str,
    succ_start_text: str,
) -> str:
    if external_lead is not None:
        lead_days, earliest_end_text = external_lead
        return (
            f"批次 {batch_id} 第 {seq} 道（{label}）最早只能从 {lower_text} 开始，"
            f"按外协周期 {number_text(lead_days)} 天最早 {earliest_end_text} 才能完工，"
            f"晚于同批已暂停后道第 {succ_seq} 道（{succ_label}）的实际开工时间 {succ_start_text}；"
            "本次若继续排产，将跳过该暂停工序链，仅为其余健康批次生成部分结果。"
        )
    return (
        f"批次 {batch_id} 第 {seq} 道（{label}）从 {lower_text} 起按可用班次和工时推算，"
        f"无法在同批已暂停后道第 {succ_seq} 道（{succ_label}）的实际开工时间 {succ_start_text} 之前完工；"
        "本次若继续排产，将跳过该暂停工序链，仅为其余健康批次生成部分结果。"
    )


#: 前道完工依据（``PfFinishBasis``）的 (阻断码, 前道至完工时刻 ``{finish}`` 才完工的说法)。已开工后道（含同组报工固定了
#: 开始的合并外协组成员）不会早于前道确认完工：报工写入口对全部传递前后道拦截实际完工晚于实际开工，合并外协组的实际周期
#: 止点也是同组已报成员的确认完工，所以倒置里没有已完工与合并外协周期两种依据。
_PRED_FINISH = {
    wire_codec.PF_FINISH_CONTINUATION: (
        "execution_continuation_downstream_before_eta",
        "正在加工，预计 {finish} 才完工",
    ),
    wire_codec.PF_FINISH_BATCH_PINNED: ("locked_predecessor_finish_conflict", "因所在批次已钉死保持原安排至 {finish}"),
    wire_codec.PF_FINISH_HOLD_WINDOW: ("locked_predecessor_finish_conflict", "因不重排时段保持原安排至 {finish}"),
}


class _SuccessorStart(NamedTuple):
    """固定后道首开依据的说法：主句（首开时刻 ``{start}``）、前道完工晚于的那个时刻，与按前道完工依据的核对指引。"""

    head: str
    later_than: str
    guidance: Mapping[int, str]


#: 后道已有实际开工（含暂停前的实际开工）。
_ACTUAL_START = _SuccessorStart(
    "这道工序已在 {start} 开工",
    "后道实际开工时间",
    {
        wire_codec.PF_FINISH_CONTINUATION: "请到现场记录核对前道的预计完工时间或后道报工。",
        wire_codec.PF_FINISH_BATCH_PINNED: "请到现场记录核对前后道报工，或先解除该批次钉死。",
        wire_codec.PF_FINISH_HOLD_WINDOW: "请到现场记录核对前后道报工，或到排产检查把不重排时段改短或不设。",
    },
)

#: 后道固定首开依据（``FixedBasis``，已开工后道只有这三种）的说法：合并外协组未报工派生成员没有自己的开工，它的首开是
#: 同组报工固定的开始。
_SUCCESSOR_STARTS = {
    wire_codec.FIXED_BASIS_ACTUAL: _ACTUAL_START,
    wire_codec.FIXED_BASIS_PAUSED: _ACTUAL_START,
    wire_codec.FIXED_BASIS_MERGED_EXTERNAL_GROUP: _SuccessorStart(
        "这道工序所在合并外协组已按同组报工固定从 {start} 开始",
        "后道所在合并外协组的固定开始时间",
        {
            wire_codec.PF_FINISH_CONTINUATION: "请到现场记录核对前道的预计完工时间或后道同组外协报工。",
            wire_codec.PF_FINISH_BATCH_PINNED: "请到现场记录核对后道同组外协报工，或先解除该批次钉死。",
            wire_codec.PF_FINISH_HOLD_WINDOW: "请到现场记录核对后道同组外协报工，或到排产检查把不重排时段改短或不设。",
        },
    ),
}


def _precedence_blocker_copy(
    *,
    start_text: str,
    finish_text: str,
    start_basis: int,
    pred_basis: int,
    pred_seq: int,
    pred_label: str,
) -> Tuple[str, str]:
    """已开工后道早于前道固定完工（``PfOrderViolationRow``）的 (阻断码, 文案)：主句按后道的固定首开依据 ``start_basis``，
    前道说明、阻断码与指引按前道完工依据 ``pred_basis``。"""
    successor = _SUCCESSOR_STARTS[start_basis]
    code, finish = _PRED_FINISH[pred_basis]
    return code, (
        f"{successor.head.format(start=start_text)}，但同批前道第 {pred_seq} 道（{pred_label}）"
        f"{finish.format(finish=finish_text)}，晚于{successor.later_than}。{successor.guidance[pred_basis]}"
    )


def _time_text(us: int) -> str:
    return us_to_datetime(us).isoformat(sep=" ")


def _external_lead(row: Mapping[str, Any], chain: PfChainRow, lower_us: int) -> Optional[Tuple[float, str]]:
    """外协待排前道按外协周期的最早完工：(周期天数, 最早完工时刻)；自制前道为 None。"""
    if row["source"] != "external":
        return None
    lead_us = chain.ext_cycle_us
    return us_to_days(lead_us), (us_to_datetime(lower_us) + timedelta(microseconds=lead_us)).isoformat(sep=" ")


def fixed_execution_precedence_reasons(
    rows: Sequence[Dict[str, Any]],
    response: PreflightResponse,
    chain: Sequence[PfChainRow],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """返回 (阻断, 提醒)：``rows`` 是与本帧工序表对齐的任务行，``chain`` 是它们的链路行；固定后道倒置同时记进该行的问题。"""
    blockers: List[Dict[str, Any]] = []
    for skip in response.mandatory_skips:
        row, seed_row = rows[skip.row_idx], rows[skip.seed_row_idx]
        message = (
            f"批次 {row['batch_id']} 第 {row['sequence']} 道（{row['label']}）按当前齐套或资源跳过规则未纳入排产，"
            f"但后道第 {seed_row['sequence']} 道（{seed_row['label']}）{_SEED_DESCRIPTIONS[skip.seed_basis]}，不能跳过前道单独排。"
            f"请补齐第 {row['sequence']} 道资料、调整跳过规则或核对现场报工。"
        )
        blockers.append(
            issue(
                "mandatory_seed_predecessor_skipped",
                message,
                **_identity(row),
                successor_operation_ref=seed_row["operation_ref"],
                successor_sequence=seed_row["sequence"],
            )
        )
    for violation in response.order_violations:
        row, pred_row = rows[violation.row_idx], rows[violation.pred_row_idx]
        code, message = _precedence_blocker_copy(
            start_text=_time_text(violation.start_us),
            finish_text=_time_text(violation.pred_finish_us),
            start_basis=violation.start_basis,
            pred_basis=violation.pred_basis,
            pred_seq=pred_row["sequence"],
            pred_label=pred_row["label"],
        )
        row["issues"].append(issue(code, message))
        blockers.append(issue(code, message, **_identity(row)))
    for block in response.window_blocks:
        row, succ_row = rows[block.row_idx], rows[block.succ_row_idx]
        # 后道暂停时它不是必出种子，被阻断是因为前道另有必出的下游种子（``seed_row_idx``），文案点名那条种子。
        seed_row = rows[block.seed_row_idx] if block.succ_basis == wire_codec.FIXED_BASIS_PAUSED else None
        succ_start_text = _time_text(block.succ_start_us)
        message = _pending_successor_blocker_copy(
            lower_text=_time_text(block.lower_us),
            external_lead=_external_lead(row, chain[block.row_idx], block.lower_us),
            succ_seq=succ_row["sequence"],
            succ_label=succ_row["label"],
            succ_start_text=succ_start_text,
            succ_basis=block.succ_basis,
            mandatory_seed=None if seed_row is None else (seed_row["sequence"], seed_row["label"], block.seed_basis),
        )
        blockers.append(
            issue(
                "predecessor_window_blocked_by_fixed_successor",
                message,
                **_identity(row),
                successor_operation_ref=succ_row["operation_ref"],
                successor_sequence=succ_row["sequence"],
                successor_start=succ_start_text,
            )
        )
    warnings: List[Dict[str, Any]] = []
    for paused in response.paused_warnings:
        row, succ_row = rows[paused.row_idx], rows[paused.succ_row_idx]
        succ_start_text = _time_text(paused.succ_start_us)
        message = _pending_paused_warning_copy(
            batch_id=row["batch_id"],
            seq=row["sequence"],
            label=row["label"],
            lower_text=_time_text(paused.lower_us),
            external_lead=_external_lead(row, chain[paused.row_idx], paused.lower_us),
            succ_seq=succ_row["sequence"],
            succ_label=succ_row["label"],
            succ_start_text=succ_start_text,
        )
        warnings.append(
            issue(
                "predecessor_window_paused_successor_warning",
                message,
                **_identity(row),
                successor_operation_ref=succ_row["operation_ref"],
                successor_sequence=succ_row["sequence"],
                successor_start=succ_start_text,
            )
        )
    return blockers, warnings
