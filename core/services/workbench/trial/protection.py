"""Snapshot-local indexes for immutable identities, locks, frozen arrangements and execution facts."""

from dataclasses import replace
from datetime import datetime
from typing import Any, Dict, FrozenSet, List, Mapping, NamedTuple, Optional, Tuple

from core.models.enums import RetentionReason
from core.models.workbench_preflight import HoldWindowSpec, default_hold_window, window_label, window_text
from core.models.workbench_trial import issue, same_arrangement
from core.services.scheduler.execution.execution_fact_provider import ExecutionFact
from core.services.scheduler.run.freeze_window import DISABLED_BY_CONFIG, NOT_HELD
from core.services.workbench.facts.stored_algo_inputs import stored_batch_operation
from core.services.workbench.facts.trial_origin import BATCH_WITHDRAWN, IDENTITY_CHANGED
from core.services.workbench.run.input_runtime import RetainedArrangements, retained_from_plan_rows
from core.services.workbench.run.schedule_row_constraints import PLANNED, batch_operation_label

from .work_scope import same_completion


class SettledRowIdentities(NamedTuple):
    """One check's partition of draft rows by permanent identity, settled once for validation, protection and cascade."""

    checked_rows: Tuple[Dict[str, Any], ...]
    active_rows: Tuple[Dict[str, Any], ...]
    active_refs: FrozenSet[str]
    inactive_rows: Tuple[Dict[str, Any], ...]
    left_reasons: Mapping[str, str]


def settle_row_identities(rows, origin, live_work) -> SettledRowIdentities:
    """Partition ``rows`` once against ``origin.exit_reasons`` and ``live_work.live_identity``.

    Rows that already left before draft creation stay out of ``checked_rows`` and ``active_rows``; rows that took part
    at creation but lost live identity since stay in ``checked_rows`` (to block the draft) while leaving ``active_rows``.
    """
    checked: List[Dict[str, Any]] = []
    active: List[Dict[str, Any]] = []
    inactive: List[Dict[str, Any]] = []
    left_reasons: Dict[str, str] = {}
    exit_reasons = origin.exit_reasons
    for row in rows:
        op_ref = row["operation_ref"]
        exit_reason = exit_reasons.get(op_ref)
        if exit_reason is not None:
            left_reasons[row["row_ref"]] = exit_reason
            inactive.append(row)
            continue
        checked.append(row)
        if live_work.live_identity(row["original"]["operation"]["id"], op_ref):
            active.append(row)
        else:
            left_reasons[row["row_ref"]] = IDENTITY_CHANGED
            inactive.append(row)
    return SettledRowIdentities(
        tuple(checked),
        tuple(active),
        frozenset(row["operation_ref"] for row in active),
        tuple(inactive),
        left_reasons,
    )


def prepare_frozen_arrangements(active_rows, live, *, hold: HoldWindowSpec) -> RetainedArrangements:
    """试调核对与采用共用的保留安排：钉死批次读当前正式计划在用底盘（实时硬约束），不重排时段原预约锚定
    建稿准入正式版（``TrialOrigin.window_basis``，换版重读不丢黄灯提示）。

    与排产检查、受理及采用复核同一物化原语：调用 ``retained_from_plan_rows`` 先扣减已结案与已报工成员，
    再按钉死优先、不重排时段次之物化原预约；缺槽有效前道仍保留在候选工序中以维持前缀缺失识别；无准入版保持
    ``NOT_HELD``。
    """
    facts = live["preflight_facts"]
    batches_by_id = live["capture"].index("Batches", "batch_id")
    pinned_batch_ids = frozenset(
        batch_id
        for batch_id in live["chassis"].batch_ids
        if batches_by_id[batch_id]["pinned"]
    )
    if hold.mode != "default":
        hold_bounds = hold.bounds
    else:
        config = facts.configuration()
        hold_bounds = default_hold_window(
            live["window_start"], enabled=config.freeze_window_enabled, days=config.freeze_window_days
        )
    if hold_bounds is None:
        if not pinned_batch_ids:
            return RetainedArrangements(freeze=DISABLED_BY_CONFIG)
        window_basis = None
    else:
        window_basis = live["origin"].window_basis
        if window_basis is None and not pinned_batch_ids:
            return RetainedArrangements(freeze=NOT_HELD)
    operations = _retained_operations(active_rows, live)
    closed_out_batches = live["official_scope"].closed_out_batch_ids
    closed_out_op_ids = frozenset(op.id for op in operations if op.batch_id in closed_out_batches)
    if hold_bounds is not None and window_basis is not None:
        op_refs = facts.operation_refs
        window_rows_by_op_id: Optional[Dict[int, Mapping[str, Any]]] = {
            op.id: window_basis[op_refs[op.id]]
            for op in operations
            if op_refs[op.id] in window_basis
        }
    else:
        window_rows_by_op_id = None
    return retained_from_plan_rows(
        operations=operations,
        operation_refs=facts.operation_refs,
        execution_projections=facts.execution_projections,
        closed_out_op_ids=closed_out_op_ids,
        pinned_batch_ids=pinned_batch_ids,
        pin_rows_by_op_id=live["chassis"].plan_rows,
        window_rows_by_op_id=window_rows_by_op_id,
        start_dt=live["window_start"],
        hold_window=hold_bounds,
    )


