"""Business preflight, not a schedule, publication or worker admission."""

from collections import defaultdict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Dict, Mapping, Optional, Tuple, cast

from core.errors import AppError, ValidationError
from core.models.workbench_load_limits import MAX_SOLVE_OPERATIONS
from core.models.workbench_piece_adoption import PieceAdoptionBlocked
from core.models.workbench_preflight import AdmittedRunInput, admit_preflight_input, hold_window, issue, reject
from core.models.workbench_run_compute import CandidateRunInputError
from core.services.execution.ledger_reader import AdmittedExecutionProjections
from core.services.execution.projection import projection_resource_refs
from core.services.scheduler.execution.execution_ledger_guard import cached_ledger_fact_changes
from core.services.scheduler.run.schedule_execution_guardrails import build_execution_guardrails_from_projections
from core.services.workbench.facts.piece_scope import build_piece_operation_work, piece_adoption_scope
from core.services.workbench.facts.plan_closeout import (
    EXITED_BATCH_CODE,
    EXITED_BATCH_MESSAGE,
    MERGED_CYCLE_SPLIT_CODE,
    OfficialScopeResult,
    closeout_scope,
    format_split_merged_cycle_message,
    official_scope,
)
from core.services.workbench.facts.preflight_dependencies import exclude_predecessors, link_chain
from core.services.workbench.facts.production_capture import official_baseline, resolve_active_scope
from core.services.workbench.facts.run_input_rows import (
    assignable_resource_ids,
    batch_ready_date,
    is_protected_operation,
    mutable_classification,
)
from data.repositories.workbench_preflight_facts_repo import WorkbenchActiveScopeRepository

from .input import SelectedScope, selected_rows
from .input_config import run_options
from .input_execution import UNPROVEN_RESOURCE_MESSAGE, ProvenAutoPairChecker, cached_outside_execution
from .input_external import cycle_wire, preflight_external_cycles
from .jobs_facts import closure_projections, run_execution_projections
from .preflight_facts import PreflightFacts
from .preflight_held import held_arrangement_reasons, held_execution_overlap_reasons
from .preflight_result import summarize

if TYPE_CHECKING:
    from core.models.schedule_config_runtime_snapshot import ScheduleConfigSnapshot


@dataclass(frozen=True)
class PreparedPreflight:
    data: dict
    fingerprint: str
    #: 这次检查的排产输入：settings 已补上本次生效的计算时间（``time_budget_seconds``），日期范围与不重排时段三态是
    #: 准入时定型的那一份；签票、排产受理的业务准备与决策读模型都读它。
    run_input: AdmittedRunInput
    capture: Any
    preflight_facts: PreflightFacts
    config_snapshot: Optional["ScheduleConfigSnapshot"]
    #: 这次排产受理的执行范围（``jobs_facts.run_execution_projections``）：整批结案闭包与范围外报工，按工序编号索引。
    execution_projections: AdmittedExecutionProjections
    evaluation_rows: tuple
    #: 本次读到的当前正式计划（``production_capture.official_baseline``），预检与受理共用这一份。
    baseline: Dict[str, Any]
    official_scope: OfficialScopeResult
    #: 这次检查筛出的所选批次、它们的工序与整份分件前后关系，受理的业务准备直接用这一份。检查因分件关系或批次
    #: 缺工艺已带阻断时不进入受理，这时不交出分件前后关系（``piece_scope`` 为 None）。
    selection: SelectedScope
    #: 本次预检已按批次解析过的 (ready_day, ready_date_invalid)，同次受理构造 Batch 模型时直接复用。
    ready_dates_by_batch: Mapping[str, Tuple[Optional[str], bool]]
    config_error: Optional[ValidationError] = None
    run_options: Any = None
    held_arrangements: Any = None


def task_row(operation_ref, batch, op, projection):
    execution = {
        "execution_state": projection.execution_state,
        "completion_basis": projection.completion_basis,
        "first_actual_start": projection.first_actual_start,
        "confirmed_finish": projection.confirmed_finish,
        "remaining_quantity": projection.remaining_quantity,
        "data_quality": projection.data_quality,
        "known_completed_quantity": projection.known_completed_quantity,
        "unknown_record_count": projection.unknown_record_count,
    }
    return {
        "operation_ref": operation_ref,
        "operation_code": op["op_code"],
        "op_id": op["id"],
        "batch_ref": batch["ref"],
        "batch_id": batch["batch_id"],
        "sequence": op["seq"],
        "piece_id": op["piece_id"],
        "label": op["op_type_name"],
        "source": op["source"],
        "status": "eligible",
        "issues": [],
        "predecessor_refs": [],
        "has_execution_facts": bool(projection.reports),
        "execution": execution,
    }


