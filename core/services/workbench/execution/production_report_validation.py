"""Resource and lifecycle constraints, rechecked under the outer command lock."""

from dataclasses import dataclass
from datetime import datetime
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Tuple

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_execution_input import CLOSED_OUT_MESSAGES, reject
from core.models.workbench_identity import WorkbenchEntityIdentity
from core.services.execution.projection import (
    actual_period,
    actual_period_basis,
    report_resource_segments,
    retained_resource_refs,
)
from core.services.personnel.operator_qualification import (
    OperatorQualificationError,
    OperatorQualificationService,
    require_machine_authorization,
    require_work_type_qualification,
)
from core.shared.local_datetime import us_to_datetime, us_to_iso
from data.repositories.operator_machine_repo import OperatorMachineRepository
from data.repositories.operator_qualification_repo import OperatorQualificationRepository
from data.repositories.workbench_report_validation_repo import WorkbenchReportValidationRepository

from .production_report_dependencies import ReportDependencies

Period = Tuple[Optional[datetime], Optional[datetime]]


def _reject_external_resources(operation, values):
    # 外协不占本厂设备和人员，排产守卫也按这条拒绝。
    if operation["source"] == "external" and (values["actual_machine_ref"] or values["actual_operator_ref"]):
        reject("外协工序不占用本厂设备和人员，实际设备、实际人员请留空；跟进人请填在经办人里。",
               "constraint_conflict", 409)


class ReportResourceValidator:
    def __init__(self, conn):
        self.repo = WorkbenchReportValidationRepository(conn)
        self.authorizations = OperatorMachineRepository(conn)
        self.skill_facts = OperatorQualificationRepository(conn)
        self.entities = {}
        self.checked = set()
        self.machine_types = {}
        self.operator_qualifications = {}
        self._skill_profiles = {}
        self._skill_rows = {}
        self._skills_loaded = set()
        self._authorized_pairs = set()
        self._authorizations_loaded = set()

    def preload(self, refs):
        for row in self.repo.entity_rows_with_machine_type(refs):
            self.entities[row["ref"]] = WorkbenchEntityIdentity.from_row(row)
            if row["kind"] == "machine":
                self.machine_types[row["entity_key"]] = set(row["op_type_ids"])

    def _pending_operators(self, loaded, operator_id):
        return sorted(
            {
                entity.entity_key
                for entity in self.entities.values()
                if entity.kind == "operator" and entity.active and entity.entity_key not in loaded
            }
            | {operator_id}
        )

    def _ensure_skill_facts(self, operator_id):
        if operator_id in self._skills_loaded:
            return
        operators = self._pending_operators(self._skills_loaded, operator_id)
        profiles, skills = self.skill_facts.read_skill_facts(operators)
        for row in profiles:
            self._skill_profiles.setdefault(row["operator_id"], []).append(row)
        for row in skills:
            self._skill_rows.setdefault(row["operator_id"], []).append(row)
        self._skills_loaded.update(operators)

    def _authorized_pairs_for(self, operator_id):
        """Every pending operator's authorizations, read in one batch the first time one of them is checked."""
        if operator_id not in self._authorizations_loaded:
            operators = self._pending_operators(self._authorizations_loaded, operator_id)
            for row in self.authorizations.list_simple_rows_for_operators(operators):
                self._authorized_pairs.add((row["operator_id"], row["machine_id"]))
            self._authorizations_loaded.update(operators)
        return self._authorized_pairs

    def resolve(self, ref, kind):
        if ref is None:
            return None
        entity = self.entities.get(ref)
        if entity is None or not entity.active or entity.kind != kind:
            reject("设备或人员已失效，请刷新重选。", "constraint_conflict", 409)
        return entity.entity_key

    def validate(self, operation, values, *, previous_values):
        _reject_external_resources(operation, values)
        # An existing report is evidence for its original actual resources and
        # interval. Maintaining quantity/hours/remark must retain their permanent
        # identities, but must not reapply today's capabilities or permissions.
        preserved_actual = previous_values is not None and all(
            values[field] == previous_values[field] for field in
            ("actual_machine_ref", "actual_operator_ref", "actual_start", "actual_end"))
        if preserved_actual:
            self.resolve(values["actual_machine_ref"], "machine")
            self.resolve(values["actual_operator_ref"], "operator")
            return  # Historical validation never fills the current-qualification cache.
        key = (operation["source"], operation["op_type_id"], values["actual_machine_ref"], values["actual_operator_ref"])
        if key in self.checked:
            return
        machine = self.resolve(values["actual_machine_ref"], "machine")
        operator = self.resolve(values["actual_operator_ref"], "operator")
        if machine is not None:
            if not operation["op_type_id"] or operation["op_type_id"] not in self.machine_types[machine]:
                reject("填的设备工种和这道工序对不上。请到资料总览核对设备工种。", "constraint_conflict", 409)
        if operator is not None:
            try:
                if operator not in self.operator_qualifications:
                    self._ensure_skill_facts(operator)
                    self.operator_qualifications.update(
                        OperatorQualificationService.project_facts(
                            self._skill_profiles[operator],
                            self._skill_rows.get(operator, []),
                        )
                    )
                if machine is not None:
                    require_machine_authorization(self._authorized_pairs_for(operator), operator, machine)
                require_work_type_qualification(self.operator_qualifications, operator, operation["op_type_id"])
            except OperatorQualificationError as exc:
                reject(exc.message, "constraint_conflict", 409)
        self.checked.add(key)