def archive_freeze_policy(held: RetainedArrangements) -> Dict[str, Any]:
    """The compact scenario archive's hold-window policy: ``{"hold_window": window_text(...)}`` of the window the
    saved check held (None when none was held)."""
    return {"hold_window": window_text(held.freeze.hold_window)}


def _retained_operations(active_rows, live):
    """试调有效行（``settle_row_identities``：永久身份仍是同一捕获的活工序）的现场工序，按主键升序直接取同一捕获的
    行，交 ``retained_from_plan_rows`` 统一扣减结案/已报工并物化保留种子。"""
    ops = live["capture"].index("BatchOperations", "id")
    return [
        stored_batch_operation(ops[op_id])
        for op_id in sorted(row["original"]["operation"]["id"] for row in active_rows)
    ]


def pinned_issue(row, seed, *, changed):
    held = "{} 至 {}".format(seed["start_time"].isoformat(sep=" "), seed["end_time"].isoformat(sep=" "))
    head = f"这道工序在正式计划里排在 {held}，因所在批次已钉死要保持原安排，正式采用会原样保留这个安排"
    if changed:
        return issue(
            "pinned_arrangement_changed",
            head + "；试调里的安排和它不同，不能正式采用。请处理现场或先解除该批次钉死。",
            row["task_ref"],
        )
    return issue("task_pinned", head + "，试调不能改它。如需调整，请先解除该批次钉死。", row["task_ref"])


def keeps_frozen(row, seed, span):
    """Whether the row still holds the frozen arrangement; ``span`` is its admitted current interval."""
    current = row["current"]
    return ((current["machine_id"], current["operator_id"]) == (seed["machine_id"], seed["operator_id"])
            and span == (seed["start_time"], seed["end_time"]))


def kept_hold_arrangements(
    held: RetainedArrangements,
    frozen: Mapping[int, Mapping[str, Any]],
    active_rows,
    participating_refs,
    intervals,
) -> RetainedArrangements:
    """Trim ``held.freeze`` to the hold-window seeds still participating, still ``PLANNED`` on the current side, and
    still matching their frozen arrangement, while keeping ``held.pinned_*`` intact. Always returns a
    ``RetainedArrangements`` (even when emptied) so adoption never recomputes the original hold window."""
    if not frozen:
        return held
    kept_op_ids = frozenset(
        row["original"]["operation"]["id"]
        for row in active_rows
        if row["operation_ref"] in participating_refs
        and row["original"]["operation"]["id"] in frozen
        and intervals.rows[row["operation_ref"]].current.role == PLANNED
        and keeps_frozen(
            row,
            frozen[row["original"]["operation"]["id"]],
            intervals.rows[row["operation_ref"]].current.span,
        )
    )
    freeze = held.freeze
    if kept_op_ids == freeze.frozen_op_ids:
        return held
    kept_freeze = replace(
        freeze,
        frozen_op_ids=kept_op_ids,
        seed_results=tuple(seed for seed in freeze.seed_results if seed["op_id"] in kept_op_ids),
    )
    return replace(held, freeze=kept_freeze)