def operation_gaps(checks, batch, op, *, ready_date_invalid: bool):
    gaps = checks.fields(batch, op)
    if ready_date_invalid:
        gaps.append(issue("ready_date_invalid", "批次的齐套日期格式不对。请到批次管理改正。"))
    return gaps


def _classification_gaps(checks, batch, op, external_cycle, *, ready_date_invalid: bool):
    if external_cycle is None:
        return operation_gaps(checks, batch, op, ready_date_invalid=ready_date_invalid)
    return checks.protected_resources(op)


def classify(
    checks,
    batch,
    op,
    projection,
    settings,
    ready_reasons,
    *,
    external_cycle,
    ready_day: Optional[str],
    ready_date_invalid: bool,
):
    # 已有报工的工序与按实际周期推导的合并外协组成员不在这里核对外协周期记录：其中活跃批次的外协工序由受理准入
    # （input_external.verified_external_contexts，runs/preview 同样经过）按同一份 PreflightChecks.external_context 结论把关。
    if is_protected_operation(projection):
        reasons = [issue("actuals_preserved", "这道工序已有报工记录，原记录保留，整道工序不重排。")]
        reasons.extend(projection.data_gaps)
        if projection.execution_state != "complete":
            reasons.append(issue("remaining_execution_unresolved", "这道工序已经开工；剩下的数量要先在现场记录里确认，暂时不能重排。"))
        return "protected", reasons
    gaps = _classification_gaps(checks, batch, op, external_cycle, ready_date_invalid=ready_date_invalid)
    if gaps:
        return "blocked", gaps + checks.resources(op)
    if external_cycle is not None:
        return "protected", [issue("external_group_actuals_preserved", "合并外协组已有实际记录，整组保留同一固定周期。")]
    return mutable_classification(checks, op, settings, ready_reasons, ready_day=ready_day)


def batch_dependencies(batch, operations, rows, *, piece_selection):
    """链接这批工序的前后关系，返回 (阻断原因, 这批在整份分件前后关系里的工序)。

    ``piece_selection`` 表示所选范围里有分件工序：受理按整份范围的分件前后关系排（``SelectedScope.piece_scope``），
    非空批次统一经 ``build_piece_operation_work`` 按阶段序建出前后关系并链接，整份范围再经 ``piece_adoption_scope``
    按 ``op_id`` 排序一次。"""
    if not piece_selection or not operations:
        link_chain(rows)
        return [], ()
    try:
        works = build_piece_operation_work(operations, {batch["batch_id"]: batch["quantity"]})
    except PieceAdoptionBlocked as exc:
        problem = issue(exc.code, str(exc), batch_ref=batch["ref"])
        for row in rows:
            if row["status"] != "protected":
                row["status"] = "blocked"
            row["issues"].append(problem)
        return [problem], ()
    by_id = {row["op_id"]: row for row in rows}
    for work in works:
        exclude_predecessors(by_id[work.op_id], [by_id[key] for key in work.predecessor_op_ids])
    return [], works