REPORT_VOIDED_MESSAGE = "这条报工已经撤销，不能再补齐、更正或用原单号导入。需要登记实际生产时请新增报工。"


@dataclass(frozen=True)
class AdmittedReportTarget:
    """单条表单与批量文件共用的已准入报工目标（动作、是否结案维护、目标报工单永久引用与按单号预查头行）。"""

    action: str
    closed_out: bool
    report_ref: Optional[str]
    existing_by_number: Optional[Mapping[str, Any]]


def _reject_if_report_voided(voided: object) -> None:
    if voided:
        reject(REPORT_VOIDED_MESSAGE, "report_voided", 409)


def excel_supplement_target(
    existing: Optional[Mapping[str, Any]], operation_ref: str
) -> Optional[str]:
    """Excel 按已有同工序单号导入视为补齐该报工单；若该报工单已撤销则当场拒绝，命中活跃单返回其 report_ref。"""
    if existing is not None and existing["operation_ref"] == operation_ref:
        _reject_if_report_voided(existing["voided"])
        return existing["report_ref"]
    return None


def _require_operation_active(facts: Mapping[str, Any], operation_ref: str) -> None:
    if not facts["operations"][operation_ref]["identity_active"]:
        reject("工序已删除，请刷新重选。", "entity_not_found", 404)


def _require_not_closed_out_forbidden(
    operation_ref: str, action: str, *, closed_out: AbstractSet[str]
) -> bool:
    if operation_ref in closed_out:
        if action in CLOSED_OUT_MESSAGES:
            reject(CLOSED_OUT_MESSAGES[action], "plan_not_writable", 409)
        return True
    return False


def require_target_admissible(facts, operation_ref, action, *, closed_out) -> None:
    """① 工序存在性（404）与 ② 已结案永久禁令（409 plan_not_writable）。"""
    _require_operation_active(facts, operation_ref)
    _require_not_closed_out_forbidden(operation_ref, action, closed_out=closed_out)


def admit_report_target(
    item: Mapping[str, Any],
    operation_ref: str,
    facts: Mapping[str, Any],
    by_number: Mapping[str, Any],
    closed_out: AbstractSet[str],
    *,
    supplement_target: Optional[str],
) -> AdmittedReportTarget:
    """统一解析真实动作（create | supplement | correct）并前置执行 404、结案禁令与已撤销禁令。"""
    _require_operation_active(facts, operation_ref)
    if supplement_target is not None:
        existing = None
        effective_action = "supplement"
        report_ref: Optional[str] = supplement_target
    elif item["action"] == "create":
        report_no = item["payload"].get("report_no")
        existing = by_number.get(report_no) if report_no else None
        matched_ref = (
            excel_supplement_target(existing, operation_ref)
            if item["payload"]["source"] == "excel"
            else None
        )
        if matched_ref is not None:
            effective_action = "supplement"
            report_ref = matched_ref
        else:
            effective_action = "create"
            report_ref = None
    else:
        existing = None
        effective_action = item["action"]
        report_ref = item["ref"]
        _reject_if_report_voided(report_ref in facts["voids"])
    is_closed_out = _require_not_closed_out_forbidden(
        operation_ref, effective_action, closed_out=closed_out
    )
    return AdmittedReportTarget(
        action=effective_action,
        closed_out=is_closed_out,
        report_ref=report_ref,
        existing_by_number=existing,
    )