def hold_window_override(
    row,
    *,
    window: Optional[Tuple[datetime, datetime]],
    has_seed: bool,
    kept: bool,
    span: Tuple[datetime, datetime],
):
    """Warning when an editable row differs from a hold-window seed or is moved into this trial's hold window."""
    if window is None:
        return None
    unchanged = same_arrangement(row["current"], row["original"]["arrangement"])
    if has_seed:
        if kept:
            return None
        detail = "当前试调安排与该保留安排不同" if unchanged else "试调已改动它的安排"
        return issue(
            "hold_window_override",
            f"这道工序在建稿时的正式计划中已有安排，按本次不重排时段（{window_label(window)}）应予保留，{detail}，正式采用时按试调安排生效，请确认现场能切换。",
            row["task_ref"],
            severity="warning",
        )
    if unchanged:
        return None
    start, end = span
    win_start, win_end = window
    in_window = win_start <= start < win_end if start == end else start < win_end and end > win_start
    if not in_window:
        return None
    return issue(
        "hold_window_override",
        f"这道工序被调进了本次试调的不重排时段（{window_label(window)}），请确认现场能接上。",
        row["task_ref"],
        severity="warning",
    )


_IDENTITY_CHANGED = (IDENTITY_CHANGED, "该工序已删除或被替换，无法继续调整。")
#: 建稿时已退出本次试调的来源成员（``TrialOrigin.exit_reasons``）只读、不能改的原因；它们不进现场约束，不阻断其余工序。
_EXITED: Dict[str, Tuple[str, str]] = {
    IDENTITY_CHANGED: _IDENTITY_CHANGED,
    BATCH_WITHDRAWN: (BATCH_WITHDRAWN, "这道工序所在批次已在当前正式计划撤出，不参与本次试调，只能查看。"),
}


def trial_operation_label(batch_id: str, op: Mapping[str, Any]) -> str:
    """Neutral display label of one trial operation ``op`` (``batch_operation_label``)."""
    return batch_operation_label(batch_id, op["piece_id"], op["seq"], op["op_type_name"])


def member_left_issue(code, task_ref):
    """Why the row ``task_ref`` holds no current work: out of the trial since the draft was created
    (``TrialOrigin.exit_reasons``), or its operation deleted or replaced since (``IDENTITY_CHANGED``)."""
    return issue(*_EXITED[code], task_ref)
_EXECUTION_UNPROVEN = ("execution_unproven", "这道工序的报工记录有问题，不能用试调改安排。请到现场记录核对后重试。")
_EXECUTION_PROTECTED = ("execution_protected", "这道工序已经开工、报工或完工，不能用试调改安排。")
_EXECUTION_CONTINUATION = ("execution_protected", "这道工序正在连续占机到预计完工，不能用试调改安排。")


