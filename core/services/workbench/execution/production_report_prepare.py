"""In-memory batch simulation. No SQL writes, including preview and import checks.

A batch prepared inside its ledger read snapshot reads what it checks on first use; a batch prepared after the
snapshot closes reads it inside it first (``read_report_batch``) and passes those reads to ``prepare_report_batch``,
whose few reads that depend on the check itself (frozen segments, pinned batches) then read at those reads' stamp.
"""

from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any, Dict, FrozenSet, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from core.models.enums import ReportSource
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution import ExecutionProjection, ProductionReport
from core.models.workbench_execution_input import (
    CLOSED_OUT_LOCKED_FIELDS,
    REPORT_FIELDS,
    REQUIRED_FIELDS,
    normalize_report_input,
    processing_hours_apply,
    public_ref,
    reject,
    require_actual_data,
    validate_actual_values,
)
from core.services.execution.ledger_reader import project_loaded_fact_map, project_loaded_operation
from core.services.workbench.command_prefetch import DomainRevisionStamp, revision_stamp
from core.services.workbench.facts.source_revisions import EXECUTION_SOURCE_KEYS
from core.shared.refs import new_ref

from .pause_settlement import EMPTY_PAUSE_SETTLEMENT, PauseSettlement, settle_batch_pauses
from .production_report_check import BatchStep, OperationState, ReportBatchCheck, ReportTrack
from .production_report_dependencies import ReportDependencies
from .production_report_resources import (
    MachineGrant,
    ReportResourceValidator,
    reject_external_inapplicable,
)
from .production_report_validation import (
    AdmittedReportTarget,
    DeferredRead,
    admit_report_target,
    adopted_before_projection,
    execution_facts_changed,
    project_adopted_rows,
    read_now,
    require_current_plan_task,
    require_target_admissible,
)


def normalize_items(items: Any, *, parsed_times: Dict[str, datetime], from_file: bool = False) -> List[Dict[str, Any]]:
    if not isinstance(items, list) or not 1 <= len(items) <= 5000:
        reject("一次报工要填 1 到 5000 行。请调整行数后重新提交。", status=400)
    result = []
    for index, item in enumerate(items, 1):
        try:
            if type(item) is not dict or set(item) != {"action", "ref", "payload"}:
                reject("报工行的内容不完整。请核对标红的项后重新提交。", status=400)
            result.append(
                {
                    "action": item["action"],
                    "ref": public_ref(item["ref"]),
                    "payload": normalize_report_input(
                        item["action"], item["payload"], parsed_times=parsed_times, from_file=from_file
                    ),
                }
            )
        except WorkbenchCommandRejected as exc:
            exc.row_number = index
            raise
    return result


@dataclass(frozen=True)
class PreparedReportBatch:
    """一批已逐行准入、整批核对过的报工：``rows`` 是逐行结果，``appended`` 是要写入的修订（报工与修订编号已分配，
    录入时刻到提交时再盖），``operation_refs`` 是涉及的工序，``prepared_at`` 是准备时的时钟，``machine_grants`` 是
    要随这批报工永久加入的 (工号, 设备编号) 授权：现场表单在人员只凭技能对得上时选了「永久加入授权并提交」，这批在
    同一写事务里核过它们都还没有授权行（``ReportResourceValidator.validate``）。"""

    rows: List[Dict[str, Any]]
    appended: List[Dict[str, Any]]
    operation_refs: List[str]
    operation_reports: Mapping[str, Sequence[ProductionReport]]
    prepared_at: datetime
    machine_grants: Tuple[MachineGrant, ...]
    pause_settlement: PauseSettlement
    preview_deltas: Optional[Dict[str, Dict[str, Any]]]

    def materialize(self, now: datetime) -> None:
        """Stamp commit-time timestamps onto the already-allocated report/revision identities."""
        stamp = now.isoformat(timespec="seconds")
        recheck_now = now < self.prepared_at
        for row in self.appended:
            if recheck_now:
                validate_actual_values(row["values"], now)
            if row["sequence"] == 1:
                row["recorded_at"] = stamp
            row["revision_at"] = stamp


