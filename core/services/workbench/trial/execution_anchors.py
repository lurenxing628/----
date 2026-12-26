"""Use the scheduler's execution seeds when a trial includes actual production."""

from collections import defaultdict
from datetime import datetime
from typing import AbstractSet, Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple, cast

from core.models.workbench_trial import issue
from core.services.execution.projection import actual_period, execution_report_timeline
from core.services.scheduler.execution.execution_fact_provider import ExecutionFact
from core.services.scheduler.execution.execution_ledger_guard import wip_blocker
from core.services.workbench.facts.plan_closeout import (
    MERGED_CYCLE_SPLIT_CODE,
    MergedExternalCycleSplit,
    format_split_merged_cycle_message,
)
from core.services.workbench.facts.stored_algo_inputs import stored_batch_operation
from core.services.workbench.run.execution_guardrails import inspect_execution_guardrails_from_projections
from core.services.workbench.run.input_external import (
    execution_groups,
    execution_row_groups,
    merged_actual_group_intervals,
)
from core.services.workbench.run.schedule_row_constraints import Segment

#: 一道已报工工序的执行没有通过排产的台账守卫（``ledger_execution_blocked``）：未完工、资料不完整、时段不能表示或资源不可用。
_LEDGER_UNPROVEN = (
    "已有报工工序的实际时间或资源没有通过校验。这不阻止新增或保留试调草稿，"
    "但草稿会标记为当前不能正式采用；请核对现场记录后重新发起试调，仍不行请联系维护人员。"
)
#: 一道已整批结案工序用过的实际设备或人员找不到永久编号（``_closed_out_anchor``）。
_RESOURCE_MISSING = "已开工工序的实际时间或资源不完整，请检查现场记录后重新发起试调。"

#: 一道工序的执行锚：工序主键 → 锚；合并外协组的实际周期：组内工序主键 → (开始, 结束)；没能固定的结案工序：(批次号, 工序主键)。
Anchors = Dict[int, Dict[str, Any]]
Cycles = Dict[int, Tuple[datetime, datetime]]
ClosedUnproven = List[Tuple[str, int]]


class PausedRemainder(NamedTuple):
    """One open trial operation's admitted effective paused remainder (``disposition_kind == 'paused'``)."""

    pause_release_at: datetime
    slot_quantity: int
    paused_at: str
    reason: str


class ExecutionAnchors(NamedTuple):
    """One check's execution facts of the trial rows (``resolve_execution_anchors``), settled once for every reader."""

    #: Each operation's own anchor, by operation id: what a new draft fixes its row at (``attach_execution_anchors``)
    #: and what a check compares an anchored row with.
    anchors: Anchors
    #: The proven actual cycle ``(start, end)`` of every merged external group, by the operation id of each of its
    #: trial rows: a row its draft fixed at its group's cycle stays fixed while its operation is here
    #: (``constraints.build_trial_intervals``, ``protection.TrialProtection``).
    cycles: Cycles
    #: The split cycles and the reported operations whose execution the ledger guard did not admit.
    problems: List[Dict[str, Any]]
    #: Live execution dispositions of open trial batches, by operation id (``completed`` / ``continuation`` / ``paused`` / blocked).
    dispositions: Dict[int, ExecutionFact]
    #: Full active chassis execution dispositions by operation id, consumed directly by trial occupancy checks.
    chassis_execution_facts: Dict[int, ExecutionFact]
    #: The effective continuation tail ``(tail_start, eta, machine_ref, operator_ref)`` of every operation the ledger
    #: guard admitted as a WIP continuation (``_continuation_tails``), by operation id: the one fact a check settles
    #: a trial row's continuation on (``constraints.settle_trial_rows``: role, successor finish, occupancy, downtime),
    #: whether its draft anchored it there or it started since, and occupies an outside one by.
    continuation_tails: Dict[int, Segment]
    #: Admitted effective paused remainders of open trial batches (``_paused_remainders``), by operation id: single
    #: source of truth for pause release time, remaining slot quantity, pause timestamp and reason.
    paused_remainders: Dict[int, PausedRemainder]


