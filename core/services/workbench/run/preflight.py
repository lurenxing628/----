"""Business preflight, not a schedule, publication or worker admission."""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Tuple

from core.errors import ValidationError
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_SOLVE_OPERATIONS, MAX_WINDOW_BATCHES, too_many_batches
from core.models.workbench_piece_adoption import PieceAdoptionBlocked
from core.models.workbench_preflight import AdmittedRunInput, admit_preflight_input, hold_window, issue, reject
from core.services.execution.ledger_reader import AdmittedExecutionProjections, project_loaded_fact_map
from core.services.workbench.command_prefetch import run_with_stamp_retry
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
from core.services.workbench.facts.preflight_dependencies import exclude_predecessors, link_chain
from core.services.workbench.facts.production_capture import scope_at_version
from core.services.workbench.facts.run_input_rows import (
    batch_ready_date,
    continuation_preserved_issue,
    mutable_classification,
)
from data.repositories.workbench_preflight_facts_repo import WorkbenchActiveScopeRepository

from .input import SelectedScope, selected_rows
from .input_config import run_options
from .input_external import cycle_wire, execution_row_groups, preflight_external_cycles
from .input_runtime import RetainedArrangements
from .jobs_facts import (
    internal_reservation_starts,
    materialize_closure,
    occupancy_since,
    run_execution_projections,
)
from .preflight_capacity import capacity_evaluable, preflight_capacity_overview
from .preflight_facts import LivePreflightFacts
from .preflight_held import held_execution_overlap_reasons, retained_seeds
from .preflight_precedence import fixed_execution_precedence_reasons
from .preflight_reasons import (
    active_seed_reasons,
    evaluate_rows,
    held_marks,
    outside_execution,
    reported_dispositions,
    resource_admission_reasons,
)
from .preflight_result import preflight_verdict
from .retained_seed_validation import SeedCheckFacts

if TYPE_CHECKING:
    from core.models.schedule_config_runtime_snapshot import ScheduleConfigSnapshot

#: 续用排产检查票时现场已和签票时不同（正式版本、在用底盘、所选批次或处置语义），预览与受理同一句拒绝。
PREFLIGHT_CHANGED = "排产检查之后批次范围或现场记录有变化，这次排产没有开始。请重新点「开始排产检查」。"


