"""In-memory batch simulation. No SQL writes, including preview and import checks."""

from dataclasses import dataclass
from datetime import datetime
from typing import AbstractSet, Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_execution_input import (
    CLOSED_OUT_LOCKED_FIELDS,
    REPORT_FIELDS,
    REQUIRED_FIELDS,
    normalize_report_input,
    public_ref,
    reject,
    require_actual_data,
    validate_actual_values,
)
from core.services.execution.ledger_reader import project_loaded_fact_map, project_loaded_operation
from core.shared.refs import new_ref

from .production_report_check import BatchStep, OperationState, ReportBatchCheck, project_rows
from .production_report_dependencies import ReportDependencies
from .production_report_validation import (
    AdmittedReportTarget,
    ReportResourceValidator,
    admit_report_target,
    execution_facts_changed,
    require_current_plan_task,
)


def normalize_items(items: Any, *, parsed_times: Dict[str, datetime]) -> List[Dict[str, Any]]:
    if not isinstance(items, list) or not 1 <= len(items) <= 5000:
        reject("一次报工要填 1 到 5000 行。请调整行数后重新提交。", status=400)
    result = []
    for index, item in enumerate(items, 1):
        try:
            if type(item) is not dict or set(item) != {"action", "ref", "payload"}:
                reject("报工行的内容不完整。请核对标红的项后重新提交。", status=400)
            result.append({"action": item["action"], "ref": public_ref(item["ref"]),
                           "payload": normalize_report_input(item["action"], item["payload"], parsed_times=parsed_times)})
        except WorkbenchCommandRejected as exc:
            exc.row_number = index
            raise
    return result


@dataclass(frozen=True)
class PreparedReportBatch:
    """一批已逐行准入、整批核对过的报工：``rows`` 是逐行结果，``appended`` 是要写入的修订（报工与修订编号已分配，
    录入时刻到提交时再盖），``operation_refs`` 是涉及的工序，``prepared_at`` 是准备时的时钟。"""

    rows: List[Dict[str, Any]]
    appended: List[Dict[str, Any]]
    operation_refs: List[str]
    prepared_at: datetime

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


def _merge(action, original, patch):
    values = dict(original)
    for key in REPORT_FIELDS:
        if key not in patch:
            continue
        if action == "supplement" and original[key] not in (None, "") and original[key] != patch[key]:
            reject("已有的报工记录不能用「补齐」盖掉。请改用「更正」。", "constraint_conflict", 409)
        values[key] = patch[key]
    return values


_NEW_REPORT_DEFAULTS: Dict[str, Any] = {key: ("" if key == "remark" else None) for key in REPORT_FIELDS}


def new_report_key(payload: Mapping[str, Any]) -> Tuple[Any, ...]:
    """新报工各项的值，按 ``REPORT_FIELDS`` 的顺序；没填的项见 ``_NEW_REPORT_DEFAULTS``。"""
    return tuple(payload.get(key, _NEW_REPORT_DEFAULTS[key]) for key in REPORT_FIELDS)