def _closure_has_actuals(live, batch_ids: Sequence[str]) -> bool:
    """Anchors and guardrail diagnostics matter when any operation in the closeout closure of ``batch_ids`` has
    reported actual production (reading ``preflight_facts.execution.by_ref``, which covers the full closeout closure
    including operations added after draft creation)."""
    facts = live["preflight_facts"]
    op_refs = facts.operation_refs
    by_ref = facts.execution.by_ref
    closeout = live["closeout_by_batch"]
    return any(
        by_ref[op_refs[op_id]].execution_state != "unreported" for batch_id in batch_ids for op_id in closeout[batch_id]
    )


def _seed_anchor(seed, refs):
    """Fix the actual start/end and the machine/operator the completed or WIP continuation seed used. The ledger guard
    admitted an internal seed's resources only as live permanent refs of their kind (``execution_ledger_guard._resource_id``),
    so ``refs``, the same snapshot's live identities, names each of them; an external seed uses none."""
    arrangement = {"start": seed["start_time"].isoformat(), "end": seed["end_time"].isoformat()}
    for kind in ("machine", "operator"):
        key = seed[kind + "_id"]
        arrangement[kind + "_id"] = key
        arrangement[kind + "_ref"] = None if key is None else refs[(kind, key)]
    if seed["seed_source"] == "wip_continuation":
        return {
            "arrangement": arrangement,
            "basis": "wip_continuation",
            "message": "已开工，按预计完工时间和当前资源连续占机。",
        }
    return {
        "arrangement": arrangement,
        "basis": "completed_actuals",
        "message": "已完工，按实际开完工时间和资源固定。",
    }


def _merged_anchor(start, end):
    """An unreported merged external member fixed at its group's proven actual cycle, on no internal resource."""
    return {
        "arrangement": {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "machine_id": None,
            "machine_ref": None,
            "operator_id": None,
            "operator_ref": None,
        },
        "basis": "merged_external_actuals",
        "message": "合并外协组已有实际记录，整组按同一实际周期固定。",
    }


def _closed_out_anchor(source, projection, keys_by_ref):
    """已整批结案或已退出正式计划的只读实绩锚：一律按真实报工（``projection``）的起止时刻和资源固定，采用时整批退出。
    来源为 ``source`` 的自制工序的资源取报工时间线的主报工（``ReportTimeline.actual_resources``，整道完工取首个正时长段，
    没有正时长段取首条报工），其中设备或人员在有效身份反查（``keys_by_ref``）里找不到时返回 None。"""
    if source == "external":
        machine_id = operator_id = machine_ref = operator_ref = None
    else:
        machine_ref, operator_ref = execution_report_timeline(projection).actual_resources
        machine_id = keys_by_ref.get(("machine", machine_ref))
        operator_id = keys_by_ref.get(("operator", operator_ref))
        if machine_id is None or operator_id is None:
            return None
    return {
        "arrangement": {
            "start": cast(str, projection.first_actual_start),
            "end": cast(str, projection.confirmed_finish),
            "machine_id": machine_id,
            "machine_ref": machine_ref,
            "operator_id": operator_id,
            "operator_ref": operator_ref,
        },
        "basis": "completed_actuals",
        "message": "已整批结案，按实际开完工时间和资源固定，正式采用时退出新计划。",
    }


def _anchor_issue(code: str, message: str, *, batch_id: str, task_ref: Optional[str]):
    item = issue(code, message, task_ref)
    item["batch_id"] = batch_id
    return item