@dataclass(frozen=True)
class PreparedPreflight:
    fingerprint: str
    #: 这次检查的排产输入：settings 已补上本次生效的搜索深度（``search_depth_tier``），日期范围与不重排时段三态是
    #: 准入时定型的那一份；签票、排产受理的业务准备与决策读模型都读它。
    run_input: AdmittedRunInput
    capture: Any
    preflight_facts: LivePreflightFacts
    config_snapshot: Optional["ScheduleConfigSnapshot"]
    #: 这次排产受理的执行范围（``jobs_facts.run_execution_projections``）：整批结案闭包与范围外报工，按工序编号索引。
    execution_projections: AdmittedExecutionProjections
    evaluation_rows: tuple
    #: 本次检查点查到的最新正式版本号（没有正式计划时为 None），预检、受理与归档共用这一个。
    baseline_version: Optional[int]
    official_scope: OfficialScopeResult
    #: 这次检查筛出的所选批次、它们的工序与整份分件前后关系，受理的业务准备直接用这一份。检查因分件关系或批次
    #: 缺工艺已带阻断时不进入受理，这时不交出分件前后关系（``piece_scope`` 为 None）。
    selection: SelectedScope
    #: 本次预检按批次判出的齐套日期是否坏值（``batch_ready_date``），同次受理构造 Batch 模型时直接复用这一结论。
    ready_date_invalid_by_batch: Mapping[str, bool]
    #: 本次预检与同次受理共用的墙钟时刻，用于判断在制工序预计完工是否过期。
    evaluated_at: datetime
    held_arrangements: RetainedArrangements
    #: 续用与首检共用的预检结论：已补齐权威分类标题的阻断、提醒、日历评估标记与有效批次切分。
    blockers: Tuple[Dict[str, Any], ...]
    warnings: Tuple[Dict[str, Any], ...]
    calendar_check: str
    selected_batch_refs: Tuple[str, ...]
    chassis_batch_refs: Tuple[str, ...]
    #: 首检公开页投影所需的紧凑原始输入（续用路径不构造页面明细）。
    hold_window_spec: Tuple[Any, str]
    no_route_batches: Tuple[Dict[str, Any], ...]
    unready_batches: Tuple[Dict[str, Any], ...]
    capacity_overview: Optional[Dict[str, Any]] = None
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
    material_day: Optional[str],
    ready_day: Optional[str],
    ready_date_invalid: bool,
    seeded: bool,
) -> Tuple[str, List[Dict[str, Any]], Optional[SeedCheckFacts]]:
    """一道工序的 (状态, 问题, 种子资料事实)：本序是保留种子（``seeded``）时，种子资料事实是分类当场按工序现在资料核出的
    ``SeedCheckFacts``，保留种子逐行复核直接用；不是种子的工序、已报工保护的工序（保留种子都没有报工）与合并外协派生
    成员（只核与实际周期一致）为 None。``ready_reasons`` / ``material_day`` 是本序齐套判定与物料到齐日原值。"""
    # 已有报工的工序与按实际周期推导的合并外协组成员不在这里核对外协周期记录：其中活跃批次的外协工序由受理准入
    # （input_external.verified_external_contexts，runs/preview 同样经过）按同一份 PreflightChecks.external_context 结论把关。
    is_paused = ledger_changes is not None and ledger_changes["disposition_kind"] == "paused"
    if projection.reports and not is_paused:
        if ledger_changes is not None and ledger_changes["disposition_kind"] == "continuation":
            return "protected", [continuation_preserved_issue(ledger_changes["continuation_eta"])], None
        reasons = [issue("actuals_preserved", "这道工序已有报工记录，原记录保留，整道工序不重排。")]
        reasons.extend(projection.data_gaps)
        return "protected", reasons, None
    if external_cycle is not None:
        # 合并外协组成员都是外协工序，没有本厂设备人员资格缺口（``checks.resources`` 只核自制）。
        gaps = checks.protected_resources(op)
        if gaps:
            return "blocked", gaps, None
        return (
            "protected",
            [issue("external_group_actuals_preserved", "合并外协组已有实际记录，整组保留同一固定周期。")],
            None,
        )
    gaps = checks.fields(batch, op)
    seed_facts = (
        SeedCheckFacts(
            field_messages=tuple(gap["message"] for gap in gaps),
            material_blocked=bool(ready_reasons),
            material_day=material_day,
            ready_day=None if not settings["ready_check"] else ready_day,
        )
        if seeded
        else None
    )
    if ready_date_invalid:
        gaps.append(issue("ready_date_invalid", "批次的齐套日期格式不对。请到批次管理改正。"))
    if gaps:
        return "blocked", gaps + checks.resources(op), seed_facts
    status, reasons = mutable_classification(checks, op, settings, ready_reasons, ready_day=ready_day)
    return status, reasons, seed_facts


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


@dataclass(frozen=True)
class LoadedPreflight:
    """一次排产检查在读事务里读完的事实（``PreflightService.load``）与它们所为的范围；``evaluate_preflight`` 不开事务
    在它们上面算完检查。"""

    facts: LivePreflightFacts
    #: 写回了有效范围（手选 ∪ 最新正式版在用底盘批次）的排产输入，后续全链只消费这一份。
    run_input: AdmittedRunInput
    #: 续用检查票（``expected_scope`` 已核对）：不算名义产能概览。
    continued: bool
    selected_batch_refs: Tuple[str, ...]
    chassis_batch_refs: Tuple[str, ...]
    batches: list
    operations: list
    #: 读事务里点查到的最新正式计划头（``WorkbenchActiveScopeRepository.latest_official_head``）的版本号，没有正式计划
    #: 时为 None。
    baseline_version: Optional[int]
    closeout_by_batch: Mapping[str, Any]
    #: 整批结案闭包（所选批次与上一版正式计划在用底盘批次的全部工序）的原始台账事实（``materialize_closure``），读事务
    #: 结束后投影。
    closure: Dict[str, Any]