class TrialProtection:
    """Why a row or an unarranged member cannot be changed, by this check's live work (``TrialLiveWork``): its
    identities and whether a completed anchor still stands are judged there once for every reader. ``cycles`` are this
    check's proven merged external cycles by member operation id (``ExecutionAnchors.cycles``); ``dispositions`` are
    the live execution facts of open trial batches by operation id (``ExecutionAnchors.dispositions``)."""

    def __init__(
        self,
        live,
        pinned,
        cycles,
        live_work,
        dispositions: Mapping[int, ExecutionFact],
        left_reasons: Mapping[str, str],
    ):
        self.pinned = pinned
        self.cycles = cycles
        self.live_work = live_work
        self.dispositions = dispositions
        self.execution = live["execution"]
        self.left_reasons = left_reasons

    def check(self, row):
        """Why ``row`` cannot be changed, or None. A row settled out of the trial (``left_reasons``: exited before
        creation or deleted/replaced since) reports why it left; a live row checks execution protection and batch pin.
        Being unchangeable does not mean being out of the trial: a reported, completed or pinned row still takes part
        and still occupies its resources."""
        # 正式计划里的锁定标记不再起作用：已开工/报工/完工与实绩锚由 _execution 拦，当前钉死批次由 _pinned 拦，不重排时段在核对时给黄灯提示。
        left_reason = self.left_reasons.get(row["row_ref"])
        if left_reason is not None:
            return member_left_issue(left_reason, row["task_ref"])
        return self._execution(row) or self._pinned(row)

    def check_unarranged(self, operation_ref, member):
        """An unarranged work member (participating or closed out at creation; exited members stay out of the check):
        permanent identity is always checked so deletion/replacement blocks and leaves ``effective_refs``; live
        execution protection applies only to participating members so untouched closed-out ones are not flagged. The
        issue names its batch and permanent operation ref, so each split piece stays distinct."""
        if member["exit_reason"] is not None:
            return None
        op = member["operation"]
        found = self._unarranged_block(operation_ref, op["id"], participating=member["participating"])
        if found is None:
            return None
        code, message = found
        batch_id = member["batch"]["batch_id"]
        return {
            "code": code,
            "message": f"{trial_operation_label(batch_id, op)}：{message}",
            "severity": "blocker",
            "batch_id": batch_id,
            "operation_ref": operation_ref,
        }

    def _unarranged_block(self, operation_ref, op_id, *, participating: bool):
        if not self.live_work.live_identity(op_id, operation_ref):
            return _IDENTITY_CHANGED
        if not participating:
            return None
        return self._live_execution_issue(operation_ref, op_id)

    def _live_execution_issue(self, operation_ref, op_id):
        """The live execution record's own bar on arranging the operation: invalid reports block; completed or WIP
        continuation operations stay fixed; a paused internal operation's future remainder is movable; unreported
        operations are freely movable."""
        execution = self.execution[operation_ref]
        if execution["data_quality"] == "invalid":
            return _EXECUTION_UNPROVEN
        state = execution["execution_state"]
        if state == "unreported":
            return None
        if state == "complete":
            return _EXECUTION_PROTECTED
        fact = self.dispositions.get(op_id)
        if fact is not None:
            if fact.disposition_kind == "paused":
                return None
            if fact.disposition_kind == "continuation":
                return _EXECUTION_CONTINUATION
        return _EXECUTION_PROTECTED

    def _pinned(self, row):
        pinned_seed = self.pinned.get(row["original"]["operation"]["id"])
        return pinned_issue(row, pinned_seed, changed=False) if pinned_seed is not None else None
    def _execution(self, row):
        """A row the source or its draft fixed at completed actuals no longer stands once that completion is not the
        live one (the draft's verdict is ``TrialLiveWork.standing_completions``); a row fixed at its merged external
        group's actual cycle once this check no longer proves the group's cycle (``cycles``)."""
        original, ref = row["original"], row["task_ref"]
        op_id = original["operation"]["id"]
        op_ref = row["operation_ref"]
        orig_anchor = original.get("execution_anchor")
        source_basis = original["source_basis_kind"]
        orig_is_completed = source_basis == "execution_seed" or (
            orig_anchor is not None and orig_anchor["basis"] == "completed_actuals"
        )
        orig_is_merged = source_basis == "group_actual_derived" or (
            orig_anchor is not None and orig_anchor["basis"] == "merged_external_actuals"
        )
        anchor_is_continuation = orig_anchor is not None and orig_anchor["basis"] == "wip_continuation"
        source_is_continuation = original["source_retention_reason"] == RetentionReason.WIP_CONTINUATION.value
        if orig_is_completed and not (
            op_ref in self.live_work.standing_completions
            if orig_anchor is not None
            else same_completion(original["execution"], self.execution[op_ref])
        ):
            return issue(
                "scenario_execution_anchor_outdated",
                "这道工序原排产依据的报工记录已撤销或变更，不能继续调整或采用，请重新排产。",
                ref,
            )
        if orig_is_merged and op_id not in self.cycles:
            return issue(
                "scenario_execution_anchor_outdated",
                "这道工序原排产依据的合并外协组报工记录已撤销或变更，不能继续调整或采用，请重新排产。",
                ref,
            )
        fact = self.dispositions.get(op_id)
        fact_kind = None if fact is None else fact.disposition_kind
        if (
            (anchor_is_continuation and fact_kind != "continuation")
            or (source_is_continuation and fact_kind not in ("continuation", "paused"))
        ):
            return issue(
                "scenario_execution_anchor_outdated",
                "这道工序原排产依据的在制续占记录已变更，不能继续调整或采用，请重新排产。",
                ref,
            )
        live_issue = self._live_execution_issue(op_ref, op_id)
        if live_issue is not None:
            return issue(*live_issue, ref)
        if op_id in self.cycles:
            # 还没报工的组员随组按实际周期固定。
            return issue("execution_protected", "合并外协组已有实际记录，整组周期不能单独调整。", ref)
        if fact is not None and fact.disposition_kind == "paused":
            return None
        if original["execution"]["execution_state"] != "unreported":
            return issue(
                "scenario_execution_anchor_outdated",
                "这道工序原排产依据的报工记录已撤销或变更，不能继续调整或采用，请重新排产。",
                ref,
            )
        return None
