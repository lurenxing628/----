"""Business preflight, not a schedule, publication or worker admission."""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, Mapping, Optional, Tuple

from core.errors import AppError, ValidationError
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_SOLVE_OPERATIONS, MAX_WINDOW_BATCHES, too_many_batches
from core.models.workbench_piece_adoption import PieceAdoptionBlocked
from core.models.workbench_preflight import AdmittedRunInput, admit_preflight_input, hold_window, issue, reject
from core.models.workbench_run_adoption import adoption_business_rejection
from core.models.workbench_run_compute import CandidateRunInputError
from core.services.execution.ledger_reader import AdmittedExecutionProjections
from core.services.execution.projection import projection_resource_refs
from core.services.scheduler.execution.execution_ledger_guard import (
    cached_ledger_fact_changes,
    protection_blocker_code,
    protection_blocker_message,
)
from core.services.workbench.facts.piece_scope import batch_piece_work, piece_adoption_scope
from core.services.workbench.facts.plan_closeout import (
    EXITED_BATCH_CODE,
    EXITED_BATCH_MESSAGE,
    MERGED_CYCLE_SPLIT_CODE,
    OfficialScopeResult,
    closeout_scope,
    format_split_merged_cycle_message,
    official_scope,
)
from core.services.workbench.facts.preflight_dependencies import (
    exclude_predecessors,
    fixed_execution_precedence_reasons,
    link_chain,
    propagate_blocked_predecessors,
)
from core.services.workbench.facts.production_capture import official_baseline, scope_at_version
from core.services.workbench.facts.run_input_rows import (
    assignable_resource_ids,
    batch_ready_date,
    continuation_preserved_issue,
    mutable_classification,
)
from core.shared.local_datetime import us_to_datetime
from data.repositories.workbench_preflight_facts_repo import WorkbenchActiveScopeRepository

from .input import SelectedScope, selected_rows
from .input_config import run_options
from .input_execution import (
    AUTO_ASSIGN_MISSING_MACHINE_POOL,
    AUTO_ASSIGN_NO_OPERATOR_COMBINATION,
    OUTSIDE_OCCUPANCY_EXHAUSTED,
    UNPROVEN_RESOURCE_MESSAGE,
    ProvenAutoPairChecker,
    cached_outside_execution,
)
from .input_external import cycle_wire, execution_row_groups, preflight_external_cycles
from .input_runtime import RetainedArrangements
from .jobs_facts import (
    closure_projections,
    internal_reservation_starts,
    occupancy_since,
    run_execution_projections,
)
from .preflight_capacity import preflight_capacity_overview
from .preflight_facts import PreflightFacts
from .preflight_held import held_arrangement_reasons, held_execution_overlap_reasons
from .preflight_result import summarize

if TYPE_CHECKING:
    from core.models.schedule_config_runtime_snapshot import ScheduleConfigSnapshot

#: 续用排产检查票时现场已和签票时不同（正式版本、在用底盘、所选批次或处置语义），预览与受理同一句拒绝。
PREFLIGHT_CHANGED = "排产检查之后批次范围或现场记录有变化，这次排产没有开始。请重新点「开始排产检查」。"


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
    #: 本次预检与同次受理共用的墙钟时刻，用于判断在制工序预计完工是否过期。
    evaluated_at: datetime
    held_arrangements: RetainedArrangements
    config_error: Optional[ValidationError] = None
    run_options: Any = None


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