def _operation_problems(
    rows_by_batch: Mapping[str, Mapping[int, Dict[str, Any]]],
    *,
    closed_unproven: Sequence[Tuple[str, int]],
    open_blocked_ids: Sequence[int],
    chassis_facts: Mapping[int, ExecutionFact],
    work_refs: AbstractSet[str],
    operations_by_id: Mapping[int, Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    """逐道工序只生成一次执行阻断原因与定位：有试调行时带 ``task_ref``，无试调行时带 ``batch_id`` 并在文案前写清工序编码。"""
    entries: List[Tuple[str, int, str, str]] = [
        (batch_id, op_id, "execution_anchor_unproven", _RESOURCE_MISSING) for batch_id, op_id in closed_unproven
    ]
    open_blocked = frozenset(open_blocked_ids)
    for op_id, fact in chassis_facts.items():
        in_open = op_id in open_blocked
        if not in_open and fact.ledger_operation_ref not in work_refs:
            continue
        blocker = wip_blocker(fact.execution_protection_reasons)
        if blocker is not None:
            code, base_message = blocker
        elif in_open:
            code, base_message = "execution_anchor_unproven", _LEDGER_UNPROVEN
        else:
            continue
        entries.append((operations_by_id[op_id]["batch_id"], op_id, code, base_message))
    problems: List[Dict[str, Any]] = []
    for batch_id, op_id, code, base_message in sorted(entries):
        batch_rows = rows_by_batch.get(batch_id)
        row = None if batch_rows is None else batch_rows.get(op_id)
        if row is None:
            message = f"工序 {operations_by_id[op_id]['op_code']}：{base_message}"
            task_ref = None
        else:
            message = base_message
            task_ref = row["task_ref"]
        problems.append(_anchor_issue(code, message, batch_id=batch_id, task_ref=task_ref))
    return problems


def _split_problems(splits_by_batch, rows_by_batch):
    """试调批次的合并外协周期分裂：每组一条，带批次，组内第一道落在试调行里的工序给出 ``task_ref``。"""
    problems: List[Dict[str, Any]] = []
    for batch_id in sorted(splits_by_batch):
        batch_rows = rows_by_batch.get(batch_id, {})
        for split in splits_by_batch[batch_id]:
            first_task_ref = next(
                (batch_rows[op_id]["task_ref"] for op_id, *_ in split.members if op_id in batch_rows),
                None,
            )
            item = issue(MERGED_CYCLE_SPLIT_CODE, format_split_merged_cycle_message(split), first_task_ref)
            item["batch_id"] = batch_id
            problems.append(item)
    return problems


def anchored_batch_ids(live):
    """解析执行锚、报合并外协周期分裂的试调批次：参与本次试调的（``TrialOrigin.participating_batch_ids``）与这次结案
    判定里已整批结案的试调批次（``live["closed_out_trial_batch_ids"]``）。建稿时已撤出或工序已被替换、不参与也没有结案的
    批次只作只读背景，不在其中。"""
    return live["origin"].participating_batch_ids | live["closed_out_trial_batch_ids"]


def _closed_out_anchors(batch_ids, rows_by_batch, live) -> Tuple[Anchors, Cycles, ClosedUnproven]:
    """已整批结案的试调批次：每道仍是现场同一永久身份的来源工序按真实报工固定（``_closed_out_anchor``）。已被替换的来源
    工序没有自己的实绩，不伪造结案锚，由 TrialProtection 报 operation_identity_changed。

    这些批次没有分裂的合并外协组（分裂的批次不进这里），组内每道都已有效完工、实际起止相同，所以每道成员自己的实际
    周期就是整组的周期；结案工序不必压成一条求解种子。只有外协工序能成组，组周期只看它们的来源工序行
    （``_closed_out_cycles``）。"""
    facts = live["preflight_facts"]
    keys_by_ref = facts.entity_keys_by_ref
    result: Anchors = {}
    unproven: ClosedUnproven = []
    external = []
    for batch_id in batch_ids:
        for op_id, row in rows_by_batch[batch_id].items():
            if facts.operation_refs.get(op_id) != row["operation_ref"]:
                continue
            op = row["original"]["operation"]
            anchor = _closed_out_anchor(op["source"], facts.execution.by_ref[row["operation_ref"]], keys_by_ref)
            if anchor is None:
                unproven.append((batch_id, op_id))
            else:
                result[op_id] = anchor
            if op["source"] == "external":
                external.append(op)
    return result, _closed_out_cycles(facts, external), unproven


def _closed_out_cycles(facts, external) -> Cycles:
    """结案批次里外协来源工序行 ``external`` 的合并外协组周期：分组只读这些行（``execution_row_groups``，与预检共用；
    分组先读工序编号、缓存未命中再读成员，所以 ``external`` 是可重读的列表），成组的每道工序按这份快照的永久编号取
    自己的实绩求周期；没有外协时不分组。"""
    if not external:
        return {}
    return {
        op_id: cast(Tuple[datetime, datetime], actual_period(facts.execution.by_ref[facts.operation_refs[op_id]]))
        for op_id in execution_row_groups(facts, external)
    }


def _open_anchors(
    batch_ids, rows_by_batch, live
) -> Tuple[Anchors, Cycles, Tuple[int, ...], Dict[int, ExecutionFact], Dict[int, ExecutionFact]]:
    """未结案、未分裂的试调批次：按排产的台账守卫逐道分流（``inspect_execution_guardrails_from_projections``），已证实
    完工的工序按实绩固定，在制续占按尾段固定，暂停让机交出处置不设锚，同组未报工的合并外协成员按该组已证实的实际周期
    固定；守卫拦下的工序交出受阻工序主键，由 ``_operation_problems`` 统一生成一次诊断，不连带同批的健康工序。守卫范围
    是这些批次的全部现有工序（``live["closeout_by_batch"]``），试调来源之后补进同批的工序也在其中。"""
    facts = live["preflight_facts"]
    rows = [row for batch_id in batch_ids for row in rows_by_batch.get(batch_id, {}).values()]
    operations = [stored_batch_operation(row["original"]["operation"]) for row in rows]
    guarded_op_ids = {op_id for batch_id in batch_ids for op_id in live["closeout_by_batch"][batch_id]}
    triage = inspect_execution_guardrails_from_projections(
        operations,
        prev_version=live["baseline"]["version"] or 0,
        execution_projections=facts.execution,
        facts=facts,
        guarded_op_ids=guarded_op_ids,
        evaluated_at=live["evaluated_at"],
    )
    refs = facts.refs
    result: Anchors = {seed["op_id"]: _seed_anchor(seed, refs) for seed in triage.seed_results}
    groups = execution_groups(facts, operations)
    periods = merged_actual_group_intervals(groups, triage.seed_results)
    cycles: Cycles = {op_id: periods[group] for op_id, group in groups.items() if group in periods}
    execution = live["execution"]
    for row in rows:
        op_id = row["original"]["operation"]["id"]
        if op_id in cycles and execution[row["operation_ref"]]["execution_state"] == "unreported":
            result[op_id] = _merged_anchor(*cycles[op_id])
    return result, cycles, triage.blocked_op_ids, triage.execution_facts, triage.chassis_execution_facts


def _chassis_execution_facts(live) -> Dict[int, ExecutionFact]:
    """当试调内没有未结案在制批次时，若在用底盘存在在制工序，经同一台账守卫取出全部底盘执行处置。"""
    execution = live["execution"]
    facts = live["preflight_facts"]
    op_refs = facts.operation_refs
    if not any(
        execution[op_refs[op_id]]["execution_state"] in ("started", "partial")
        for op_id in live["chassis"].plan_rows
        if op_id in op_refs and op_refs[op_id] in execution
    ):
        return {}
    triage = inspect_execution_guardrails_from_projections(
        (),
        prev_version=live["baseline"]["version"] or 0,
        execution_projections=facts.execution,
        facts=facts,
        guarded_op_ids=frozenset(),
        evaluated_at=live["evaluated_at"],
    )
    return triage.chassis_execution_facts


def _continuation_tails(chassis_facts: Mapping[int, ExecutionFact], refs) -> Dict[int, Segment]:
    """每道经台账守卫准入为在制续占的工序（处置 ``continuation``，与排产续占种子同一份事实）的有效尾段：尾段起点到
    预计完工，占实际设备人员；资源按同一快照的现场永久编号（``refs``）给出。"""
    return {
        op_id: (
            cast(datetime, fact.continuation_tail_start),
            cast(datetime, fact.continuation_eta),
            refs[("machine", fact.actual_machine_id)],
            refs[("operator", fact.actual_operator_id)],
        )
        for op_id, fact in chassis_facts.items()
        if fact.disposition_kind == "continuation"
    }


def _paused_remainders(
    dispositions: Mapping[int, ExecutionFact],
    execution_projections: Mapping[str, Any],
) -> Dict[int, PausedRemainder]:
    """每道经台账守卫准入为暂停让机余段（处置 ``paused``）的开放试调工序的有效暂停事实：唯一事实源，供校验与
    投影共享；唯一报工已撤销的开放暂停未获 ``paused`` 处置，不在此映射中。"""
    result: Dict[int, PausedRemainder] = {}
    for op_id, fact in dispositions.items():
        if fact.disposition_kind != "paused":
            continue
        open_pause = execution_projections[cast(str, fact.ledger_operation_ref)].open_pause
        result[op_id] = PausedRemainder(
            pause_release_at=cast(datetime, fact.pause_release_at),
            slot_quantity=cast(int, fact.slot_quantity),
            paused_at=open_pause.paused_at,
            reason=open_pause.reason,
        )
    return result


def resolve_execution_anchors(rows, live) -> ExecutionAnchors:
    """逐道解析执行锚与合并外协组的实际周期（``ExecutionAnchors``），一道工序的报工没有通过校验只报它自己，不误伤同批或
    兄弟批次的健康实绩与合并外协锚。

    试调批次的结案与合并外协周期分裂取 ``project_live`` 这一次的结案判定（``live["official_scope"]``）：已整批
    结案或已退出当前正式计划的批次采用时整批退出，不要求压成一条连续排程种子，但仍生成 completed_actuals 执行锚，
    只读列出真实各段，并交出各组的结案周期。分裂按批次的全部现有工序判定，试调来源之后才补进同批的合并外协工序也算在
    内，所以来源工序都还没报工时照样报出分裂；分裂的批次不生成执行锚，也没有组周期。只有 ``anchored_batch_ids`` 里的
    批次解析执行锚、报分裂。"""
    scope = live["official_scope"]
    closed_out = live["closed_out_trial_batch_ids"]
    anchored = anchored_batch_ids(live)
    splits_by_batch: Dict[str, List[MergedExternalCycleSplit]] = defaultdict(list)
    for split in scope.split_merged_cycles:
        if split.batch_id in anchored:
            splits_by_batch[split.batch_id].append(split)
    # 每批的试调行按工序主键保序归桶：解析执行锚与两类诊断（分裂、没能固定）都查这一份。
    rows_by_batch: Dict[str, Dict[int, Dict[str, Any]]] = {}
    for row in rows:
        operation = row["original"]["operation"]
        rows_by_batch.setdefault(operation["batch_id"], {})[operation["id"]] = row
    problems = _split_problems(splits_by_batch, rows_by_batch)
    result: Anchors = {}
    cycles: Cycles = {}
    closed_unproven: ClosedUnproven = []
    open_blocked_ids: Tuple[int, ...] = ()
    dispositions: Dict[int, ExecutionFact] = {}
    chassis_facts: Optional[Dict[int, ExecutionFact]] = None
    # 只有参与本次试调或已整批结案的试调批次（仍是来源同一永久身份的批次）解析执行锚；已删除、撤出的批次的行只读，不进这里。
    # 未结案的参与批次允许没有试调行（整批无槽或建稿后同批新增工序），仍须按完整结案闭包产出执行锚诊断。
    closed_batch_ids: List[str] = []
    open_batch_ids: List[str] = []
    for batch_id in sorted(live["closeout_by_batch"]):
        if batch_id in anchored and batch_id not in splits_by_batch:
            if batch_id in closed_out:
                if batch_id in rows_by_batch:
                    closed_batch_ids.append(batch_id)
            else:
                open_batch_ids.append(batch_id)
    if _closure_has_actuals(live, closed_batch_ids + open_batch_ids):
        if closed_batch_ids:
            anchors, part_cycles, closed_unproven = _closed_out_anchors(closed_batch_ids, rows_by_batch, live)
            result.update(anchors)
            cycles.update(part_cycles)
        if open_batch_ids:
            anchors, part_cycles, open_blocked_ids, dispositions, chassis_facts = _open_anchors(
                open_batch_ids, rows_by_batch, live
            )
            result.update(anchors)
            cycles.update(part_cycles)
    if chassis_facts is None:
        chassis_facts = _chassis_execution_facts(live)
    problems.extend(
        _operation_problems(
            rows_by_batch,
            closed_unproven=closed_unproven,
            open_blocked_ids=open_blocked_ids,
            chassis_facts=chassis_facts,
            work_refs=live["origin"].work_refs,
            operations_by_id=live["capture"].index("BatchOperations", "id"),
        )
    )
    tails = _continuation_tails(chassis_facts, live["preflight_facts"].refs)
    paused = _paused_remainders(dispositions, live["preflight_facts"].execution.by_ref)
    return ExecutionAnchors(result, cycles, problems, dispositions, chassis_facts, tails, paused)


def attach_execution_anchors(rows, anchors):
    """Fix each anchored row at its execution anchor. The anchors' problems are live diagnostics: every check reads
    them from its own ``resolve_execution_anchors``, never from the draft admission."""
    for row in rows:
        anchor = anchors.get(row["original"]["operation"]["id"])
        if anchor is not None:
            row["original"]["execution_anchor"] = anchor
            row["current"] = anchor["arrangement"]
