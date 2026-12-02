"""Snapshot-local indexes for immutable identities, locks, frozen arrangements and execution facts."""

from core.errors import ValidationError
from core.models.workbench_preflight import HoldWindowSpec, hold_window, window_label
from core.models.workbench_trial import issue
from core.services.scheduler.run.freeze_window import DISABLED_BY_CONFIG, NOT_HELD
from core.services.workbench.facts.plan_closeout import is_valid_completed_execution
from core.services.workbench.facts.stored_algo_inputs import stored_batch_operation
from core.services.workbench.run.input_runtime import held_arrangements
from core.services.workbench.run.schedule_row_constraints import HOLD_WINDOW_RERUN_NOTE


def prepare_frozen_arrangements(rows, live, *, hold: HoldWindowSpec):
    """正式采用时按来源排产的不重排时段原样保留的完整冻结输入。

    与试调采用复核同一口径：同一份排产输入（``hold`` 是来源排产记下的 ``HoldWindowSpec`` 三态冻结定型，冻结从来源排产的
    起日起算，即 ``live["window_start"]``）、同一份正式计划、同一批要重排的工序，由排产计算同一套保留规则找出。
    时段里的零工时原安排和正式计划的依据对不上时抛 CandidateRunInputError（point_evidence_unproven），由调用方提示。
    """
    version = live["baseline"]["version"]
    if version is None:
        return NOT_HELD
    facts = live["preflight_facts"]
    try:
        config = facts.configuration()
    except ValidationError:
        # 排产参数本身读不出来时，正式采用会直接拦下并说明是哪项参数；这里不替它判冻结。
        return NOT_HELD
    start = live["window_start"]
    hold_bounds = hold_window(hold, start=start, snapshot=config)[0]
    if hold_bounds is None:
        return DISABLED_BY_CONFIG
    moving = _rescheduled_ids(rows, live)
    return held_arrangements(
        facts=facts, prev_version=version, start_dt=start,
        reschedulable_operations=[stored_batch_operation(op) for op in live["facts"]["tables"]["BatchOperations"]
                                  if op["id"] in moving],
        hold_window=hold_bounds)


def _rescheduled_ids(rows, live):
    """采用时会重排的工序：还没有报工的；合并外协组按实际周期固定的成员也参与查找。

    资料不全、会被采用拦下的工序这里不再细分，它们的批次无论如何都采用不了。
    """
    ops = live["capture"].index("BatchOperations", "id")
    result = set()
    for row in rows:
        original = row["original"]
        op_id, anchor = original["operation"]["id"], original.get("execution_anchor")
        if anchor is not None:
            if anchor["basis"] == "merged_external_actuals":
                result.add(op_id)
            continue
        if op_id in ops and live["execution"][row["operation_ref"]]["execution_state"] == "unreported":
            result.add(op_id)
    return result


def frozen_issue(row, seed, *, changed):
    held = "{} 至 {}".format(seed["start_time"].isoformat(sep=" "), seed["end_time"].isoformat(sep=" "))
    # 同批前道跟着时段里的后道一起保留，它自己的安排不一定落在时段里，所以说"因……保持原安排"。
    head = "这道工序在正式计划里排在 {}，因来源排产的不重排时段（{}）要保持原安排，正式采用会原样保留这个安排".format(
        held, window_label(seed["hold_window"]))
    if changed:
        return issue("frozen_arrangement_changed", head + "；试调里的安排和它不同，不能正式采用。"
                     "请从当前正式计划重新发起试调；" + HOLD_WINDOW_RERUN_NOTE, row["task_ref"])
    return issue("task_frozen", head + "，试调不能改它。" + HOLD_WINDOW_RERUN_NOTE, row["task_ref"])


def keeps_frozen(row, seed, span):
    """Whether the row still holds the frozen arrangement; ``span`` is its admitted current interval."""
    current = row["current"]
    return ((current["machine_id"], current["operator_id"]) == (seed["machine_id"], seed["operator_id"])
            and span == (seed["start_time"], seed["end_time"]))


def _completed_anchor_signature(execution):
    return sorted(
        (
            report["actual_start"],
            report["actual_end"],
            report["actual_machine_ref"],
            report["actual_operator_ref"],
        )
        for report in execution["reports"]
    )