def require_current_plan_task(facts, operation_ref, *, task_ref=None):
    """活跃工序的当前正式计划安排检查（随正式计划换版变化，在事实核票之后执行）。"""
    current = facts["current_tasks"].get(operation_ref)
    if not current:
        reject("这道工序在正式计划里没有可登记的安排。请先排产。", "plan_not_writable", 409)
    if task_ref is not None and task_ref != current["task_ref"]:
        reject("请刷新后选择当前正式计划的工序报工。", "plan_not_writable", 409)
    return current


def quantity_exceeded(after: ExecutionProjection) -> Optional[Dict[str, Any]]:
    """终态累计完工数量超过目标数量时的数据缺口，没超就是 None。"""
    return next((item for item in after.data_gaps if item["code"] == "quantity_exceeded"), None)


def validate_projection_change(after: ExecutionProjection) -> None:
    gap = quantity_exceeded(after)
    if gap is not None:
        reject(gap["message"], "constraint_conflict", 409)


def _periods_conflict(mine: Period, theirs: Period) -> bool:
    return any(left is not None and right is not None and left != right for left, right in zip(mine, theirs))


def _periods_agree(mine: Period, theirs: Period) -> bool:
    """两边都填了的时间都相同，且至少有一项两边都填了；只报了开工的那道也算和整组一致。"""
    shared = [(left, right) for left, right in zip(mine, theirs) if left is not None and right is not None]
    return bool(shared) and all(left == right for left, right in shared)


def _period_text(period: Period) -> str:
    start, end = (value.isoformat(sep=" ") if value is not None else "未填" for value in period)
    return "实际开工 " + start + "、实际完工 " + end


def merged_cycle_error(
    dependencies: ReportDependencies, peer_ref: str, peer_period: Period
) -> WorkbenchCommandRejected:
    message = (
        "合并外协组的工序是一起送出、一起回厂的，同组各道的实际开工和实际完工要相同。同组第 "
        + str(dependencies.sequences[peer_ref])
        + " 道已登记"
        + _period_text(peer_period)
        + "。请按相同时间填写；如果那道的时间不对，请先更正那条报工。"
    )
    return WorkbenchCommandRejected("constraint_conflict", message, 409)


def _joins_split_group(mine: Period, peers: List[Tuple[str, Period]]) -> bool:
    """其余各道之间本来就对不上（某一项填了两种以上的时间），而这道改成了和其中一道一致。"""
    split = any(len({period[axis] for _, period in peers if period[axis] is not None}) > 1 for axis in (0, 1))
    return split and any(_periods_agree(mine, theirs) for _, theirs in peers)


def _cycle_blocker(
    peers: List[Tuple[str, Period]], mine: Period, previous: Period
) -> Optional[Tuple[str, Period]]:
    """更正时返回挡住这次登记的同组成员 (工序, 实际周期)；可以放行时返回 None。"""
    # 原本和这道一致的成员先不管（整组逐道挪到新时间）；原本对不上的，更正后要对上。
    unresolved = next((peer for peer in peers
                       if _periods_conflict(mine, peer[1]) and not _periods_agree(previous, peer[1])), None)
    if unresolved is None or not _joins_split_group(mine, peers):
        return unresolved
    # 其余各道之间本来就对不上（如三道时间各不相同的旧数据），一次更正不可能和每道都对上：
    # 改成和其中一道一致、又没和原本一致的成员分开，就放行，再逐道改齐。
    return next((peer for peer in peers if _periods_conflict(mine, peer[1]) and _periods_agree(previous, peer[1])),
                None)