def classify(
    checks,
    batch,
    op,
    projection,
    settings,
    ready_reasons,
    *,
    external_cycle,
    ledger_changes: Optional[Mapping[str, Any]],
    ready_day: Optional[str],
    ready_date_invalid: bool,
):
    # 已有报工的工序与按实际周期推导的合并外协组成员不在这里核对外协周期记录：其中活跃批次的外协工序由受理准入
    # （input_external.verified_external_contexts，runs/preview 同样经过）按同一份 PreflightChecks.external_context 结论把关。
    is_paused = ledger_changes is not None and ledger_changes["disposition_kind"] == "paused"
    if projection.reports and not is_paused:
        if ledger_changes is not None and ledger_changes["disposition_kind"] == "continuation":
            return "protected", [continuation_preserved_issue(ledger_changes["continuation_eta"])]
        reasons = [issue("actuals_preserved", "这道工序已有报工记录，原记录保留，整道工序不重排。")]
        reasons.extend(projection.data_gaps)
        return "protected", reasons
    if external_cycle is None:
        gaps = checks.fields(batch, op)
        if ready_date_invalid:
            gaps.append(issue("ready_date_invalid", "批次的齐套日期格式不对。请到批次管理改正。"))
    else:
        gaps = checks.protected_resources(op)
    if gaps:
        return "blocked", gaps + checks.resources(op)
    if external_cycle is not None:
        return "protected", [issue("external_group_actuals_preserved", "合并外协组已有实际记录，整组保留同一固定周期。")]
    return mutable_classification(checks, op, settings, ready_reasons, ready_day=ready_day)