def _merge_revision_state(
    action: str,
    old_values: Mapping[str, Any],
    old_cover: bool,
    payload: Mapping[str, Any],
    *,
    from_file: bool,
) -> Tuple[Dict[str, Any], bool]:
    """合并已有报工的修订字段与临时顶班标志；补齐严禁覆写已有项，也不得借机取消或转授权已有的临时顶班。"""
    values = dict(old_values)
    for key in REPORT_FIELDS:
        if key not in payload:
            continue
        if action == "supplement" and old_values[key] not in (None, "") and old_values[key] != payload[key]:
            message = (
                "文件导入只能补齐原报工的空项，不能改动已经填过的内容。请在文件里恢复原值，或到「现场记录」打开原单点「更正」。"
                if from_file
                else "已有的报工记录不能用「补齐」盖掉。请改用「更正」。"
            )
            reject(message, "constraint_conflict", 409)
        values[key] = payload[key]
    same_pair = (
        values["actual_machine_ref"] == old_values["actual_machine_ref"]
        and values["actual_operator_ref"] == old_values["actual_operator_ref"]
    )
    if action == "supplement" and old_cover and same_pair:
        if ("temporary_cover" in payload and payload["temporary_cover"] is False) or payload[
            "grant_machine_permission"
        ]:
            reject(
                "已有的临时顶班标记不能用「补齐」取消或改为授权，请改用「更正」并填写原因。",
                "constraint_conflict",
                409,
            )
    if "temporary_cover" in payload:
        cover = payload["temporary_cover"]
    else:
        cover = old_cover and same_pair
    return values, cover


def _revision_reason(item: Mapping[str, Any], action: str, *, from_file: bool) -> str:
    """实际形成已有报工修订时的原因：更正与表单手写原因原样保留；补齐未填（或仅空白）时按真实入口生成缺省说明。"""
    if from_file:
        return "Excel 导入补齐原报工"
    reason = item["payload"]["reason"]
    if action == "supplement" and not reason.strip():
        return "表单补齐原报工"
    return reason


# 已结案原单修改锁定项的拒绝说明，键为 (from_file, hours_applicable)。
_CLOSED_OUT_LOCKED_MESSAGES: Dict[Tuple[bool, bool], str] = {
    (True, True): (
        "已结案批次不能修改数量、起止时间和设备人员。"
        "请恢复锁定列原值；保留原报工单号仅可补齐空备注，"
        "修改有效工时或已填备注请到「现场记录」打开原单点「更正」。"
    ),
    (True, False): (
        "已结案批次不能修改数量、起止时间和设备人员。"
        "请恢复锁定列原值；保留原报工单号仅可补齐空备注，"
        "修改已填备注请到「现场记录」打开原单点「更正」。"
    ),
    (False, True): ("已结案批次的自制原单仅可补齐空备注，或点「更正」修改有效工时与备注；其余项不能修改。"),
    (False, False): ("已结案批次的外协原单仅可维护备注；其余项不能修改。"),
}


_NEW_REPORT_DEFAULTS: Dict[str, Any] = {key: ("" if key == "remark" else None) for key in REPORT_FIELDS}