class PreflightService:
    def __init__(self, conn):
        self.conn = conn

    def evaluate_input(self, value, *, material_day, evaluated_at: datetime) -> PreparedPreflight:
        """一次排产检查：短读事务里读完事实（``load``），再不开事务检查（``evaluate_preflight``）；检查中的同戳补读撞上
        库已变时整轮重做一次（``run_with_stamp_retry``）。"""
        run_input = admit_preflight_input(value)

        def check() -> PreparedPreflight:
            with LivePreflightFacts.open(self.conn) as facts:
                loaded = self.load(run_input, facts=facts)
            return evaluate_preflight(loaded, material_day=material_day, evaluated_at=evaluated_at)

        return run_with_stamp_retry(check)

    def load(
        self,
        run_input: AdmittedRunInput,
        *,
        facts: LivePreflightFacts,
        expected_scope: Optional[Tuple[Optional[int], Tuple[str, ...]]] = None,
    ) -> LoadedPreflight:
        """第一阶段，在 ``facts`` 的读事务里：点查一次最新正式计划头，求出有效范围并把关上限，按这份正式头给共享捕获与台账
        绑定活跃闭包（``LivePreflightFacts.bind_scope``），读完检查要用的表与来源修订（``materialize_preflight``），再读出
        整批结案闭包的原始台账事实与在它上面计算要用的台账事实（``materialize_closure``）。闭包在第二阶段投影；范围外报工
        依赖检查算出的读取下界，在第二阶段同戳补读（``run_execution_projections``）。"""
        settings = run_input.settings
        # 排产检查和开始排产都经过这里：一处求出有效范围（手选 ∪ 最新正式版在用底盘批次），按有效范围把关批次与工序上限，
        # 在绑定闭包与签发指纹/令牌之前写回 settings["batch_refs"]，后续全链只消费这一份。续用检查票传签票时的 expected_scope
        # （正式版本、在用底盘；首检为 None）：版本不同在版本点查后即拒，相同再比底盘，不再数工序、读表或整轮检查。
        scope_repo = WorkbenchActiveScopeRepository(self.conn)
        head = scope_repo.latest_official_head()
        latest_version = head["version"]
        if expected_scope is not None and expected_scope[0] != latest_version:
            raise WorkbenchCommandRejected("snapshot_stale", PREFLIGHT_CHANGED)
        chassis_batch_refs = scope_repo.active_chassis_batch_refs(latest_version)
        if expected_scope is not None and expected_scope[1] != chassis_batch_refs:
            raise WorkbenchCommandRejected("snapshot_stale", PREFLIGHT_CHANGED)
        selected_batch_refs = tuple(sorted(set(settings["batch_refs"]) - set(chassis_batch_refs)))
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
            run_input = replace(run_input, settings={**settings, "batch_refs": effective_batch_refs})
        facts.bind_scope(scope_at_version(self.conn, head, batch_refs=effective_batch_refs))
        facts.materialize_preflight()
        batches, operations = selected_rows(facts, effective_batch_refs)
        chassis = facts.active_chassis_scope(latest_version or 0)
        closeout_by_batch = closeout_scope(
            facts.tables["BatchOperations"], {row["batch_id"] for row in batches}, chassis.batch_ids
        )
        closure = materialize_closure(facts, closeout_by_batch)
        return LoadedPreflight(
            facts,
            run_input,
            expected_scope is not None,
            selected_batch_refs,
            chassis_batch_refs,
            batches,
            operations,
            latest_version,
            closeout_by_batch,
            closure,
        )