def _cycle_peer_periods(
    dependencies: ReportDependencies, operation: Dict[str, Any]
) -> List[Tuple[str, Period]]:
    refs = dependencies.cycle_peers(operation)
    return [(ref, actual_period(row)) for ref, row in zip(refs, dependencies.projections(refs))]


def merged_cycle_parted(
    dependencies: ReportDependencies,
    operation: Dict[str, Any],
    before: ExecutionProjection,
    after: ExecutionProjection,
) -> List[Tuple[str, Period]]:
    """改动后同组里原本对得上、现在对不上的成员 (工序, 实际周期)，按工序顺序；与登记、更正同一口径。

    撤销不按这个拦：同组两道各有一条偏早的报工时，单独撤销哪条都会先对不上，只能先撤一条再逐道改齐。
    """
    if operation["source"] != "external":
        return []
    mine, previous = actual_period(after), actual_period(before)
    if mine == previous:
        return []
    return [peer for peer in _cycle_peer_periods(dependencies, operation)
            if _periods_conflict(mine, peer[1]) and not _periods_conflict(previous, peer[1])]


def single_merged_cycle_error(
    dependencies: ReportDependencies,
    operation: Dict[str, Any],
    before: ExecutionProjection,
    after: ExecutionProjection,
    *,
    correcting: bool,
) -> Optional[WorkbenchCommandRejected]:
    """合并外协组一起送出、一起回厂，排产只按同一个实际周期保留整组。

    补登的时间必须和同组已登记的一致。更正允许先把原本一致的整组中的一道改到新时间，
    再逐道改齐（排产检查会提示未改齐的组）；原本就对不上的，更正后必须对上；
    其余各道之间也对不上时，更正后至少和其中一道对上。
    """
    if operation["source"] != "external":
        return None
    mine, previous = actual_period(after), actual_period(before)
    if mine == previous:
        return None
    peers = _cycle_peer_periods(dependencies, operation)
    if not correcting:
        blocker = next((peer for peer in peers if _periods_conflict(mine, peer[1])), None)
    else:
        blocker = _cycle_blocker(peers, mine, previous)
    if blocker is None:
        return None
    return merged_cycle_error(dependencies, blocker[0], blocker[1])


def _report_segments_changed(before, after):
    """前后都有报工且至少一边多于一条时，逐条比对起止与设备人员；各只有一条时已由时段依据与保留的设备人员比对。"""
    return (bool(before.reports and after.reports) and (len(before.reports) > 1 or len(after.reports) > 1)
            and report_resource_segments(before) != report_resource_segments(after))


def _constraint_signature(projection):
    return (
        projection.execution_state,
        projection.first_actual_start,
        projection.confirmed_finish,
        projection.known_completed_quantity,
        projection.unknown_record_count,
        actual_period_basis(projection),
        *retained_resource_refs(projection),
    )


def execution_facts_changed(before, after):
    return _constraint_signature(before) != _constraint_signature(after) or _report_segments_changed(before, after)


def _downstream_conflicts(before, after, existing_after, downstream, plans):
    conflicts = []
    actual_reopened = before.execution_state == "complete" and after.execution_state != "complete"
    planned_reopened = (
        bool(plans)
        and before.execution_state == "complete"
        and existing_after.execution_state != "complete"
    )
    actual_finish = actual_period(after)[1]
    planned_finish = actual_period(existing_after)[1] if plans else None
    for projection in downstream:
        planned = plans.get(projection.operation_ref)
        actual_reopen = actual_reopened and projection.execution_state != "unreported"
        planned_reopen = planned_reopened and planned is not None
        if actual_reopen or planned_reopen:
            conflicts.append({
                "code": "downstream_requires_completion",
                "operation_ref": projection.operation_ref,
            })
        actual_start = actual_period(projection)[0]
        actual_conflict = actual_finish is not None and actual_start is not None and actual_finish > actual_start
        planned_conflict = (planned is not None and planned_finish is not None
                            and planned_finish > us_to_datetime(planned["start_us"]))
        if actual_conflict or planned_conflict:
            conflicts.append({"code": "downstream_time_conflict", "operation_ref": projection.operation_ref})
    return conflicts