_IDENTITY_CHANGED = ("operation_identity_changed", "该工序已删除或被替换，无法继续调整。")
_EXECUTION_UNPROVEN = ("execution_unproven", "这道工序的报工记录有问题，不能用试调改安排。请到现场记录核对后重试。")
_EXECUTION_PROTECTED = ("execution_protected", "这道工序已经开工、报工或完工，不能用试调改安排。")


class TrialProtection:
    def __init__(self, live, frozen, anchors):
        self.frozen = frozen
        self.anchors = anchors
        self.operation_refs = live["preflight_facts"].operation_refs
        self.execution = live["execution"]
        self.admission_execution = live["origin"].admission["execution"]

    def live_identity(self, op_id, operation_ref):
        """Whether the source operation's permanent ref is still the live one (not deleted or replaced since)."""
        return self.operation_refs.get(op_id) == operation_ref

    def check(self, row):
        # 正式计划里的锁定标记不再起作用：已开工做完的由 _execution 拦，按不重排时段保留的由 _frozen 说明是哪个时段。
        op_id, ref = row["original"]["operation"]["id"], row["task_ref"]
        if not self.live_identity(op_id, row["operation_ref"]):
            return issue(*_IDENTITY_CHANGED, ref)
        return self._execution(row) or self._frozen(row)

    def check_unarranged(self, operation_ref, member):
        """An unarranged source member still awaiting work (not closed out), by the same identity and execution
        rules as a row: a member started, reported or completed since (such as a deferred one arranged and
        reported in a later official plan) cannot be left unarranged by the trial. The issue names its batch,
        so that batch's delivery is blocked and no sibling's."""
        found = self._unarranged_block(operation_ref, member["operation"]["id"])
        if found is None:
            return None
        code, message = found
        return {"code": code, "message": message, "severity": "blocker", "batch_id": member["batch"]["batch_id"]}

    def _unarranged_block(self, operation_ref, op_id):
        if not self.live_identity(op_id, operation_ref):
            return _IDENTITY_CHANGED
        return self._live_execution_issue(operation_ref)

    def _live_execution_issue(self, operation_ref):
        """The live execution record's own bar on arranging the operation (its reports are unproven, or it was
        started, reported or completed); None while it is still unreported."""
        execution = self.execution[operation_ref]
        if execution["data_quality"] == "invalid":
            return _EXECUTION_UNPROVEN
        if execution["execution_state"] != "unreported":
            return _EXECUTION_PROTECTED
        return None

    def _frozen(self, row):
        seed = self.frozen.get(row["original"]["operation"]["id"])
        return frozen_issue(row, seed, changed=False) if seed is not None else None

    def _execution(self, row):
        original, ref = row["original"], row["task_ref"]
        op_id = original["operation"]["id"]
        op_ref = row["operation_ref"]
        execution = self.execution[op_ref]
        live_anchor = self.anchors.get(op_id)
        orig_anchor = original.get("execution_anchor")
        source_basis = original["source_basis_kind"]
        orig_is_completed = source_basis == "execution_seed" or (
            orig_anchor is not None and orig_anchor["basis"] == "completed_actuals"
        )
        orig_is_merged = source_basis == "group_actual_derived" or (
            orig_anchor is not None and orig_anchor["basis"] == "merged_external_actuals"
        )
        if orig_is_completed:
            baseline_exec = self.admission_execution[op_ref] if orig_anchor is not None else original["execution"]
            if (
                not is_valid_completed_execution(baseline_exec)
                or not is_valid_completed_execution(execution)
                or _completed_anchor_signature(baseline_exec) != _completed_anchor_signature(execution)
            ):
                return issue(
                    "scenario_execution_anchor_outdated",
                    "这道工序原排产依据的报工记录已撤销或变更，不能继续调整或采用，请重新排产。",
                    ref,
                )
        if orig_is_merged and live_anchor is None:
            return issue(
                "scenario_execution_anchor_outdated",
                "这道工序原排产依据的合并外协组报工记录已撤销或变更，不能继续调整或采用，请重新排产。",
                ref,
            )
        live_issue = self._live_execution_issue(op_ref)
        if live_issue is not None:
            return issue(*live_issue, ref)
        if live_anchor is not None and live_anchor["basis"] == "merged_external_actuals":
            return issue("execution_protected", "合并外协组已有实际记录，整组周期不能单独调整。", ref)
        if original["execution"]["execution_state"] != "unreported":
            return issue(
                "scenario_execution_anchor_outdated",
                "这道工序原排产依据的报工记录已撤销或变更，不能继续调整或采用，请重新排产。",
                ref,
            )
        return None