def evaluate_preflight(loaded: LoadedPreflight, *, material_day: str, evaluated_at: datetime) -> PreparedPreflight:
    """第二阶段，不开 SQLite 事务：在 ``loaded`` 读完的事实上做完整轮检查。material_day is the day whose arrivals decide a
    reviewed batch's batch-level readiness. The closeout closure is projected and bound first; the operations reported
    outside it are read at the facts' stamp from the lower bound this check computes (``run_execution_projections``)
    and the admitted whole scope bound then."""
    facts, run_input = loaded.facts, loaded.run_input
    closure = project_loaded_fact_map(loaded.closure)
    facts.bind_execution(closure)
    settings, dates = run_input.settings, run_input.dates
    config, config_error = None, None
    try:
        config = facts.configuration()
    except ValidationError as exc:
        config_error = exc
    options = run_options(settings, config) if config is not None else None
    if options is not None:
        settings = {**settings, "search_depth_tier": options["search_depth_tier"]}
        run_input = replace(run_input, settings=settings)
    batches, operations = loaded.batches, loaded.operations
    selected_ids = {row["batch_id"] for row in batches}
    version = loaded.baseline_version or 0
    chassis = facts.active_chassis_scope(version)
    closeout_by_batch = loaded.closeout_by_batch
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
    ledger_changes_by_op = reported_dispositions(
        facts, operations, closure.by_ref, closed_selected, chassis.plan_rows, evaluated_at=evaluated_at
    )
    ext_groups = execution_row_groups(facts, operations) if any(op["source"] == "external" for op in operations) else {}
    cycles = preflight_external_cycles(
        ext_groups,
        ledger_changes_by_op,
        active_official_op_ids=scope.active_official_op_ids,
        split_groups=frozenset(split.group_identity for split in scope.split_merged_cycles),
    )
    checks = facts.checks()
    hold = (
        (None, "default")
        if config_error is not None
        else hold_window(run_input.hold_spec, start=dates.start, snapshot=config)
    )
    closed_out_op_ids = frozenset(op["id"] for op in operations if op["batch_id"] in closed_selected)
    pinned_batch_ids = frozenset(
        batch["batch_id"] for batch in batches if batch["pinned"] and batch["batch_id"] in chassis.batch_ids
    )
    # 保留集合只取决于存活底盘、钉死批次与不重排时段，先于逐道分类选出：分类只为保留种子所在工序采集种子资料事实。
    notes, held_obj = retained_seeds(
        facts,
        version,
        batches,
        operations,
        start=dates.start,
        hold_window_bounds=hold[0],
        execution_projections=closure.by_ref,
        closed_out_op_ids=closed_out_op_ids,
        pinned_batch_ids=pinned_batch_ids,
    )
    seed_op_ids = {seed["op_id"] for seed in held_obj.seed_results}
    # 已结案退出的批次再勾进排产：整批阻断，它的工序都已完工，照常按保护列出。
    closeout_reasons = [
        issue(EXITED_BATCH_CODE, EXITED_BATCH_MESSAGE, batch_ref=batch["ref"], batch_id=batch["batch_id"])
        for batch in batches
        if batch["batch_id"] in exited
    ]
    rows, no_route, unready, stage_reasons, dependency_reasons, piece_works = ([], [], [], [], [], [])
    piece_selection = any(op["piece_id"] is not None for op in operations)
    ready_dates: Dict[str, Tuple[Optional[str], bool]] = {}
    seed_facts_by_op: Dict[int, SeedCheckFacts] = {}
    for batch in batches:
        ops = grouped[batch["batch_id"]]
        if not ops:
            no_route.append(batch)
        stage_issues = checks.stage_problems(batch["batch_id"])
        stage_blocked = settings["ready_check"] and bool(stage_issues)
        ready_day, ready_date_invalid = batch_ready_date(batch)
        ready_dates[batch["batch_id"]] = (ready_day, ready_date_invalid)
        if checks.readiness(batch, material_day) or stage_issues:
            unready.append(batch)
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
            row["status"], row["issues"], seed_facts = classify(
                checks,
                batch,
                op,
                projection,
                settings,
                op_ready,
                external_cycle=external_cycle,
                ledger_changes=changes,
                material_day=release_day,
                ready_day=ready_day,
                ready_date_invalid=ready_date_invalid,
                seeded=op["id"] in seed_op_ids,
            )
            if seed_facts is not None:
                seed_facts_by_op[op["id"]] = seed_facts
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
    facts.bind_execution(admitted)
    outside = outside_execution(facts, ledger_changes_by_op, since=since)
    # 只读排产检查计算有界名义产能概览；续用检查票的受理预览与受理不算。
    evaluate_capacity = not loaded.continued and capacity_evaluable(dates)
    verdict = evaluate_rows(
        facts,
        checks,
        settings,
        dates,
        rows,
        held_obj=held_obj,
        cycles=cycles,
        ledger_changes_by_op=ledger_changes_by_op,
        outside=outside,
        groups=ext_groups,
        ready_dates_by_batch=ready_dates,
        seed_facts_by_op=seed_facts_by_op,
        seed_op_ids=seed_op_ids,
        evaluate_capacity=evaluate_capacity,
    )
    response = verdict.response
    held = verdict.seeds.issues(response.seed_issues, ops=verdict.ops, facts=facts)
    outside_reasons = outside.reasons + resource_admission_reasons(rows, verdict.ops, response, checks)
    held_by_op = verdict.held_seeds_by_op()
    marks = held_marks(held_by_op)
    held_overlap_reasons = held_execution_overlap_reasons(
        facts,
        verdict.frame,
        verdict.ops,
        tail_downtimes=response.tail_downtimes,
        scan_conflicts=response.scan_conflicts,
        held_by_op=held_by_op,
        ledger_changes_by_op=ledger_changes_by_op,
        operators=checks.catalogs["operator"],
        hold_window=held_obj.freeze.hold_window,
    )
    protected_seed_reasons = active_seed_reasons(facts, rows, verdict.ops, ledger_changes_by_op, ext_groups=ext_groups)
    precedence_reasons, precedence_warnings = fixed_execution_precedence_reasons(rows, response, verdict.chain)
    for row in rows:
        row["held"] = marks.get(row["op_id"])
    if loaded.continued:
        capacity_overview, capacity_warnings = None, []
    else:
        capacity_overview, capacity_warnings = preflight_capacity_overview(
            response if evaluate_capacity else None,
            frame=verdict.frame,
            catalogs=checks.catalogs,
        )
    blockers, warnings, calendar_check = preflight_verdict(
        settings,
        rows,
        no_route,
        closeout_reasons
        + split_reasons
        + stage_reasons
        + dependency_reasons
        + held
        + held_overlap_reasons
        + protected_seed_reasons
        + precedence_reasons
        + outside_reasons,
        notes + precedence_warnings + capacity_warnings,
        active_official_op_ids=scope.active_official_op_ids,
    )
    return PreparedPreflight(
        fingerprint=facts.fingerprint(),
        run_input=run_input,
        capture=facts.capture,
        preflight_facts=facts,
        config_snapshot=config,
        execution_projections=admitted,
        evaluation_rows=tuple(rows),
        baseline_version=loaded.baseline_version,
        official_scope=scope,
        selection=selection,
        ready_date_invalid_by_batch={batch_id: invalid for batch_id, (_, invalid) in ready_dates.items()},
        evaluated_at=evaluated_at,
        held_arrangements=held_obj,
        blockers=blockers,
        warnings=warnings,
        calendar_check=calendar_check,
        selected_batch_refs=loaded.selected_batch_refs,
        chassis_batch_refs=loaded.chassis_batch_refs,
        hold_window_spec=hold,
        no_route_batches=tuple(no_route),
        unready_batches=tuple(unready),
        capacity_overview=capacity_overview,
        config_error=config_error,
        run_options=options,
    )