def _upstream_conflicts(after, upstream):
    start = actual_period(after)[0]
    if start is None:
        return []
    finishes = ((row, actual_period(row)[1]) for row in upstream)
    return [
        {"code": "upstream_time_conflict", "operation_ref": row.operation_ref}
        for row, finish in finishes
        if finish is not None and finish > start
    ]


def _actual_resources_changed(before, after, source):
    return (retained_resource_refs(before) != retained_resource_refs(after)
            or (source != "external" and _report_segments_changed(before, after)))


def _adopted_conflicts(before, existing_after, source):
    """当前正式计划采用了批前报工时，批前报工修订后改变的采用依据。"""
    conflicts = []
    if (
        before.known_completed_quantity != existing_after.known_completed_quantity
        or before.first_actual_start != existing_after.first_actual_start
    ):
        conflicts.append({"code": "adopted_execution_basis_changed", "operation_ref": before.operation_ref})
    if before.execution_state == "complete" and existing_after.execution_state != "complete":
        conflicts.append({"code": "adopted_completion_required", "operation_ref": before.operation_ref})
    if actual_period_basis(before) != actual_period_basis(existing_after):
        conflicts.append({"code": "adopted_actual_period_changed", "operation_ref": before.operation_ref})
    if _actual_resources_changed(before, existing_after, source):
        conflicts.append({"code": "adopted_actual_resource_changed", "operation_ref": before.operation_ref})
    return conflicts


def execution_conflicts(
    facts,
    before,
    after,
    *,
    dependencies,
    plans,
    existing_after,
    check_adopted: bool,
    include_downstream_active: bool = False,
):
    """Check final actual neighbours; existing revisions also retain planned downstream and adopted-plan protection."""
    operation = facts["operations"][before.operation_ref]
    refs = dependencies.relatives(operation)
    upstream = dependencies.projections(dependencies.relatives(operation, predecessors=True))
    downstream = dependencies.projections(refs)
    conflicts = _upstream_conflicts(after, upstream) + _downstream_conflicts(
        before, after, existing_after, downstream, plans
    )
    if check_adopted:
        conflicts += _adopted_conflicts(before, existing_after, operation["source"])
    if include_downstream_active:
        seen = {item["operation_ref"] for item in conflicts}
        conflicts += [{"code": "downstream_execution_exists", "operation_ref": row.operation_ref}
                      for row in downstream if row.execution_state != "unreported" and row.operation_ref not in seen]
    return conflicts


def execution_conflict_details(ledger, ledger_scope, facts, conflicts):
    """Public identities, reasons and exact official arrangements for report rejection/preview."""
    refs = list(dict.fromkeys(item["operation_ref"] for item in conflicts))
    operations = ledger.operation_rows(ledger_scope, refs)
    plans = ledger.task_map(ledger_scope, refs, facts["plan"]["plan_ref"])
    messages = {"upstream_time_conflict": "前道工序的实际完工时间与变更后保留的开工记录冲突",
                "downstream_execution_exists": "后道工序已有开工或报工记录",
                "downstream_requires_completion": "后道工序的执行或正式安排依赖本工序完工",
                "downstream_time_conflict": "后道工序时间与变更后的完工记录冲突",
                "adopted_execution_basis_changed": "当前正式计划使用了这次报工的数量或开工记录",
                "adopted_completion_required": "当前正式计划依赖这次完工记录",
                "adopted_actual_period_changed": "当前正式计划使用了这次报工的实际执行时段，变更会改变已确认的时段依据",
                "adopted_actual_resource_changed": "当前正式计划使用了这次报工的实际资源"}
    result = []
    for item in conflicts:
        operation = operations[item["operation_ref"]]
        task = plans.get(item["operation_ref"])
        plan = None if task is None else {"plan_ref": task["plan_ref"], "task_ref": task["task_ref"],
            "version": task["version"], "start": us_to_iso(task["start_us"]), "end": us_to_iso(task["end_us"])}
        result.append({
            "code": item["code"],
            "operation_ref": item["operation_ref"],
            "batch_id": operation["batch_id"],
            "operation_code": operation["op_code"],
            "piece_id": operation["piece_id"],
            "operation_label": str(operation["seq"]) + " " + operation["op_type_name"],
            "message": messages[item["code"]],
            "plan": plan,
        })
    return result
