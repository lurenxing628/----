"""在制工序现场进度命令（预计完工、暂停让机、取消暂停）。"""

from __future__ import annotations

import getpass
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from core.models.enums import ExecutionPauseClosedKind
from core.models.workbench_command import SHAPE_REJECTED, WorkbenchCommandOutcome
from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_execution_input import factory_time, public_ref, reject
from core.services.execution.ledger_reader import project_loaded_operation
from core.services.workbench.commands import WorkbenchCommandService
from core.shared.filled_text import is_filled_text
from core.shared.key_sets import keys_conform
from core.shared.refs import new_ref
from data.repositories.operation_execution_progress_repo import OperationExecutionProgressRepository
from data.repositories.workbench_batch_membership_repo import WorkbenchBatchMembershipRepository

from .ledger import ExecutionLedgerService

_IN_PROGRESS_STATES = ("started", "partial")
_OPTIMISTIC_BASELINE_KEYS = ("task_ref", "execution_state", "previous_estimated_finish_at")


@dataclass(frozen=True)
class AdmittedFinishEstimateInput:
    """已准入并定型的预计完工命令输入。"""

    operation_ref: str
    task_ref: str
    execution_state: str
    previous_estimated_finish_at: Optional[str]
    estimated_finish_at: str
    estimated_finish_dt: datetime
    declared_operator: str

    def canonical_input(self) -> Dict[str, Optional[str]]:
        return {
            "task_ref": self.task_ref,
            "execution_state": self.execution_state,
            "previous_estimated_finish_at": self.previous_estimated_finish_at,
            "estimated_finish_at": self.estimated_finish_at,
            "declared_operator": self.declared_operator,
        }


@dataclass(frozen=True)
class AdmittedPauseInput:
    """已准入并定型的登记暂停命令输入。"""

    operation_ref: str
    task_ref: str
    execution_state: str
    previous_estimated_finish_at: Optional[str]
    reason: str
    declared_operator: str

    def canonical_input(self) -> Dict[str, Optional[str]]:
        return {
            "task_ref": self.task_ref,
            "execution_state": self.execution_state,
            "previous_estimated_finish_at": self.previous_estimated_finish_at,
            "reason": self.reason,
            "declared_operator": self.declared_operator,
        }


def _filled_text(value: object, *, field: str, label: str, limit: int) -> str:
    if not is_filled_text(value, limit):
        reject(f"请填写有效的{label}，不能留空或使用非文字内容。", fields=(field,))
    return value.strip()


def _normalize_optimistic_baseline(payload: Mapping[str, Any]) -> Tuple[str, str, Optional[str]]:
    task_ref = public_ref(payload["task_ref"])
    execution_state = payload["execution_state"]
    if type(execution_state) is not str or execution_state not in _IN_PROGRESS_STATES:
        reject("工序当前报工状态无效，请刷新页面后重试。", fields=("execution_state",))
    raw_previous = payload["previous_estimated_finish_at"]
    previous_at = (
        None
        if raw_previous is None
        else factory_time(raw_previous, "previous_estimated_finish_at", label="原预计完工时间").isoformat(
            timespec="seconds"
        )
    )
    return task_ref, execution_state, previous_at


def normalize_finish_estimate_input(operation_ref: object, payload: Mapping[str, Any]) -> AdmittedFinishEstimateInput:
    op_ref = public_ref(operation_ref)
    if not keys_conform(payload, (*_OPTIMISTIC_BASELINE_KEYS, "estimated_finish_at", "declared_operator")):
        reject(SHAPE_REJECTED, status=400)
    task_ref, execution_state, previous_at = _normalize_optimistic_baseline(payload)
    est_dt = factory_time(payload["estimated_finish_at"], "estimated_finish_at", label="预计完工时间")
    declared = _filled_text(payload["declared_operator"], field="declared_operator", label="经办人", limit=200)
    return AdmittedFinishEstimateInput(
        op_ref,
        task_ref,
        execution_state,
        previous_at,
        est_dt.isoformat(timespec="seconds"),
        est_dt,
        declared,
    )


def normalize_pause_input(operation_ref: object, payload: Mapping[str, Any]) -> AdmittedPauseInput:
    op_ref = public_ref(operation_ref)
    if not keys_conform(payload, (*_OPTIMISTIC_BASELINE_KEYS, "reason", "declared_operator")):
        reject(SHAPE_REJECTED, status=400)
    task_ref, execution_state, previous_at = _normalize_optimistic_baseline(payload)
    reason = _filled_text(payload["reason"], field="reason", label="暂停原因", limit=2000)
    declared = _filled_text(payload["declared_operator"], field="declared_operator", label="经办人", limit=200)
    return AdmittedPauseInput(op_ref, task_ref, execution_state, previous_at, reason, declared)


def normalize_pause_cancel_input(operation_ref: object, payload: Mapping[str, Any]) -> Tuple[str, str]:
    op_ref = public_ref(operation_ref)
    if not keys_conform(payload, ("pause_ref",)):
        reject(SHAPE_REJECTED, status=400)
    pause_ref = public_ref(payload["pause_ref"])
    return op_ref, pause_ref