def new_report_values(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """新报工各项的值，按字段名取；没填的项见 ``_NEW_REPORT_DEFAULTS``。"""
    return {key: payload.get(key, _NEW_REPORT_DEFAULTS[key]) for key in REPORT_FIELDS}


def _new_row(
    item,
    operation_ref,
    task,
    values,
    *,
    actor,
    stamp,
    row_number,
    generated_report_nos: AbstractSet[str],
) -> Dict[str, Any]:
    payload = item["payload"]
    allocate_number = "report_no" not in payload
    report_no = payload.get("report_no") or f"preview-{row_number:08d}"
    return {"report_ref": new_ref(), "report_no": report_no, "voided": 0,
            "report_no_generated": report_no in generated_report_nos,
            "allocate_number": allocate_number, "operation_ref": operation_ref,
            "recorded_against_task_ref": task["task_ref"], "recorded_against_plan_ref": task["plan_ref"],
            "source": payload["source"], "recorded_at": stamp,
            "revision_ref": new_ref(), "sequence": 1, "previous_revision_ref": None, "action": "create",
            "values": values, "reason": "", "local_operator": actor, "declared_operator": payload["declared_operator"],
            "revision_at": stamp, "receipt_ref": None}


def _result(index, item, row, result, action=None):
    return {"row_number": index, "action": action or row["action"], "ref": item["ref"], "report_ref": row["report_ref"],
            "report_no": row["report_no"], "revision_ref": row["revision_ref"], "operation_ref": row["operation_ref"],
            "result": result}


def _resource_refs(items, operation_refs, facts, closed_out) -> Set[str]:
    """要按今天的设备人员复核的报工引用的设备人员；已结案工序的报工不复核（见 ``_BatchRows.add``）。"""
    fields = ("actual_machine_ref", "actual_operator_ref")
    refs = {item["payload"][field] for item, operation_ref in zip(items, operation_refs)
            if operation_ref not in closed_out for field in fields if item["payload"].get(field)}
    refs.update(history[-1]["values"][field] for operation_ref, group in facts["reports"].items()
                if operation_ref not in closed_out
                for history in group.values() for field in fields if history[-1]["values"][field])
    return refs


class _BatchRows:
    """逐行准入并在内存里追加修订。本批的修订只记在复制出的工序报工组与报工链上：批前事实与读快照缓存共用、保持原样。"""

    def __init__(self, before: Dict[str, Any], before_projections: Dict[str, ExecutionProjection],
                 closed_out: FrozenSet[str], resources: ReportResourceValidator, by_number: Dict[str, Any], *,
                 actor: str, parsed_times: Dict[str, datetime], now: datetime,
                 generated_report_nos: AbstractSet[str]):
        self.before, self.before_projections, self.closed_out = before, before_projections, closed_out
        self.resources, self.by_number, self.actor, self.parsed_times = resources, by_number, actor, parsed_times
        self.generated_report_nos = generated_report_nos
        # 整批共用准备时的时钟：逐行按它核对实际时间、给新修订先盖时刻（提交时 ``materialize`` 按提交时刻重盖）。
        self.now, self.stamp = now, now.isoformat(timespec="seconds")
        self.reports: Dict[str, Dict[str, List[Dict[str, Any]]]] = dict(before["reports"])
        self.facts = dict(before, reports=self.reports)
        self._copied_groups: Set[str] = set()
        self._copied_chains: Set[str] = set()
        self.rows: List[Dict[str, Any]] = []
        self.appended: List[Dict[str, Any]] = []
        self.steps: List[BatchStep] = []

    def add(self, item, operation_ref: str, index: int, target: AdmittedReportTarget):
        action = target.action
        closed_out = target.closed_out
        if target.report_ref is not None:
            history = self.reports[operation_ref][target.report_ref]
            if item["action"] != "create" and history[-1]["revision_ref"] != item["payload"]["original_revision_ref"]:
                reject("这条报工记录已经被人改过。请刷新后重新核对再更正。", "stale_write", 409)
            old: Optional[Dict[str, Any]] = history[-1]
        else:
            existing = target.existing_by_number
            if existing is not None:
                if existing["operation_ref"] != operation_ref:
                    reject("这个报工单号已经属于另一道工序，不能改到当前工序。请换一个单号。", "constraint_conflict", 409)
                reject("这个报工单号已经有了。请改用「补齐」或「更正」。", "constraint_conflict", 409)
            old = None
        task = (
            None
            if closed_out
            else require_current_plan_task(
                self.facts, operation_ref, task_ref=item["ref"] if action == "create" else None
            )
        )
        values = self._values(item["payload"], operation_ref, action, old, closed_out=closed_out)
        validate_actual_values(values, self.now, parsed_times=self.parsed_times)
        # 已结案的原报工设备人员与起止都保持原值，不按今天的设备人员有效性复核。
        if not closed_out:
            self.resources.validate(self.before["operations"][operation_ref], values,
                                    previous_values=old["values"] if old is not None else None)
        if old is None:
            row = _new_row(item, operation_ref, task, values, actor=self.actor, stamp=self.stamp, row_number=index,
                           generated_report_nos=self.generated_report_nos)
            self.by_number[row["report_no"]] = row
        elif values == old["values"]:
            self.rows.append(_result(index, item, old, "unchanged", action=action))
            return
        else:
            payload = item["payload"]
            row = dict(old, revision_ref=new_ref(), sequence=old["sequence"] + 1, previous_revision_ref=old["revision_ref"],
                       action=action, values=values, reason=payload.get("reason", "Excel 导入补齐原报工"),
                       local_operator=self.actor, declared_operator=payload["declared_operator"],
                       revision_at=self.stamp, receipt_ref=None)
        is_fact_step = old is None or any(values[key] != old["values"][key] for key in REQUIRED_FIELDS)
        self.steps.append(BatchStep(len(self.steps) + 1, index, operation_ref, row["report_ref"], row, is_fact_step))
        self._record(row)
        self.appended.append(row)
        self.rows.append(_result(index, item, row, "committed"))

    def _values(self, payload, operation_ref, action, old, *, closed_out):
        """这一行之后的报工各项：新报工按填写的取值，已有报工按补齐、更正合并到它的最新修订上。"""
        if old is None:
            require_actual_data(payload)
            if self.before_projections[operation_ref].completion_basis == "complete_reports":
                reject("这道工序已经报完工，用「新增」不能把完工撤掉。请改用「更正」并填写原因。", "constraint_conflict", 409)
            return new_report_values(payload)
        if closed_out:
            # 已结案退出的工序只有补齐、更正走到这里（新增已被写入许可拒绝），只能改有效工时和备注。
            # 先于补齐的“不能盖掉已填项”核对：Excel 补齐与表单更正改到锁定项都报同一个锁定。
            locked = tuple(key for key in CLOSED_OUT_LOCKED_FIELDS if key in payload and payload[key] != old["values"][key])
            if locked:
                reject("已结案批次仅允许补齐或更正有效工时和备注，数量、实际起止时间与实际设备人员不能修改。",
                       "closed_out_field_locked", 409, fields=locked)
        return _merge(action, old["values"], payload)

    def _record(self, row):
        """把修订接到这条报工的链尾；工序报工组与报工链第一次被追加时各复制一次。"""
        operation_ref, report_ref = row["operation_ref"], row["report_ref"]
        if operation_ref not in self._copied_groups:
            self.reports[operation_ref] = dict(self.reports.get(operation_ref, {}))
            self._copied_groups.add(operation_ref)
        group = self.reports[operation_ref]
        if report_ref not in self._copied_chains:
            group[report_ref] = list(group.get(report_ref, ()))
            self._copied_chains.add(report_ref)
        group[report_ref].append(row)

    def operation_state(self, after: ExecutionProjection, op_steps: List[BatchStep], *, single: bool) -> OperationState:
        op_ref = after.operation_ref
        existing_facts, existing_after = self._existing(after, op_steps)
        # 已结案退出当前正式计划的工序不再按正式安排和已采用依据保护。
        protected = bool(existing_facts) and op_ref not in self.closed_out
        # 只改备注的修订不动执行事实，不用比对事实签名；一步修订里 existing_after 即 after，未改执行事实（如仅改有效工时）不触发采用与前后道核对。
        facts_changed = (
            any(step.is_fact_step for step in op_steps)
            and execution_facts_changed(self.before_projections[op_ref], after)
        )
        check_adopted = (
            single
            and protected
            and facts_changed
            and existing_facts[0].row["recorded_against_plan_ref"] != self.before["current_tasks"][op_ref]["plan_ref"]
        )
        return OperationState(
            after=after,
            existing_after=existing_after,
            existing_facts=existing_facts,
            check_adopted=check_adopted,
            check_conflicts=facts_changed,
            plan_protected=facts_changed and protected,
        )

    def _existing(self, after: ExecutionProjection, op_steps: List[BatchStep]):
        """本批对批前已有报工的修订里涉及报工数据项（非仅备注）的步骤，及只走这些既有报工修订的终态投影。"""
        op_ref = after.operation_ref
        pre_existing = self.before["reports"].get(op_ref, {})
        existing = [step for step in op_steps if step.report_ref in pre_existing]
        existing_facts = tuple(step for step in existing if step.is_fact_step)
        if not existing_facts:
            return existing_facts, self.before_projections[op_ref]
        if len(existing) == len(op_steps):
            return existing_facts, after
        return existing_facts, project_rows(self.before, op_ref, [step.row for step in existing])


def _check(ledger, ledger_scope, batch: _BatchRows) -> None:
    steps_by_op: Dict[str, List[BatchStep]] = {}
    for step in batch.steps:
        steps_by_op.setdefault(step.operation_ref, []).append(step)
    facts, before = batch.facts, batch.before_projections
    # 只改了备注的工序执行事实不变，直接沿用批前投影。
    fact_ops = {step.operation_ref for step in batch.steps if step.is_fact_step}
    projections = {ref: project_loaded_operation(facts, ref) if ref in fact_ops else before[ref] for ref in facts["operations"]}
    single = len(batch.steps) == 1
    states = {ref: batch.operation_state(after, steps_by_op[ref], single=single)
              for ref, after in projections.items() if ref in steps_by_op}
    dependencies = ReportDependencies(ledger_scope, projections)
    dependencies.prepare(facts["operations"][ref] for ref, state in states.items() if state.check_conflicts)
    downstream_refs = dependencies.downstream_refs(
        facts["operations"][ref] for ref, state in states.items() if state.plan_protected)
    task_map = ledger.task_map(ledger_scope, downstream_refs, facts["plan"]["plan_ref"]) if downstream_refs else {}
    ReportBatchCheck(
        ledger=ledger, ledger_scope=ledger_scope, before=batch.before, before_projections=before,
        parsed_times=batch.parsed_times, closed_out=batch.closed_out, dependencies=dependencies,
        task_map=task_map, steps=batch.steps, steps_by_op=steps_by_op, states=states,
    ).run()


def _open_batch(
    ledger,
    items,
    actor,
    *,
    operation_refs: Sequence[str],
    before: Dict[str, Any],
    closed_out: FrozenSet[str],
    parsed_times: Dict[str, datetime],
    clock,
    preloaded_by_number: Dict[str, Any],
    generated_report_nos: AbstractSet[str],
) -> _BatchRows:
    resources = ReportResourceValidator(ledger.conn)
    resources.preload(_resource_refs(items, operation_refs, before, closed_out))
    now = clock()
    before_projections = project_loaded_fact_map(before).by_ref
    return _BatchRows(
        before,
        before_projections,
        closed_out,
        resources,
        preloaded_by_number,
        actor=actor,
        parsed_times=parsed_times,
        now=now,
        generated_report_nos=generated_report_nos,
    )


def _finish_batch(ledger, ledger_scope, batch: _BatchRows) -> PreparedReportBatch:
    if batch.steps:
        _check(ledger, ledger_scope, batch)
    return PreparedReportBatch(
        rows=batch.rows,
        appended=batch.appended,
        operation_refs=list(batch.before["operations"]),
        prepared_at=batch.now,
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
    clock,
) -> PreparedReportBatch:
    """Prepare one single-form report whose target was already admitted before ticket confirmation."""
    batch = _open_batch(
        ledger,
        [item],
        actor,
        operation_refs=[operation_ref],
        before=before,
        closed_out=closed_out,
        parsed_times=parsed_times,
        clock=clock,
        preloaded_by_number={},
        generated_report_nos=frozenset(),
    )
    try:
        batch.add(item, operation_ref, 1, target)
    except WorkbenchCommandRejected as exc:
        exc.row_number = 1
        raise
    return _finish_batch(ledger, ledger_scope, batch)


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
    clock,
    preloaded_by_number: Dict[str, Any],
    supplement_targets: Sequence[Optional[str]],
    generated_report_nos: AbstractSet[str],
) -> PreparedReportBatch:
    """Admit every normalized row in order, simulate its revision and check the whole batch; raises the first rejection."""
    # 文件按单号补齐：早查已确认的同工序活跃补齐目标直接复用，未命中的走动态索引（含本批前序行新增的单号与别的工序单号）。
    batch = _open_batch(
        ledger,
        items,
        actor,
        operation_refs=operation_refs,
        before=before,
        closed_out=closed_out,
        parsed_times=parsed_times,
        clock=clock,
        preloaded_by_number=preloaded_by_number,
        generated_report_nos=generated_report_nos,
    )
    for index, (item, operation_ref, supplement_target) in enumerate(
        zip(items, operation_refs, supplement_targets), 1
    ):
        try:
            target = admit_report_target(
                item,
                operation_ref,
                batch.facts,
                batch.by_number,
                closed_out,
                supplement_target=supplement_target,
            )
            batch.add(item, operation_ref, index, target)
        except WorkbenchCommandRejected as exc:
            exc.row_number = index
            raise
    return _finish_batch(ledger, ledger_scope, batch)