def new_report_values(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """新报工各项的值，按字段名取；没填的项见 ``_NEW_REPORT_DEFAULTS``。"""
    return {key: payload.get(key, _NEW_REPORT_DEFAULTS[key]) for key in REPORT_FIELDS}


def _new_row(
    operation_ref: str,
    task: Mapping[str, Any],
    values: Dict[str, Any],
    *,
    source: str,
    declared_operator: str,
    temporary_cover: bool,
    actor: str,
    stamp: str,
    row_number: int,
    report_no: Optional[str] = None,
) -> Dict[str, Any]:
    allocate_number = report_no is None
    return {
        "report_ref": new_ref(),
        "report_no": f"preview-{row_number:08d}" if report_no is None else report_no,
        "allocate_number": allocate_number,
        "operation_ref": operation_ref,
        "recorded_against_task_ref": task["task_ref"],
        "recorded_against_plan_ref": task["plan_ref"],
        "source": source,
        "recorded_at": stamp,
        "revision_ref": new_ref(),
        "sequence": 1,
        "previous_revision_ref": None,
        "action": "create",
        "values": values,
        "temporary_cover": temporary_cover,
        "reason": "",
        "local_operator": actor,
        "declared_operator": declared_operator,
        "revision_at": stamp,
        "receipt_ref": None,
    }


def _result(index: int, ref: str, row: Mapping[str, Any], result: str, action: Optional[str] = None) -> Dict[str, Any]:
    return {
        "row_number": index,
        "action": action or row["action"],
        "ref": ref,
        "report_ref": row["report_ref"],
        "report_no": row["report_no"],
        "revision_ref": row["revision_ref"],
        "operation_ref": row["operation_ref"],
        "reason": "" if result == "unchanged" else row["reason"],
        "result": result,
    }


def _resource_refs(
    items: Sequence[Mapping[str, Any]],
    operation_refs: Sequence[str],
    target_report_refs: Sequence[Optional[str]],
    facts: Mapping[str, Any],
    closed_out: FrozenSet[str],
) -> Tuple[Set[str], Set[str]]:
    """两档预载本批会进入 ``ReportResourceValidator.validate`` 复核的设备与人员：
    已结案与外协工序不复核；仅走历史证据快路径（人机、实际开工与顶班标志均未变）的已有报工行仅入
    ``identity_refs``（核实实体存在且活跃），其余新建或变更行同时入 ``qualification_refs``（预载工种、技能与授权）。"""
    identity_refs: Set[str] = set()
    qualification_refs: Set[str] = set()
    operations = facts["operations"]
    reports = facts["reports"]
    for item, operation_ref, target_report_ref in zip(items, operation_refs, target_report_refs):
        if operation_ref in closed_out:
            continue
        if operations[operation_ref]["source"] == "external":
            continue
        payload = item["payload"]
        if target_report_ref is None:
            machine_ref = payload.get("actual_machine_ref")
            operator_ref = payload.get("actual_operator_ref")
            history_only = False
        else:
            old = reports[operation_ref][target_report_ref][-1]
            old_values = old["values"]
            machine_ref = (
                payload["actual_machine_ref"] if "actual_machine_ref" in payload else old_values["actual_machine_ref"]
            )
            operator_ref = (
                payload["actual_operator_ref"]
                if "actual_operator_ref" in payload
                else old_values["actual_operator_ref"]
            )
            actual_start = payload["actual_start"] if "actual_start" in payload else old_values["actual_start"]
            same_pair = (
                machine_ref == old_values["actual_machine_ref"] and operator_ref == old_values["actual_operator_ref"]
            )
            cover = (
                payload["temporary_cover"] if "temporary_cover" in payload else (old["temporary_cover"] and same_pair)
            )
            history_only = cover == old["temporary_cover"] and same_pair and actual_start == old_values["actual_start"]
        for value in (machine_ref, operator_ref):
            if value:
                identity_refs.add(value)
                if not history_only:
                    qualification_refs.add(value)
    return identity_refs, qualification_refs


def _report_resources(conn, items, operation_refs, target_report_refs, before, closed_out) -> ReportResourceValidator:
    """A validator with the resources the batch's rows name preloaded in two tiers (``_resource_refs``)."""
    resources = ReportResourceValidator(conn)
    identity_refs, qualification_refs = _resource_refs(items, operation_refs, target_report_refs, before, closed_out)
    if identity_refs:
        resources.preload(identity_refs, qualification_refs=qualification_refs)
    return resources


class ReportBatchReads(NamedTuple):
    """What checking a batch reads besides its ``before`` facts, read inside the ledger read snapshot: the resources
    its rows name with their operators' skills and authorizations, its batches' routes with the ledger facts of
    every operation on them, and the domain revision stamp of that snapshot."""

    resources: ReportResourceValidator
    dependencies: ReportDependencies
    stamp: DomainRevisionStamp


def read_report_batch(
    ledger_scope,
    items,
    *,
    operation_refs: Sequence[str],
    before: Dict[str, Any],
    closed_out: FrozenSet[str],
    supplement_targets: Sequence[Optional[str]],
) -> ReportBatchReads:
    """Inside ``ledger_scope``'s read snapshot, read everything ``prepare_report_batch`` of these rows checks against,
    so it can run after the snapshot closes; the arguments are the ones it will be called with."""
    resources = _report_resources(ledger_scope.conn, items, operation_refs, supplement_targets, before, closed_out)
    resources.read_operator_facts()
    dependencies = ReportDependencies(ledger_scope, {})
    dependencies.read_routes(list(before["operations"].values()))
    return ReportBatchReads(resources, dependencies, revision_stamp(ledger_scope.conn, EXECUTION_SOURCE_KEYS))


class _BatchRows:
    """逐行准入并在内存里追加修订。本批的修订只记在复制出的工序报工组与报工链上：批前事实与读快照缓存共用、保持原样。"""

    def __init__(
        self,
        before: Dict[str, Any],
        before_projections: Dict[str, ExecutionProjection],
        closed_out: FrozenSet[str],
        resources: ReportResourceValidator,
        *,
        actor: str,
        parsed_times: Dict[str, datetime],
        now: datetime,
        collect_preview_deltas: bool,
    ):
        self.before, self.before_projections, self.closed_out = before, before_projections, closed_out
        self.resources, self.actor, self.parsed_times = resources, actor, parsed_times
        # 整批共用准备时的时钟：逐行按它核对实际时间、给新修订先盖时刻（提交时 ``materialize`` 按提交时刻重盖）。
        self.now, self.stamp = now, now.isoformat(timespec="seconds")
        self.reports: Dict[str, Dict[str, List[Dict[str, Any]]]] = dict(before["reports"])
        self.facts = dict(before, reports=self.reports)
        self._copied_groups: Set[str] = set()
        self.rows: List[Dict[str, Any]] = []
        self.appended: List[Dict[str, Any]] = []
        self.steps: List[BatchStep] = []
        self.machine_grants: List[MachineGrant] = []
        self.preview_deltas: Optional[Dict[str, Dict[str, Any]]] = {} if collect_preview_deltas else None

    def add(self, item, operation_ref: str, index: int, target: AdmittedReportTarget):
        action = target.action
        closed_out = target.closed_out
        if target.report_ref is not None:
            history = self.reports[operation_ref][target.report_ref]
            if item["action"] != "create" and history[-1]["revision_ref"] != item["payload"]["original_revision_ref"]:
                reject("这条报工记录已经被人改过。请刷新后重新核对再更正。", "stale_write", 409)
            old: Optional[Dict[str, Any]] = history[-1]
        else:
            old = None
        if not closed_out:
            require_current_plan_task(self.facts, operation_ref, task_ref=item["ref"] if action == "create" else None)
        payload = item["payload"]
        from_file = target.from_file
        operation = self.before["operations"][operation_ref]
        values, cover = self._values_and_cover(
            payload, operation_ref, operation, action, old, closed_out=closed_out, from_file=from_file
        )
        grant = payload["grant_machine_permission"]
        reject_external_inapplicable(
            operation, values, temporary_cover=cover, grant_permission=grant, from_file=from_file
        )
        validate_actual_values(values, self.now, parsed_times=self.parsed_times)
        # 已结案的原报工设备人员与起止都保持原值，不按今天的设备人员有效性复核。
        if not closed_out:
            pair = self.resources.validate(
                operation, values, temporary_cover=cover, grant_permission=grant, previous=old, from_file=from_file
            )
            if pair is not None:
                self.machine_grants.append(pair)
        if old is None:
            row = _new_row(
                operation_ref,
                self.facts["current_tasks"][operation_ref],
                values,
                source=payload["source"],
                declared_operator=payload["declared_operator"],
                temporary_cover=cover,
                actor=self.actor,
                stamp=self.stamp,
                row_number=index,
                report_no=payload.get("report_no"),
            )
        elif values == old["values"] and cover == old["temporary_cover"]:
            self.rows.append(_result(index, item["ref"], old, "unchanged", action=action))
            return
        else:
            reason = _revision_reason(item, action, from_file=from_file)
            row = dict(
                old,
                revision_ref=new_ref(),
                sequence=old["sequence"] + 1,
                previous_revision_ref=old["revision_ref"],
                action=action,
                values=values,
                temporary_cover=cover,
                reason=reason,
                local_operator=self.actor,
                declared_operator=payload["declared_operator"],
                revision_at=self.stamp,
                receipt_ref=None,
            )
        if self.preview_deltas is not None:
            if old is None:
                self.preview_deltas[row["revision_ref"]] = {
                    key: values[key] for key in REPORT_FIELDS if values[key] not in (None, "")
                }
            else:
                old_values = old["values"]
                self.preview_deltas[row["revision_ref"]] = {
                    key: values[key] for key in REPORT_FIELDS if values[key] != old_values[key]
                }
        is_fact_step = (
            old is None
            or cover != old["temporary_cover"]
            or any(values[key] != old["values"][key] for key in REQUIRED_FIELDS)
        )
        self.steps.append(BatchStep(len(self.steps) + 1, index, operation_ref, row["report_ref"], row, is_fact_step))
        self._record(row)
        self.appended.append(row)
        self.rows.append(_result(index, item["ref"], row, "committed"))

    def _values_and_cover(self, payload, operation_ref, operation, action, old, *, closed_out, from_file: bool):
        """这一行之后的报工各项与临时顶班标志：新报工按填写的取值，已有报工按补齐、更正合并到它的最新修订上。"""
        if old is None:
            require_actual_data(payload)
            if self.before_projections[operation_ref].completion_basis == "complete_reports":
                message = (
                    "这道工序已经报完工，不能通过文件新增报工。请删掉这一行；如需修改原报工，请到「现场记录」打开原单点「更正」。"
                    if from_file
                    else "这道工序已经报完工，用「新增」不能把完工撤掉。请改用「更正」并填写原因。"
                )
                reject(message, "constraint_conflict", 409)
            return new_report_values(payload), payload.get("temporary_cover", False)
        if closed_out:
            # 已结案退出的工序只有补齐、更正走到这里（新增已被写入许可拒绝），自制仅可改有效工时和备注，外协仅可改备注。
            # 先于补齐的“不能盖掉已填项”核对：Excel 补齐与表单更正改到锁定项都报同一个锁定。
            locked = tuple(
                key for key in CLOSED_OUT_LOCKED_FIELDS if key in payload and payload[key] != old["values"][key]
            )
            if payload.get("temporary_cover", old["temporary_cover"]) != old["temporary_cover"]:
                locked += ("temporary_cover",)
            if payload["grant_machine_permission"]:
                locked += ("grant_machine_permission",)
            if locked:
                message = _CLOSED_OUT_LOCKED_MESSAGES[(from_file, processing_hours_apply(operation["source"]))]
                reject(message, "closed_out_field_locked", 409, fields=locked)
        values, cover = _merge_revision_state(
            action, old["values"], old["temporary_cover"], payload, from_file=from_file
        )
        if not any(values[key] is not None for key in REQUIRED_FIELDS):
            reject("更正后的报工不能清除全部实际数据，请至少保留一项或改用「撤销」。")
        return values, cover

    def add_outsourcing(
        self,
        operation_ref: str,
        index: int,
        *,
        values: Mapping[str, Any],
        declared_operator: str,
    ) -> None:
        """外协同步到货直接写入一道外协工序的定型完工报工：不经过通用稀疏载荷准入，也不构造伪任务编号。"""
        require_target_admissible(self.facts, operation_ref, "create", closed_out=self.closed_out)
        task = require_current_plan_task(self.facts, operation_ref)
        if self.before_projections[operation_ref].completion_basis == "complete_reports":
            reject(
                "这道工序已经报完工，用「新增」不能把完工撤掉。请改用「更正」并填写原因。", "constraint_conflict", 409
            )
        row = _new_row(
            operation_ref,
            task,
            dict(values),
            source=ReportSource.MANUAL.value,
            declared_operator=declared_operator,
            temporary_cover=False,
            actor=self.actor,
            stamp=self.stamp,
            row_number=index,
        )
        self.steps.append(BatchStep(len(self.steps) + 1, index, operation_ref, row["report_ref"], row, True))
        self._record(row)
        self.appended.append(row)
        self.rows.append(_result(index, task["task_ref"], row, "committed"))

    def _record(self, row):
        """把修订接到这条报工的链尾；工序报工组第一次被追加时复制一次，每条报工链构造新列表不改批前共享链。"""
        operation_ref, report_ref = row["operation_ref"], row["report_ref"]
        if operation_ref not in self._copied_groups:
            self.reports[operation_ref] = dict(self.reports.get(operation_ref, {}))
            self._copied_groups.add(operation_ref)
        group = self.reports[operation_ref]
        group[report_ref] = [*group.get(report_ref, ()), row]

    def operation_state(self, after: ExecutionProjection, op_steps: List[BatchStep]) -> OperationState:
        op_ref = after.operation_ref
        before_proj = self.before_projections[op_ref]
        all_steps = tuple(op_steps)
        all_facts = tuple(step for step in all_steps if step.is_fact_step)
        all_track = ReportTrack(all_steps, all_facts, after)
        facts_changed = bool(all_facts) and execution_facts_changed(before_proj, after)
        # 已结案退出当前正式计划的工序不再按已采用依据保护；adopted 轨仅从版前有效原单子集投影。
        if op_ref not in self.closed_out:
            plan_ref = self.before["current_tasks"][op_ref]["plan_ref"]
            adopted_steps = tuple(step for step in all_steps if step.row["recorded_against_plan_ref"] != plan_ref)
            adopted_facts = tuple(step for step in adopted_steps if step.is_fact_step)
            if adopted_facts:
                adopted_before = adopted_before_projection(self.before, before_proj, op_ref, plan_ref)
                if adopted_before is before_proj and len(adopted_facts) == len(all_facts):
                    adopted_after = after
                else:
                    adopted_after = project_adopted_rows(
                        self.before, op_ref, plan_ref, [step.row for step in adopted_steps]
                    )
                adopted = ReportTrack(adopted_steps, adopted_facts, adopted_after)
                check_adopted = (
                    facts_changed
                    if adopted_before is before_proj and adopted_after is after
                    else execution_facts_changed(adopted_before, adopted_after)
                )
            else:
                adopted_before = before_proj
                adopted = ReportTrack((), (), before_proj)
                check_adopted = False
        else:
            adopted_before = before_proj
            adopted = ReportTrack((), (), before_proj)
            check_adopted = False
        return OperationState(
            all=all_track,
            adopted=adopted,
            adopted_before=adopted_before,
            check_adopted=check_adopted,
            check_conflicts=facts_changed or check_adopted,
        )


def _check(
    ledger,
    ledger_scope,
    batch: _BatchRows,
    *,
    dependencies: Optional[ReportDependencies],
    read_later: DeferredRead,
) -> Tuple[PauseSettlement, Dict[str, Sequence[ProductionReport]]]:
    steps_by_op: Dict[str, List[BatchStep]] = {}
    for step in batch.steps:
        steps_by_op.setdefault(step.operation_ref, []).append(step)
    facts, before = batch.facts, batch.before_projections
    # 只改了备注的工序执行事实不变，直接沿用批前投影，也不需要重写 OperationExecutionStates。
    fact_ops = {step.operation_ref for step in batch.steps if step.is_fact_step}
    projections = {
        ref: project_loaded_operation(facts, ref) if ref in fact_ops else before[ref] for ref in facts["operations"]
    }
    states = {
        ref: batch.operation_state(after, steps_by_op[ref]) for ref, after in projections.items() if ref in steps_by_op
    }
    if dependencies is None:
        dependencies = ReportDependencies(ledger_scope, projections)
    else:
        dependencies.projected = projections
    dependencies.prepare([facts["operations"][ref] for ref, state in states.items() if state.check_conflicts])
    ReportBatchCheck(
        ledger=ledger,
        ledger_scope=ledger_scope,
        before=batch.before,
        before_projections=before,
        parsed_times=batch.parsed_times,
        closed_out=batch.closed_out,
        dependencies=dependencies,
        steps=batch.steps,
        states=states,
        read_later=read_later,
    ).run()
    settlement = settle_batch_pauses(
        lambda batch_ids: read_later(partial(ledger.progress_repo.pinned_batch_ids, batch_ids)),
        facts,
        before,
        projections,
        fact_ops=fact_ops,
        steps_by_op=steps_by_op,
    )
    operation_reports: Dict[str, Sequence[ProductionReport]] = {
        ref: projections[ref].reports for ref in sorted(fact_ops)
    }
    return settlement, operation_reports


def _open_batch(
    resources: ReportResourceValidator,
    actor,
    *,
    before: Dict[str, Any],
    closed_out: FrozenSet[str],
    parsed_times: Dict[str, datetime],
    now: datetime,
    collect_preview_deltas: bool = False,
) -> _BatchRows:
    before_projections = project_loaded_fact_map(before).by_ref
    return _BatchRows(
        before,
        before_projections,
        closed_out,
        resources,
        actor=actor,
        parsed_times=parsed_times,
        now=now,
        collect_preview_deltas=collect_preview_deltas,
    )


def _finish_batch(
    ledger,
    ledger_scope,
    batch: _BatchRows,
    *,
    dependencies: Optional[ReportDependencies],
    read_later: DeferredRead,
) -> PreparedReportBatch:
    if batch.steps:
        settlement, operation_reports = _check(
            ledger, ledger_scope, batch, dependencies=dependencies, read_later=read_later
        )
    else:
        settlement, operation_reports = EMPTY_PAUSE_SETTLEMENT, {}
    return PreparedReportBatch(
        rows=batch.rows,
        appended=batch.appended,
        operation_refs=list(batch.before["operations"]),
        operation_reports=operation_reports,
        prepared_at=batch.now,
        machine_grants=tuple(batch.machine_grants),
        pause_settlement=settlement,
        preview_deltas=batch.preview_deltas,
    )


def prepare_admitted_report(
    ledger,
    ledger_scope,
    item,
    actor,
    *,
    operation_ref: str,
    target: AdmittedReportTarget,
    before: Dict[str, Any],
    closed_out: FrozenSet[str],
    parsed_times: Dict[str, datetime],
    now: datetime,
) -> PreparedReportBatch:
    """Prepare one single-form report whose target was already admitted before ticket confirmation."""
    batch = _open_batch(
        _report_resources(ledger.conn, [item], [operation_ref], [target.report_ref], before, closed_out),
        actor,
        before=before,
        closed_out=closed_out,
        parsed_times=parsed_times,
        now=now,
    )
    try:
        batch.add(item, operation_ref, 1, target)
    except WorkbenchCommandRejected as exc:
        exc.row_number = 1
        raise
    return _finish_batch(ledger, ledger_scope, batch, dependencies=None, read_later=read_now)


def prepare_report_batch(
    ledger,
    ledger_scope,
    items,
    actor,
    *,
    operation_refs: Sequence[str],
    before: Dict[str, Any],
    closed_out: FrozenSet[str],
    parsed_times: Dict[str, datetime],
    now: datetime,
    supplement_targets: Sequence[Optional[str]],
    resources: ReportResourceValidator,
    dependencies: Optional[ReportDependencies],
    read_later: DeferredRead,
    collect_preview_deltas: bool = False,
) -> PreparedReportBatch:
    """Admit every normalized report-file row in order at ``now``, simulate its revision and check the whole batch;
    raises the first rejection.

    The rows are checked on ``resources`` (and ``dependencies``, the routes already read, if any); what the check
    itself turns out to need reads through ``read_later``: at the stamp of ``read_report_batch``'s reads once the read
    snapshot has closed (``FactsChanged`` once the database moved), or right away inside it."""
    batch = _open_batch(
        resources,
        actor,
        before=before,
        closed_out=closed_out,
        parsed_times=parsed_times,
        now=now,
        collect_preview_deltas=collect_preview_deltas,
    )
    for index, (item, operation_ref, supplement_target) in enumerate(zip(items, operation_refs, supplement_targets), 1):
        try:
            target = admit_report_target(
                item,
                operation_ref,
                batch.facts,
                closed_out,
                supplement_target=supplement_target,
                from_file=True,
            )
            batch.add(item, operation_ref, index, target)
        except WorkbenchCommandRejected as exc:
            exc.row_number = index
            raise
    return _finish_batch(ledger, ledger_scope, batch, dependencies=dependencies, read_later=read_later)


def prepare_outsourcing_batch(
    ledger,
    ledger_scope,
    *,
    operation_refs: Sequence[str],
    actual_start: str,
    actual_end: str,
    completed_quantity: int,
    declared_operator: str,
    actor: str,
    before: Dict[str, Any],
    closed_out: FrozenSet[str],
    parsed_times: Dict[str, datetime],
    dependencies: Optional[ReportDependencies],
    now: datetime,
) -> PreparedReportBatch:
    """Prepare one typed completion report per outsourcing operation on already-loaded ledger facts."""
    values: Dict[str, Any] = {
        "actual_start": actual_start,
        "actual_end": actual_end,
        "completed_quantity": completed_quantity,
        "effective_processing_hours": None,
        "actual_machine_ref": None,
        "actual_operator_ref": None,
        "remark": "",
    }
    validate_actual_values(values, now, parsed_times=parsed_times)
    batch = _open_batch(
        ReportResourceValidator(ledger.conn),
        actor,
        before=before,
        closed_out=closed_out,
        parsed_times=parsed_times,
        now=now,
    )
    for index, operation_ref in enumerate(operation_refs, 1):
        try:
            batch.add_outsourcing(operation_ref, index, values=values, declared_operator=declared_operator)
        except WorkbenchCommandRejected as exc:
            exc.row_number = index
            raise
    return _finish_batch(ledger, ledger_scope, batch, dependencies=dependencies, read_later=read_now)