def batch_dependencies(batch, operations, rows, *, piece_selection):
    """链接这批工序的前后关系，返回 (阻断原因, 这批在整份分件前后关系里的工序)。

    ``piece_selection`` 表示所选范围里有分件工序：受理按整份范围的分件前后关系排（``SelectedScope.piece_scope``），
    非空批次统一经 ``batch_piece_work`` 按阶段序建出前后关系并链接，整份范围再经 ``piece_adoption_scope``
    按 ``op_id`` 排序一次。"""
    if not piece_selection or not operations:
        link_chain(rows)
        return [], ()
    try:
        works = batch_piece_work(batch["batch_id"], operations, batch["quantity"])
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

    def evaluate_input(self, value, *, material_day, evaluated_at: datetime) -> PreparedPreflight:
        run_input = admit_preflight_input(value)
        with PreflightFacts.open(self.conn) as facts:
            return self.evaluate_prepared(
                run_input, facts=facts, material_day=material_day, evaluated_at=evaluated_at
            )

    def evaluate_prepared(
        self,
        run_input: AdmittedRunInput,
        *,
        facts: PreflightFacts,
        material_day: str,
        evaluated_at: datetime,
        expected_scope: Optional[Tuple[Optional[int], Tuple[str, ...]]] = None,
    ) -> PreparedPreflight:
        """material_day is the day whose arrivals decide a reviewed batch's batch-level readiness.

        The shared capture reads the growing tables only in the active closure of the selected batches and the
        newest official plan; the operations reported outside it are read through the ledger."""
        settings, dates = run_input.settings, run_input.dates
        # 排产检查和开始排产都经过这里：一处求出有效范围（手选 ∪ 最新正式版在用底盘批次），按有效范围把关批次与工序上限，
        # 在绑定闭包与签发指纹/令牌之前写回 settings["batch_refs"]，后续全链只消费这一份。续用检查票传签票时的 expected_scope
        # （正式版本、在用底盘；首检为 None）：版本不同在版本点查后即拒，相同再比底盘，不再数工序、取指纹、读配置或整轮准备。
        scope_repo = WorkbenchActiveScopeRepository(self.conn)
        latest_version = scope_repo.latest_version()
        if expected_scope is not None and expected_scope[0] != latest_version:
            raise WorkbenchCommandRejected("snapshot_stale", PREFLIGHT_CHANGED)
        chassis_batch_refs = scope_repo.active_chassis_batch_refs(latest_version)
        if expected_scope is not None and expected_scope[1] != chassis_batch_refs:
            raise WorkbenchCommandRejected("snapshot_stale", PREFLIGHT_CHANGED)
        selected_batch_refs = sorted(set(settings["batch_refs"]) - set(chassis_batch_refs))
        effective_batch_refs = sorted(set(settings["batch_refs"]) | set(chassis_batch_refs))
        if len(effective_batch_refs) > MAX_WINDOW_BATCHES:
            reject(too_many_batches(MAX_WINDOW_BATCHES), fields=("batch_refs",))
        selected_op_count = scope_repo.selected_operation_count(effective_batch_refs)
        if selected_op_count > MAX_SOLVE_OPERATIONS:
            reject(
                f"本次排产（含自动带入的在用计划批次）共 {selected_op_count} 道工序，超过单次自动排产上限 {MAX_SOLVE_OPERATIONS} 道，"
                "排产没有继续。请减少勾选的批次后重新检查。",
                fields=("batch_refs",),
            )
        if effective_batch_refs != settings["batch_refs"]:
            settings = {**settings, "batch_refs": effective_batch_refs}
            run_input = replace(run_input, settings=settings)
        facts.capture.bind_scope(scope_at_version(self.conn, latest_version, batch_refs=settings["batch_refs"]))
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
        chassis = facts.active_chassis_scope(version)
        closeout_by_batch = closeout_scope(facts.tables["BatchOperations"], selected_ids, chassis.batch_ids)
        # 闭包含所选批次与上一版正式计划在用底盘批次的全部工序：这里一次读出它们的执行投影。
        closure = closure_projections(facts, closeout_by_batch)
        scope = official_scope(
            facts.tables["BatchOperations"],
            facts.operation_refs,
            chassis,
            closure.by_ref,
            dates.start,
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
            operations,
            version=version,
            closed_out_batch_ids=closed_selected,
            split_batch_ids=split_batch_ids,
            evaluated_at=evaluated_at,
        )
        ledger_changes_by_op = self._reported_dispositions(
            facts, operations, closure.by_ref, closed_selected, chassis.plan_rows, evaluated_at=evaluated_at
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
                changes = ledger_changes_by_op.get(op["id"])
                is_paused = changes is not None and changes["disposition_kind"] == "paused"
                is_protected = bool(projection.reports) and not is_paused
                row["status"], row["issues"] = classify(
                    checks,
                    batch,
                    op,
                    projection,
                    settings,
                    op_ready,
                    external_cycle=external_cycle,
                    ledger_changes=changes,
                    ready_day=ready_day,
                    ready_date_invalid=ready_date_invalid,
                )
                if changes is not None:
                    if changes["disposition_kind"] == "continuation":
                        row["execution_disposition"] = "continuation"
                    elif is_paused:
                        row["execution_disposition"] = "paused"
                        row["execution_release_at"] = changes["pause_release_at"].isoformat()
                        row["slot_quantity"] = changes["slot_quantity"]
                if stage_blocked and not is_protected:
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
        closed_out_op_ids = frozenset(op["id"] for op in operations if op["batch_id"] in closed_selected)
        pinned_batch_ids = frozenset(
            batch["batch_id"] for batch in batches if batch["pinned"] and batch["batch_id"] in chassis.batch_ids
        )
        held, notes, marks, held_obj = held_arrangement_reasons(
            facts, checks, settings, version, batches, operations, rows, cycles,
            start=dates.start, hold_window_bounds=hold[0],
            execution_projections=closure.by_ref, closed_out_op_ids=closed_out_op_ids,
            pinned_batch_ids=pinned_batch_ids, ledger_changes_by_op=ledger_changes_by_op,
        )
        since = occupancy_since(
            dates.start,
            internal_reservation_starts(
                held_seeds=held_obj.seed_results,
                continuation_starts=(
                    changes["continuation_tail_start"]
                    for changes in ledger_changes_by_op.values()
                    if changes["disposition_kind"] == "continuation"
                ),
            ),
        )
        admitted = run_execution_projections(since, closure, facts=facts)
        facts.bind_execution_projections(admitted)
        outside_reasons, outside_occupancies, pair_checker, unproven_machines, unproven_operators = (
            self._resource_admission_reasons(
                facts, checks, operations, rows, closed_selected,
                since=since, held_obj=held_obj, marks=marks, ledger_changes_by_op=ledger_changes_by_op,
                include_capacity_types=expected_scope is None,
            )
        )
        active_held_seeds = tuple(seed for seed in held_obj.seed_results if seed["op_id"] in marks)
        held_overlap_reasons = held_execution_overlap_reasons(
            facts, operations, active_held_seeds, outside_occupancies,
            hold_window=held_obj.freeze.hold_window,
            ledger_changes_by_op=ledger_changes_by_op,
        )
        active_seed_reasons = self._active_seed_reasons(facts, operations, rows, ledger_changes_by_op)
        ext_groups = (
            execution_row_groups(facts, operations)
            if any(row["source"] == "external" for row in rows)
            else {}
        )
        precedence_reasons, precedence_warnings, fixed_finish_by_ref, fixed_successor_by_ref = (
            fixed_execution_precedence_reasons(
                rows,
                operations=operations,
                batches=batches,
                checks=checks,
                settings=settings,
                window_start=dates.start,
                ready_dates_by_batch=ready_dates_by_batch,
                ledger_changes_by_op=ledger_changes_by_op,
                cycles=cycles,
                held_seeds=active_held_seeds,
                groups=ext_groups,
            )
        )
        for row in rows:
            row["held"] = marks.get(row["op_id"])
        # 只读排产检查计算有界名义产能概览；受理续检（expected_scope is not None，位于写锁内）绝不重算。
        if expected_scope is None:
            capacity_overview, capacity_warnings = preflight_capacity_overview(
                facts=facts,
                dates=dates,
                batches=batches,
                operations=operations,
                rows=rows,
                checks=checks,
                marks=marks,
                ready_dates_by_batch=ready_dates_by_batch,
                settings=settings,
                pair_checker=pair_checker,
                unproven_machines=unproven_machines,
                unproven_operators=unproven_operators,
                fixed_finish_by_ref=fixed_finish_by_ref,
                fixed_successor_by_ref=fixed_successor_by_ref,
                groups=ext_groups,
            )
        else:
            capacity_overview, capacity_warnings = None, []
        data = summarize(settings, batches, rows, no_route, unready,
                         closeout_reasons + split_reasons + stage_reasons + dependency_reasons + arrangement_reasons
                         + held + held_overlap_reasons + active_seed_reasons + precedence_reasons + outside_reasons,
                         notes + precedence_warnings + capacity_warnings, hold=hold, dates=dates,
                         active_official_op_ids=scope.active_official_op_ids,
                         selected_batch_refs=selected_batch_refs, chassis_batch_refs=chassis_batch_refs,
                         capacity_overview=capacity_overview)
        data["run_options"] = options
        return PreparedPreflight(
            data, facts.fingerprint(), run_input, facts.capture, facts, config, admitted, tuple(rows),
            baseline=baseline, official_scope=scope, selection=selection, ready_dates_by_batch=ready_dates_by_batch,
            evaluated_at=evaluated_at, config_error=config_error, run_options=options, held_arrangements=held_obj,
        )

    @staticmethod
    def _reported_dispositions(
        facts: PreflightFacts,
        operations,
        projections,
        closed_selected,
        plan_rows,
        *,
        evaluated_at: datetime,
    ) -> Dict[int, Dict[str, Any]]:
        """所选未结案且已有报工的工序按唯一处置入口归约一次，预检分类、阻断与同次受理共享结果。"""
        reported_ops = [
            op
            for op in operations
            if op["batch_id"] not in closed_selected and projections[facts.operation_refs[op["id"]]].reports
        ]
        if not reported_ops:
            return {}
        resource_refs = {
            ref
            for op in reported_ops
            for ref in projection_resource_refs(projections[facts.operation_refs[op["id"]]])
        }
        resources = (
            {item["ref"]: item for item in facts.ledger.reader.resources(facts.ledger, resource_refs)}
            if resource_refs
            else {}
        )
        result: Dict[int, Dict[str, Any]] = {}
        for op in reported_ops:
            plan_row = plan_rows.get(op["id"])
            changes = cached_ledger_fact_changes(
                facts.ledger,
                projections[facts.operation_refs[op["id"]]],
                resources,
                source=op["source"],
                setup_hours=op["setup_hours"],
                unit_hours=op["unit_hours"],
                planned_end=None if plan_row is None else us_to_datetime(plan_row["end_us"]),
                evaluated_at=evaluated_at,
            )
            if changes is not None:
                result[op["id"]] = changes
        return result

    @staticmethod
    def _active_seed_reasons(
        facts: PreflightFacts, operations, rows, ledger_changes_by_op: Mapping[int, Mapping[str, Any]]
    ):
        """窗口内未结案的已报工受保护工序必须能按 execution_ledger_guard 形成合法处置，预检与受理同源阻断。"""
        by_id = {op["id"]: op for op in operations}
        blockers = []
        for row in rows:
            if (
                row["status"] != "protected"
                or row.get("external_execution_cycle")
                or row["execution"]["data_quality"] == "invalid"
            ):
                continue
            changes = ledger_changes_by_op.get(row["op_id"])
            if changes is None:
                continue
            reasons = changes["execution_protection_reasons"]
            if not reasons:
                continue
            code = protection_blocker_code(reasons)
            message = protection_blocker_message(row["execution"]["execution_state"], reasons)
            blocker = facts.public_issue(issue(code, message), by_id[row["op_id"]])
            row["issues"].append(issue(code, message, disposition_target=blocker["disposition_target"]))
            blockers.append(blocker)
        return blockers

    @staticmethod
    def _resource_admission_reasons(
        facts: PreflightFacts,
        checks,
        operations,
        rows,
        closed_selected,
        *,
        since,
        held_obj,
        marks,
        ledger_changes_by_op,
        include_capacity_types: bool,
    ):
        """统一核对范围外未确认占用与自动分配静态人机池，与求解准备及产能概览共用 ProvenAutoPairChecker。

        仅对需派工的自制待排与暂停余段核对资源池（已完工、在制续占、held_obj 固定集按各自规则豁免）；
        任一不可跳过工序在静态无可用人机对或被范围外占用耗尽时直接标红并向同批后序传播。
        只读排产检查（``include_capacity_types=True``）一次覆盖产能概览所需全部自制工种，避免二次建池。"""
        seeded_refs = {
            op_ref
            for op in operations
            if op["batch_id"] not in closed_selected
            for op_ref in (facts.operation_refs[op["id"]],)
            if facts.execution_projections[op_ref].execution_state == "complete"
        }
        try:
            outside_occupancies, unproven_machines, unproven_operators = cached_outside_execution(
                facts, facts.execution_projections, seeded_refs, since
            )
        except CandidateRunInputError as exc:
            return list(exc.issues), (), None, frozenset(), frozenset()
        by_id = {op["id"]: op for op in operations}
        held_by_op = {seed["op_id"]: seed for seed in held_obj.seed_results}
        required_op_type_ids = frozenset(
            by_id[item["op_id"]]["op_type_id"]
            for item in rows
            if item["source"] == "internal"
            and item["op_id"] not in held_by_op
            and (
                item["status"] not in ("protected", "blocked")
                if include_capacity_types
                else item["status"] == "auto_assign_required"
            )
        )
        if not unproven_machines and not unproven_operators and not required_op_type_ids:
            return [], outside_occupancies, None, unproven_machines, unproven_operators
        pair_checker: Optional[ProvenAutoPairChecker] = (
            ProvenAutoPairChecker(facts.capture.resource_facts(), required_op_type_ids=required_op_type_ids)
            if required_op_type_ids
            else None
        )
        blockers = []
        newly_blocked_refs = set()
        affected_batches = set()
        for row in rows:
            if row["source"] != "internal":
                continue
            if row["status"] == "protected":
                changes = ledger_changes_by_op.get(row["op_id"])
                if (
                    changes is not None and changes["disposition_kind"] == "continuation"
                    and (changes["actual_machine_id"] in unproven_machines or changes["actual_operator_id"] in unproven_operators)
                ):
                    row["issues"].append(issue("execution_resource_interval_unknown", UNPROVEN_RESOURCE_MESSAGE))
                    blockers.append(issue(
                        "execution_resource_interval_unknown", UNPROVEN_RESOURCE_MESSAGE,
                        operation_ref=row["operation_ref"], operation_code=row["operation_code"],
                        batch_ref=row["batch_ref"], batch_id=row["batch_id"],
                    ))
                continue
            if row["status"] not in ("eligible", "auto_assign_required"):
                continue
            op = by_id[row["op_id"]]
            held_seed = held_by_op.get(op["id"])
            blocker_code: Optional[str] = None
            blocker_message: Optional[str] = None
            blocker_extra: Dict[str, Any] = {}
            if held_seed is not None:
                if held_seed["machine_id"] in unproven_machines or held_seed["operator_id"] in unproven_operators:
                    blocker_code = "execution_resource_interval_unknown"
                    blocker_message = UNPROVEN_RESOURCE_MESSAGE
            else:
                eff_machine, eff_operator = assignable_resource_ids(
                    op["machine_id"], op["operator_id"], {item["code"] for item in row["issues"]}
                )
                fixed_unproven = (
                    (eff_machine is not None and eff_machine in unproven_machines)
                    or (eff_operator is not None and eff_operator in unproven_operators)
                )
                if fixed_unproven:
                    blocker_code = "execution_resource_interval_unknown"
                    blocker_message = UNPROVEN_RESOURCE_MESSAGE
                elif row["status"] == "auto_assign_required":
                    assert pair_checker is not None
                    diag = pair_checker.diagnose(
                        op["op_type_id"],
                        machine_id=eff_machine,
                        operator_id=eff_operator,
                        excluded_machines=unproven_machines,
                        excluded_operators=unproven_operators,
                    )
                    if diag == OUTSIDE_OCCUPANCY_EXHAUSTED:
                        blocker_code = "execution_resource_interval_unknown"
                        blocker_message = UNPROVEN_RESOURCE_MESSAGE
                    elif diag in (AUTO_ASSIGN_MISSING_MACHINE_POOL, AUTO_ASSIGN_NO_OPERATOR_COMBINATION):
                        ot = checks.catalogs["op_type"][op["op_type_id"]]
                        ot_code = ot["op_type_id"]
                        ot_name = ot["name"]
                        if diag == AUTO_ASSIGN_MISSING_MACHINE_POOL:
                            blocker_code = AUTO_ASSIGN_MISSING_MACHINE_POOL
                            blocker_message = (
                                f"工种「{ot_name}」在系统中没有已启用的可用设备，自动分配无法排入。请到基础资料 → 设备维护。"
                            )
                            target_kind = "machine"
                        else:
                            blocker_code = AUTO_ASSIGN_NO_OPERATOR_COMBINATION
                            blocker_message = (
                                f"工种「{ot_name}」没有具备资格且获授权的在岗设备人员组合，自动分配无法排入。请到基础资料 → 人员维护。"
                            )
                            target_kind = "operator"
                        blocker_extra = {
                            "op_type_code": ot_code,
                            "op_type_name": ot_name,
                            "maintenance_target": {"view": "process", "source": "production", "kind": target_kind},
                        }
            if blocker_code is not None and blocker_message is not None:
                problem = issue(blocker_code, blocker_message, **blocker_extra)
                row["status"] = "blocked"
                row["issues"].append(problem)
                marks.pop(row["op_id"], None)
                newly_blocked_refs.add(row["operation_ref"])
                affected_batches.add(row["batch_id"])
                blockers.append(issue(
                    blocker_code, blocker_message,
                    operation_ref=row["operation_ref"], operation_code=row["operation_code"],
                    batch_ref=row["batch_ref"], batch_id=row["batch_id"],
                    **blocker_extra,
                ))
        if newly_blocked_refs:
            propagate_blocked_predecessors(rows, newly_blocked_refs, affected_batches, marks)
        return blockers, outside_occupancies, pair_checker, unproven_machines, unproven_operators

    @staticmethod
    def _external_cycles(
        facts: PreflightFacts, operations, *, version, closed_out_batch_ids, split_batch_ids, evaluated_at: datetime,
    ):
        try:
            return (
                preflight_external_cycles(
                    facts, operations, version=version, closed_out_batch_ids=closed_out_batch_ids,
                    split_batch_ids=split_batch_ids, evaluated_at=evaluated_at,
                ),
                [],
            )
        except AppError as exc:
            # 周期或报工台账核对不了（带业务原因的拒绝）是这次排产的阻断；查询失败等存储与系统错误照常上抛。
            details = exc.details
            if not (adoption_business_rejection(exc) and details is not None and "reason" in details):
                raise
            problem = issue(details["reason"], exc.message)
            op_id = details.get("op_id")
            op = facts.capture.index("BatchOperations", "id").get(op_id) if op_id is not None else None
            return {}, [problem if op is None else facts.public_issue(problem, op)]