class PreflightService:
    def __init__(self, conn):
        self.conn = conn

    def evaluate_input(self, value, *, material_day) -> PreparedPreflight:
        run_input = admit_preflight_input(value)
        with PreflightFacts.open(self.conn) as facts:
            return self.evaluate_prepared(run_input, facts=facts, material_day=material_day)

    def evaluate_prepared(
        self,
        run_input: AdmittedRunInput,
        *,
        facts: PreflightFacts,
        material_day: str,
        fingerprint: Optional[str] = None,
    ) -> PreparedPreflight:
        """material_day is the day whose arrivals decide a reviewed batch's batch-level readiness.

        The shared capture reads the growing tables only in the active closure of the selected batches and the
        newest official plan; the operations reported outside it are read through the ledger."""
        settings, dates = run_input.settings, run_input.dates
        # 排产检查和开始排产都经过这里：在读配置、正式计划与非批次身份前先按 batch_refs 计数，超限立即短路拒绝。
        selected_op_count = WorkbenchActiveScopeRepository(self.conn).selected_operation_count(settings["batch_refs"])
        if selected_op_count > MAX_SOLVE_OPERATIONS:
            reject(f"选中的批次展开后共 {selected_op_count} 道工序，超过单次自动排产上限 {MAX_SOLVE_OPERATIONS} 道，"
                   "排产没有继续。请减少勾选的批次后重新检查。", fields=("batch_refs",))
        facts.capture.bind_scope(resolve_active_scope(self.conn, batch_refs=settings["batch_refs"]))
        effective_fingerprint = facts.fingerprint() if fingerprint is None else fingerprint
        config, config_error = None, None
        try:
            config = facts.configuration()
        except ValidationError as exc:
            config_error = exc
        options = run_options(settings, config) if config is not None else None
        if options is not None:
            settings = {**settings, "time_budget_seconds": options["time_budget_seconds"]}
            run_input = replace(run_input, settings=settings)
        batches, operations = selected_rows(facts, settings["batch_refs"])
        selected_ids = {row["batch_id"] for row in batches}
        baseline = official_baseline(facts.capture)
        version = baseline["version"] or 0
        latest_plan_rows = facts.latest_plan_rows(version)
        closeout_by_batch = closeout_scope(facts.tables["BatchOperations"], selected_ids, latest_plan_rows)
        # 闭包含所选批次的全部工序：这里一次读出它们与上一版正式计划所涉批次的执行投影。
        closure = closure_projections(facts, closeout_by_batch)
        scope = official_scope(
            facts.tables["BatchOperations"],
            facts.operation_refs,
            latest_plan_rows,
            closure.by_ref,
            dates.start,
            prev_version=version,
            context_verdicts=facts.context_verdicts,
            batches_by_id=facts.capture.index("Batches", "batch_id"),
            closeout_by_batch=closeout_by_batch,
        )
        split_reasons = [
            facts.public_issue(
                issue(MERGED_CYCLE_SPLIT_CODE, format_split_merged_cycle_message(split)),
                facts.capture.index("BatchOperations", "id")[split.members[0][0]],
            )
            for split in scope.split_merged_cycles
        ]
        grouped = defaultdict(list)
        for op in operations:
            grouped[op["batch_id"]].append(op)
        exited = scope.already_exited_batch_ids & selected_ids
        closed_selected = selected_ids & scope.closed_out_batch_ids
        split_batch_ids = frozenset(split.batch_id for split in scope.split_merged_cycles)
        cycles, arrangement_reasons = self._external_cycles(
            facts,
            batches,
            operations,
            version=version,
            closed_out_batch_ids=closed_selected,
            split_batch_ids=split_batch_ids,
        )
        checks = facts.checks()
        # 已结案退出的批次再勾进排产：整批阻断，它的工序都已完工，照常按保护列出。
        closeout_reasons = [issue(EXITED_BATCH_CODE, EXITED_BATCH_MESSAGE, batch_ref=batch["ref"], batch_id=batch["batch_id"])
                            for batch in batches if batch["batch_id"] in exited]
        rows, no_route, unready, stage_reasons, dependency_reasons, piece_works = (
            [], [], [], [], [], []
        )
        piece_selection = any(op["piece_id"] is not None for op in operations)
        ready_dates_by_batch: Dict[str, Tuple[Optional[str], bool]] = {}
        for batch in batches:
            ops = grouped[batch["batch_id"]]
            if not ops:
                no_route.append(batch)
            stage_issues = checks.stage_problems(batch["batch_id"])
            stage_blocked = settings["ready_check"] and bool(stage_issues)
            ready_day, ready_date_invalid = batch_ready_date(batch)
            ready_dates_by_batch[batch["batch_id"]] = (ready_day, ready_date_invalid)
            if checks.readiness(batch, material_day) or stage_issues:
                unready.append({"batch_ref": batch["ref"], "batch_id": batch["batch_id"]})
            if stage_blocked:
                stage_reasons.append(
                    issue(
                        "material_stage_invalid",
                        stage_issues[0]["message"],
                        batch_ref=batch["ref"],
                        batch_id=batch["batch_id"],
                    )
                )
            batch_rows = []
            for op in ops:
                operation_ref = facts.operation_refs[op["id"]]
                projection = closure.by_ref[operation_ref]
                external_cycle = cycles.get(op["id"])
                row = task_row(operation_ref, batch, op, projection)
                if stage_blocked:
                    op_ready, release_day = stage_issues, None
                elif external_cycle is not None:
                    op_ready, release_day = (), None
                else:
                    op_ready, release_day = checks.operation_readiness(batch, op, settings)
                row["material_ready_date"] = release_day if release_day != "1900-01-01" else None
                row["status"], row["issues"] = classify(
                    checks,
                    batch,
                    op,
                    projection,
                    settings,
                    op_ready,
                    external_cycle=external_cycle,
                    ready_day=ready_day,
                    ready_date_invalid=ready_date_invalid,
                )
                if stage_blocked and not is_protected_operation(projection):
                    if row["status"] != "skipped":
                        row["issues"].extend(stage_issues)
                    row["status"] = "blocked"
                if external_cycle is not None:
                    row["external_execution_cycle"] = cycle_wire(external_cycle)
                batch_rows.append(row)
            reasons, works = batch_dependencies(batch, ops, batch_rows, piece_selection=piece_selection)
            dependency_reasons.extend(reasons)
            piece_works.extend(works)
            rows.extend(batch_rows)
        # 各批的分件前后关系只取决于本批，整份范围就是各批合在一起；有批次建不出或没有工序时检查已带阻断。
        selection = SelectedScope(
            batches,
            operations,
            piece_adoption_scope(piece_works) if piece_selection and not dependency_reasons and not no_route else None,
        )
        hold = (
            (None, "default")
            if config_error is not None
            else hold_window(run_input.hold_spec, start=dates.start, snapshot=config)
        )
        held, notes, marks, held_obj = self._arrangement_reasons(
            facts, settings, version, batches, operations, rows,
            checks, cycles, start=dates.start, hold_window_bounds=hold[0],
        )
        admitted = run_execution_projections(dates.start, closure, facts=facts)
        outside_reasons, outside_occupancies = self._outside_resource_reasons(
            facts, operations, rows, closed_selected, start=dates.start, held_obj=held_obj, marks=marks,
        )
        held_overlap_reasons = held_execution_overlap_reasons(
            facts,
            operations,
            held_obj,
            outside_occupancies,
            closed_selected,
            active_held_op_ids=marks.keys(),
        )
        outside_official_reasons = self._active_official_execution_reasons(
            facts, version, operations, scope=scope,
        )
        active_seed_reasons = self._active_seed_reasons(facts, version, operations, rows, closed_selected)
        for row in rows:
            row["held"] = marks.get(row["op_id"])
        data = summarize(settings, batches, rows, no_route, unready,
                         closeout_reasons + split_reasons + stage_reasons + dependency_reasons
                         + arrangement_reasons + held + held_overlap_reasons + active_seed_reasons + outside_reasons
                         + outside_official_reasons,
                         notes, hold=hold, dates=dates)
        data["run_options"] = options
        return PreparedPreflight(
            data, effective_fingerprint, run_input, facts.capture, facts,
            config, admitted, tuple(rows),
            baseline=baseline,
            official_scope=scope,
            selection=selection,
            ready_dates_by_batch=ready_dates_by_batch,
            config_error=config_error, run_options=options,
            held_arrangements=held_obj,
        )

    @staticmethod
    def _active_seed_reasons(facts: PreflightFacts, version, operations, rows, closed_selected):
        """窗口内未结案的已完工保护工序必须能按 execution_ledger_guard 形成合法排程种子，预检与受理同源阻断。"""
        candidates = [
            row
            for row in rows
            if row["status"] == "protected"
            and not row.get("external_execution_cycle")
            and row["batch_id"] not in closed_selected
            and row["execution"]["execution_state"] == "complete"
            and row["execution"]["data_quality"] != "invalid"
        ]
        if not candidates:
            return []
        cached_entry = facts.resource_execution.get(version)
        cached_facts = cached_entry[0] if cached_entry is not None else {}
        uncached = [row for row in candidates if row["op_id"] not in cached_facts]
        by_id = {op["id"]: op for op in operations} if uncached else {}
        resource_refs = {
            ref
            for row in uncached
            for ref in projection_resource_refs(facts.execution_projections[row["operation_ref"]])
        }
        resources = (
            {item["ref"]: item for item in facts.ledger.reader.resources(facts.ledger, resource_refs)}
            if resource_refs
            else {}
        )
        message = (
            "已完工工序的报工起止时间相同、时段不连续或实际资源不可用，无法作为本次窗口内的排程种子；"
            "请到现场记录核对报工起止时间，或将排产开始日期调到该批次完工之后。"
        )
        blockers = []
        for row in candidates:
            cached = cached_facts.get(row["op_id"])
            if cached is not None:
                has_reasons = bool(cached.execution_protection_reasons)
            else:
                op = by_id[row["op_id"]]
                projection = facts.execution_projections[row["operation_ref"]]
                changes = cast(
                    dict,
                    cached_ledger_fact_changes(
                        facts.ledger,
                        projection,
                        resources,
                        source=op["source"],
                        setup_hours=op["setup_hours"],
                        unit_hours=op["unit_hours"],
                    ),
                )
                has_reasons = bool(changes["execution_protection_reasons"])
            if has_reasons:
                row["issues"].append(issue("execution_review_required", message))
                blockers.append(
                    issue(
                        "execution_review_required",
                        message,
                        operation_ref=row["operation_ref"],
                        operation_code=row["operation_code"],
                        batch_ref=row["batch_ref"],
                    )
                )
        return blockers

    @staticmethod
    def _outside_resource_reasons(facts: PreflightFacts, operations, rows, closed_selected, *, start, held_obj, marks):
        """范围外已完工非点事件零时长报工仅阻断用到其设备/人员的工序，与受理、求解、采用、试调保持同一口径。

        受理的执行范围（整批结案闭包与范围外报工）已装入 ``facts.execution_projections``。"""
        seeded_refs = {
            op_ref
            for op in operations
            if op["batch_id"] not in closed_selected
            for op_ref in (facts.operation_refs[op["id"]],)
            if facts.execution_projections[op_ref].execution_state == "complete"
        }
        try:
            outside_occupancies, unproven_machines, unproven_operators = cached_outside_execution(
                facts, facts.execution_projections, seeded_refs, start
            )
        except CandidateRunInputError as exc:
            return list(exc.issues), ()
        if not unproven_machines and not unproven_operators:
            return [], outside_occupancies
        by_id = {op["id"]: op for op in operations}
        held_by_op = {seed["op_id"]: seed for seed in (held_obj.seed_results if held_obj is not None else ())}
        pair_checker: Optional[ProvenAutoPairChecker] = None
        blockers = []
        newly_blocked_refs = set()
        affected_batches = set()
        for row in rows:
            if row["source"] != "internal" or row["status"] not in ("eligible", "auto_assign_required"):
                continue
            op = by_id[row["op_id"]]
            held_seed = held_by_op.get(op["id"])
            if held_seed is not None:
                blocked_by_outside = (
                    held_seed["machine_id"] in unproven_machines
                    or held_seed["operator_id"] in unproven_operators
                )
            else:
                eff_machine, eff_operator = assignable_resource_ids(
                    op["machine_id"], op["operator_id"], {item["code"] for item in row["issues"]}
                )
                fixed_unproven = (
                    (eff_machine is not None and eff_machine in unproven_machines)
                    or (eff_operator is not None and eff_operator in unproven_operators)
                )
                if not fixed_unproven and row["status"] == "auto_assign_required":
                    if pair_checker is None:
                        required_op_type_ids = frozenset(
                            by_id[item["op_id"]]["op_type_id"]
                            for item in rows
                            if item["source"] == "internal" and item["status"] == "auto_assign_required"
                        )
                        pair_checker = ProvenAutoPairChecker(
                            facts.capture.resource_facts(), required_op_type_ids=required_op_type_ids
                        )
                    auto_exhausted = (
                        not pair_checker.has_pair(
                            op["op_type_id"],
                            machine_id=eff_machine,
                            operator_id=eff_operator,
                            excluded_machines=unproven_machines,
                            excluded_operators=unproven_operators,
                        )
                        and pair_checker.has_pair(
                            op["op_type_id"],
                            machine_id=eff_machine,
                            operator_id=eff_operator,
                        )
                    )
                else:
                    auto_exhausted = False
                blocked_by_outside = fixed_unproven or auto_exhausted
            if blocked_by_outside:
                problem = issue("execution_resource_interval_unknown", UNPROVEN_RESOURCE_MESSAGE)
                row["status"] = "blocked"
                row["issues"].append(problem)
                marks.pop(row["op_id"], None)
                newly_blocked_refs.add(row["operation_ref"])
                affected_batches.add(row["batch_id"])
                blockers.append(
                    issue(
                        "execution_resource_interval_unknown",
                        UNPROVEN_RESOURCE_MESSAGE,
                        operation_ref=row["operation_ref"],
                        operation_code=row["operation_code"],
                        batch_ref=row["batch_ref"],
                        batch_id=row["batch_id"],
                    )
                )
        if newly_blocked_refs:
            by_ref = {
                row["operation_ref"]: row
                for row in rows
                if row["batch_id"] in affected_batches
            }
            unsatisfied = set(newly_blocked_refs)
            for row in sorted(by_ref.values(), key=lambda item: (item["sequence"], item["op_id"])):
                if row["status"] == "protected":
                    continue
                triggered = [by_ref[pred_ref] for pred_ref in row["predecessor_refs"] if pred_ref in unsatisfied]
                if not triggered:
                    continue
                if row["status"] == "blocked":
                    unsatisfied.add(row["operation_ref"])
                    continue
                was_active = row["status"] in ("eligible", "auto_assign_required")
                row["status"] = "skipped"
                for previous in triggered:
                    row["issues"].append(
                        issue(
                            "predecessor_excluded",
                            "前道工序没有进这次排产，也没有可信的完工记录，后道工序不能跳过它单独排。",
                            related_operation_ref=previous["operation_ref"],
                            predecessor_sequence=previous["sequence"],
                        )
                    )
                if was_active:
                    unsatisfied.add(row["operation_ref"])
                    marks.pop(row["op_id"], None)
        return blockers, outside_occupancies

    @staticmethod
    def _guard_error_issue(facts: PreflightFacts, exc: AppError):
        details = cast(dict, exc.details)
        problem = issue(details["reason"], exc.message)
        op_id = details.get("op_id")
        if op_id is not None:
            op = facts.capture.index("BatchOperations", "id").get(op_id)
            if op is not None:
                return facts.public_issue(problem, op)
        return problem

    @staticmethod
    def _active_official_execution_reasons(
        facts: PreflightFacts, version, operations, *, scope: OfficialScopeResult
    ):
        """未勾选但仍留在上一版正式计划活跃未结案范围内的工序，按与受理同源的台账守卫预先阻断。

        活跃正式范围取自上一版正式计划自身的行；没有正式计划时它是空的。"""
        outside_official_op_ids = scope.active_official_op_ids - {op["id"] for op in operations}
        if not outside_official_op_ids:
            return []
        try:
            build_execution_guardrails_from_projections(
                [],
                prev_version=version,
                execution_projections=facts.admitted_execution(),
                facts=facts,
                guarded_op_ids=outside_official_op_ids,
            )
        except AppError as exc:
            return [PreflightService._guard_error_issue(facts, exc)]
        return []

    @staticmethod
    def _external_cycles(
        facts: PreflightFacts, batches, operations, *, version, closed_out_batch_ids, split_batch_ids
    ):
        try:
            return (
                preflight_external_cycles(
                    facts,
                    batches,
                    operations,
                    version=version,
                    closed_out_batch_ids=closed_out_batch_ids,
                    split_batch_ids=split_batch_ids,
                ),
                [],
            )
        except AppError as exc:
            # 周期核对不了是这次排产的阻断，不是报工台账没开通。
            return {}, [PreflightService._guard_error_issue(facts, exc)]

    @staticmethod
    def _arrangement_reasons(facts: PreflightFacts, settings, version, batches, operations, rows, checks,
                             cycles, *, start, hold_window_bounds):
        """不重排时段保留的原安排按现在的资料已不成立时在开始前给出阻断或提醒。返回 (阻断原因, 提醒, {工序: 保留标记}, 保留安排结果)。"""
        # 与排产计算查不重排时段的范围一致：这次要重排的工序，加上合并外协组按实际周期派生保留的成员。
        held_ids = {row["op_id"] for row in rows if row["status"] in ("eligible", "auto_assign_required")} | set(cycles)
        return held_arrangement_reasons(
            facts, checks, settings, version, batches, operations,
            held_ids, cycles, start=start, hold_window_bounds=hold_window_bounds,
        )