def _latest_actual_time(projection: ExecutionProjection) -> Optional[datetime]:
    times = [
        datetime.fromisoformat(value)
        for report in projection.reports
        for value in (report.actual_start, report.actual_end)
        if value is not None
    ]
    return max(times) if times else None


class WorkbenchExecutionProgressService:
    """预计完工、登记暂停、取消暂停的幂等命令服务。"""

    def __init__(
        self,
        conn,
        *,
        clock: Callable[[], datetime],
        actor_provider: Optional[Callable[[], str]] = None,
    ):
        self.conn = conn
        self.clock = clock
        self.actor_provider = actor_provider or getpass.getuser
        self.ledger = ExecutionLedgerService(conn)
        self.repo = OperationExecutionProgressRepository(conn)
        self.memberships = WorkbenchBatchMembershipRepository(conn)
        self.commands = WorkbenchCommandService(conn)

    def _actor(self) -> str:
        actor = self.actor_provider()
        if not isinstance(actor, str) or not actor.strip() or "\x00" in actor:
            raise ValueError("Local application operator must be supplied by the server.")
        return actor.strip()

    def _now(self) -> datetime:
        now = self.clock()
        if not isinstance(now, datetime) or now.tzinfo is not None:
            raise ValueError("Ledger clock must return naive factory-local datetime.")
        return now.replace(microsecond=0)

    def _load_in_progress_internal_operation(
        self, operation_ref: str, *, verb: str
    ) -> Tuple[Dict[str, Any], ExecutionProjection, Dict[str, Any]]:
        with self.ledger.read_snapshot() as scope:
            operation = self.ledger.operation_rows(scope, (operation_ref,))[operation_ref]
            if not operation["identity_active"]:
                reject("这道工序已删除，请刷新后重新选择。", "entity_not_found", 404)
            batch_id = operation["batch_id"]
            if self.memberships.plan_memberships((batch_id,)).states.get(batch_id) != "in_plan":
                reject(f"这道工序不在当前正式计划里，不能{verb}。", "plan_not_writable", 409)
            if operation["source"] != "internal":
                reject(f"外协工序不能{verb}，只支持本厂自制工序。", "constraint_conflict", 409)
            facts = self.ledger.load(scope, (operation_ref,), include_history=False)
        projection = project_loaded_operation(facts, operation_ref)
        if projection.execution_state == "unreported":
            reject(f"这道工序尚未开工报工，不能{verb}。", "constraint_conflict", 409)
        if projection.execution_state == "complete":
            reject(f"这道工序已经报完工，不能{verb}。", "constraint_conflict", 409)
        return operation, projection, facts

    @staticmethod
    def _check_optimistic_baseline(
        projection: ExecutionProjection,
        facts: Mapping[str, Any],
        *,
        task_ref: str,
        execution_state: str,
        previous_estimated_finish_at: Optional[str],
    ) -> Optional[Dict[str, str]]:
        if projection.current_task_ref != task_ref:
            reject("当前正式计划已更新，请刷新页面核对后再操作。", "stale_write", 409)
        if projection.execution_state != execution_state:
            reject("这道工序的报工状态已变化，请刷新页面核对后再操作。", "stale_write", 409)
        existing_estimate = facts["finish_estimates"].get(projection.operation_ref)
        existing_at = None if existing_estimate is None else existing_estimate["estimated_finish_at"]
        if existing_at != previous_estimated_finish_at:
            reject("这道工序的预计完工时间已被更新，请刷新页面核对后再操作。", "stale_write", 409)
        return existing_estimate

    def set_finish_estimate(
        self, operation_ref: str, payload: Mapping[str, Any], *, request_key: str
    ) -> Dict[str, Any]:
        admitted = normalize_finish_estimate_input(operation_ref, payload)

        def guard(_ticket):
            _operation, projection, facts = self._load_in_progress_internal_operation(
                admitted.operation_ref, verb="登记预计完工"
            )
            existing_estimate = self._check_optimistic_baseline(
                projection,
                facts,
                task_ref=admitted.task_ref,
                execution_state=admitted.execution_state,
                previous_estimated_finish_at=admitted.previous_estimated_finish_at,
            )
            if projection.open_pause is not None:
                reject("这道工序当前处于暂停状态，请先取消暂停或复工报工后再填预计完工。", "constraint_conflict", 409)
            latest_actual = _latest_actual_time(projection)
            if latest_actual is not None and admitted.estimated_finish_dt <= latest_actual:
                reject("预计完工时刻必须晚于已报工的实际时间。", fields=("estimated_finish_at",))
            now = self._now()
            if admitted.estimated_finish_dt <= now:
                reject("预计完工时刻必须晚于当前时间。", fields=("estimated_finish_at",))
            existing_at = None if existing_estimate is None else existing_estimate["estimated_finish_at"]
            existing_updated_at = None if existing_estimate is None else existing_estimate["updated_at"]
            return existing_at, existing_updated_at, now

        def mutate(checked):
            existing_at, existing_updated_at, now = checked
            if existing_at == admitted.estimated_finish_at:
                return WorkbenchCommandOutcome(
                    "unchanged",
                    {
                        "operation_ref": admitted.operation_ref,
                        "estimated_finish_at": existing_at,
                        "updated_at": existing_updated_at,
                    },
                )
            updated_at = now.isoformat(timespec="seconds")
            self.repo.upsert_finish_estimate(
                operation_ref=admitted.operation_ref,
                estimated_finish_at=admitted.estimated_finish_at,
                updated_at=updated_at,
                local_operator=self._actor(),
                declared_operator=admitted.declared_operator,
                request_key=request_key,
            )
            return WorkbenchCommandOutcome(
                "committed",
                {
                    "operation_ref": admitted.operation_ref,
                    "estimated_finish_at": admitted.estimated_finish_at,
                    "updated_at": updated_at,
                },
            )

        return self.commands.execute(
            request_key=request_key,
            action="execution.finish_estimate",
            context_ref=admitted.operation_ref,
            normalized_input=admitted.canonical_input(),
            admit_ticket=lambda: None,
            guard=guard,
            mutate=mutate,
        )

    def register_pause(self, operation_ref: str, payload: Mapping[str, Any], *, request_key: str) -> Dict[str, Any]:
        admitted = normalize_pause_input(operation_ref, payload)

        def guard(_ticket):
            operation, projection, facts = self._load_in_progress_internal_operation(
                admitted.operation_ref, verb="登记暂停"
            )
            self._check_optimistic_baseline(
                projection,
                facts,
                task_ref=admitted.task_ref,
                execution_state=admitted.execution_state,
                previous_estimated_finish_at=admitted.previous_estimated_finish_at,
            )
            if self.repo.batch_pinned(operation["batch_id"]):
                reject("这批已钉死，请先解除钉死再登记暂停。", "constraint_conflict", 409)
            if projection.open_pause is not None:
                reject("这道工序已经处于暂停状态，不需要重复登记。", "constraint_conflict", 409)
            if projection.remaining_quantity == 0:
                reject(
                    "这道工序已完成全部计划件数（剩余数量为 0），不能登记暂停让机；"
                    "请补齐完工时间或有效工时完成报工，或先更正完成数量。",
                    "constraint_conflict",
                    409,
                )
            return self._now(), projection.finish_estimate is not None

        def mutate(checked):
            now, has_estimate = checked
            pause_ref = new_ref()
            paused_at = now.isoformat(timespec="seconds")
            self.repo.insert_pause(
                pause_ref=pause_ref,
                operation_ref=admitted.operation_ref,
                paused_at=paused_at,
                reason=admitted.reason,
                local_operator=self._actor(),
                declared_operator=admitted.declared_operator,
                request_key=request_key,
            )
            if has_estimate:
                self.repo.delete_finish_estimates((admitted.operation_ref,))
            return WorkbenchCommandOutcome(
                "committed",
                {
                    "pause_ref": pause_ref,
                    "operation_ref": admitted.operation_ref,
                    "paused_at": paused_at,
                    "reason": admitted.reason,
                },
            )

        return self.commands.execute(
            request_key=request_key,
            action="execution.pause",
            context_ref=admitted.operation_ref,
            normalized_input=admitted.canonical_input(),
            admit_ticket=lambda: None,
            guard=guard,
            mutate=mutate,
        )

    def cancel_pause(self, operation_ref: str, payload: Mapping[str, Any], *, request_key: str) -> Dict[str, Any]:
        op_ref, pause_ref = normalize_pause_cancel_input(operation_ref, payload)

        def guard(_ticket):
            with self.ledger.read_snapshot() as scope:
                operation = self.ledger.operation_rows(scope, (op_ref,))[op_ref]
            if not operation["identity_active"]:
                reject("这道工序已删除，请刷新后重新选择。", "entity_not_found", 404)
            current_open_ref = self.repo.open_pause_ref(op_ref)
            if current_open_ref is None:
                reject("这道工序当前没有未关闭的暂停记录，请刷新页面后核对。", "stale_write", 409)
            if current_open_ref != pause_ref:
                reject("这道工序当前已是另一笔暂停记录，不能取消原来的暂停。请刷新页面后核对。", "stale_write", 409)
            return self._now()

        def mutate(now: datetime):
            closed_at = now.isoformat(timespec="seconds")
            closed_kind = ExecutionPauseClosedKind.CANCELLED.value
            self.repo.close_pause(pause_ref, closed_at=closed_at, closed_kind=closed_kind)
            return WorkbenchCommandOutcome(
                "committed",
                {
                    "pause_ref": pause_ref,
                    "operation_ref": op_ref,
                    "closed_at": closed_at,
                    "closed_kind": closed_kind,
                },
            )

        return self.commands.execute(
            request_key=request_key,
            action="execution.pause_cancel",
            context_ref=op_ref,
            normalized_input={"pause_ref": pause_ref},
            admit_ticket=lambda: None,
            guard=guard,
            mutate=mutate,
        )
