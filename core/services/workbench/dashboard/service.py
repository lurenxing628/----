"""Bounded dashboard catalog and details; no GET mutates identities or facts."""

import hashlib
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Union

from core.infrastructure.transaction import TransactionManager
from core.models.content import read_stored_json
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import (
    DashboardQuery,
    empty_handling,
    page,
    parse_dashboard_item_ref,
)
from core.models.workbench_dashboard_input import transition_rules
from core.services.workbench.execution.ledger import ExecutionLedgerService
from core.shared.pagination import page_count
from core.shared.strict_json import canonical_json, clone_json
from data.repositories.workbench_dashboard_repo import WorkbenchDashboardRepository

from .chassis import DashboardBoard, DashboardPlanChassis
from .compact_rows import (
    EMPTY_HANDLING_VIEW,
    DashboardListEntry,
    task_actual_dicts,
    task_delivery_row,
    task_downtime_dicts,
)
from .downtime import build_downtime_observation, downtime
from .execution import actual, evaluate_actual_operation, project_actual_assessment
from .external import load_external_item
from .external_handling import project_external_item
from .facts import DashboardFacts
from .projection import build_live_delivery_observation, delivery, project_material_batch_fact

# 每类风险的目的页与一组定位键（目的页键名, 来源键名）：正式计划甘特用自己的焦点字段 selected_*，
# 现场执行（实际甘特与现场记录）和批次页保留各自的协议；当前未评估的来源不带定位，直接打开目的页概览。
_TARGETS = {
    "delivery": (("gantt",), (("plan_ref", "plan_ref"), ("selected_batch_ref", "batch_ref"))),
    "downtime": (("gantt",), (("plan_ref", "plan_ref"), ("selected_task_ref", "task_ref"))),
    "actual": (
        ("fieldgantt", "field"),
        (("plan_ref", "plan_ref"), ("task_ref", "task_ref"), ("operation_ref", "operation_ref")),
    ),
    "material": (("batches",), (("batch_ref", "batch_ref"),)),
}


def navigation(item, *, current=True):
    views, keys = _TARGETS[item["category"]]
    if not current:
        return [
            {
                "view": views[0],
                "context": {},
                "enabled": False,
                "reason": (
                    "这条安排已不在当前正式计划中，请先核对原记录。"
                    if views[0] == "fieldgantt"
                    else "这条记录已不在当前范围内，无法直接定位。"
                ),
            }
        ]
    source = item["source"]
    return [
        {"view": view, "context": {target: source[key] for target, key in keys}, "enabled": True, "reason": None}
        for view in views
    ]


def matches(
    category_name: str,
    subject: str,
    handling: Mapping[str, Any],
    query: DashboardQuery,
    term: str,
) -> bool:
    """Single filter predicate shared by board entries, list items and single-item detail checks."""
    if query.category != "all" and category_name != query.category:
        return False
    if (
        query.status == "open"
        and handling["status"] == "closed"
        or query.status not in ("all", "open", handling["status"])
    ):
        return False
    if not term:
        return True
    text = " ".join([subject] + [handling[key] or "" for key in ("owner", "action", "remark")])
    return term in text.casefold()


def _handling_view(stored, now):
    handling = stored["handling"] if stored else empty_handling()
    deadline = handling["deadline"]
    return {
        **handling,
        "deadline_overdue": bool(deadline and deadline < now.date().isoformat() and handling["status"] != "closed"),
        "history_count": stored["revision"] if stored else 0,
    }


@dataclass(frozen=True)
class ExternalItemCapture:
    """One outsourcing item's captured receipt facts (including nullable source_gap), read inside a snapshot."""

    item_ref: str
    now: datetime
    identity: Dict[str, Any]
    saved: Optional[Dict[str, Any]]
    entry: Optional[Dict[str, Any]]


@dataclass(frozen=True)
class MaterialItemCapture:
    """One batch's readiness observations, projected inside the snapshot (they look up permanent refs)."""

    item_ref: str
    now: datetime
    identity: Dict[str, Any]
    saved: Optional[Dict[str, Any]]
    observations: List[Dict[str, Any]]


@dataclass(frozen=True)
class PlanItemCapture:
    """One delivery, execution or downtime item's plan facts; their observations need no SQLite."""

    item_ref: str
    now: datetime
    identity: Dict[str, Any]
    saved: Optional[Dict[str, Any]]
    facts: DashboardFacts


CommandItemCapture = Union[ExternalItemCapture, MaterialItemCapture, PlanItemCapture]


class WorkbenchDashboardService:
    def __init__(self, conn):
        self.conn = conn
        self.repo = WorkbenchDashboardRepository(conn)

    @contextmanager
    def read_snapshot(self):
        with TransactionManager(self.conn).transaction():
            yield

    def _require_snapshot(self):
        if not self.conn.in_transaction:
            raise RuntimeError("Dashboard reads require a caller-owned snapshot")

    @staticmethod
    def _not_found():
        return WorkbenchCommandRejected(
            "entity_not_found",
            "这条记录已不在当前筛选结果中，请刷新后重试。",
            404,
        )

    def load_saved_state(self, item_ref) -> Optional[Dict[str, Any]]:
        """Read one item's stored handling state under the caller's snapshot; dashboard commands read this first so
        SQLite fixes the read snapshot before the command samples its clock."""
        self._require_snapshot()
        raw_saved = self.repo.stored_by_ref(item_ref)
        if raw_saved is None:
            return None
        return {
            "revision": raw_saved["revision"],
            "handling": read_stored_json(raw_saved["handling_json"], dict),
            "origin": read_stored_json(raw_saved["origin_json"], dict),
        }

    def load_command_item(
        self,
        item_ref,
        identity,
        as_of,
        *,
        saved: Optional[Dict[str, Any]],
        include_diagnosis: bool = True,
    ) -> CommandItemCapture:
        """Read the rest of one item's source closure under the snapshot ``saved`` (``load_saved_state``) was read in;
        project_command_item() needs no SQLite."""
        category_name = identity["category"]
        if category_name == "external":
            entry = load_external_item(self.conn, as_of, identity["outsourcing_ref"])
            return ExternalItemCapture(item_ref, as_of, identity, saved, entry)
        if category_name == "material":
            observations = DashboardFacts(self.conn, as_of).load_material_item(identity["batch_ref"])
            return MaterialItemCapture(item_ref, as_of, identity, saved, observations)
        facts = DashboardFacts(self.conn, as_of)
        facts.load_plan_item(identity, include_diagnosis=include_diagnosis)
        return PlanItemCapture(item_ref, as_of, identity, saved, facts)

    def load_detail_item(self, item_ref, as_of, query) -> CommandItemCapture:
        """Read one detail item's source closure after verifying its deterministic ref and category filter."""
        identity = parse_dashboard_item_ref(item_ref)
        if query.category != "all" and identity["category"] != query.category:
            raise self._not_found()
        saved = self.load_saved_state(item_ref)
        return self.load_command_item(item_ref, identity, as_of, saved=saved)

    def project_command_item(self, captured: CommandItemCapture) -> Dict[str, Any]:
        """Project a single captured command item with the exact list-side decoration and guard."""
        identity, saved, now = captured.identity, captured.saved, captured.now
        if isinstance(captured, ExternalItemCapture):
            if captured.entry is None:
                raise self._not_found()
            projected = project_external_item(
                captured.item_ref,
                identity["outsourcing_ref"],
                captured.entry,
                saved,
            )
            if projected is None:
                raise self._not_found()
            return self._decorate(projected, saved, now)
        if isinstance(captured, MaterialItemCapture):
            found = captured.observations
        elif identity["category"] == "delivery":
            found = delivery(captured.facts)
        elif identity["category"] == "actual":
            found = actual(captured.facts)
        else:
            found = downtime(captured.facts)
        if found:
            obs = found[0]
            if obs["risk"]["active"] is not True and saved is None:
                raise self._not_found()
            item = dict(obs, item_ref=captured.item_ref, navigation=navigation(obs), source_state="current")
        else:
            if saved is None:
                raise self._not_found()
            item = self._not_currently_evaluated(saved)
        return self._decorate(item, saved, now)

    def project_detail_item(self, captured: CommandItemCapture, query):
        """Project one detail item and verify it matches ``query``'s status and search filters."""
        item = self.project_command_item(captured)
        if not matches(item["category"], item["subject"], item["handling"], query, query.query.strip().casefold()):
            raise self._not_found()
        return item

    @staticmethod
    def _not_currently_evaluated(saved):
        item: Dict[str, Any] = dict(
            clone_json(saved["origin"]),
            source_state="not_currently_evaluated",
            risk={
                "active": None,
                "code": "source_not_currently_evaluated",
                "message": "该记录属于旧计划或已不在当前范围，请人工确认风险是否已解除。",
            },
            _guard={"source_revision": None},
        )
        item["navigation"] = navigation(item, current=False)
        return item

    def _decorate(self, item, saved, now):
        handling = saved["handling"] if saved else empty_handling()
        guard_source = item["source"]
        if item["category"] == "delivery" and item["risk"]["code"] == "unscheduled_overdue":
            ev = guard_source["evaluation"]
            guard_source = {
                **guard_source,
                "evaluation": {key: value for key, value in ev.items() if key not in ("delay_hours", "delay_days")},
            }
        handling_revision = saved["revision"] if saved else 0
        source_digest = hashlib.sha256(
            canonical_json(
                {
                    "source_revision": item["_guard"]["source_revision"],
                    "source": guard_source,
                    "risk": item["risk"],
                }
            ).encode("utf-8")
        ).hexdigest()
        item["_baseline"] = (handling_revision, item["source_state"], item["risk"]["code"], source_digest)
        item.update(
            handling=_handling_view(saved, now),
            handling_revision=handling_revision,
            source_digest=source_digest,
            transition_rules=transition_rules(handling["status"]),
            _handling=handling,
        )
        item["capabilities"] = {action: True for action in self.item_actions(item)}
        item["blocked_reasons"] = []
        return item

    @staticmethod
    def item_actions(item) -> List[str]:
        return ["reopen"] if item["handling"]["status"] == "closed" else ["transition"]

    def public_item(self, item):
        return {key: value for key, value in item.items() if not key.startswith("_") and key != "anchor_ref"}

    def _materialize_board_entry(
        self,
        board: DashboardBoard,
        chassis: DashboardPlanChassis,
        entry: DashboardListEntry,
        origins_by_ref: Mapping[str, str],
        unreported_actual_facts: Optional[Mapping[str, Any]],
    ) -> Dict[str, Any]:
        if entry.source_state == "not_currently_evaluated" and entry.category != "external":
            assert entry.saved is not None
            saved_with_origin = {
                **entry.saved,
                "origin": read_stored_json(origins_by_ref[entry.item_ref], dict),
            }
            return self._decorate(self._not_currently_evaluated(saved_with_origin), saved_with_origin, board.as_of)
        if entry.category == "delivery":
            assert chassis.item_plan_ref is not None
            ev = entry.payload_key
            batch_rows = [task_delivery_row(task) for task in chassis.tasks_by_batch.get(ev.batch_id, ())]
            official_item = chassis.official_delivery_by_batch_ref.get(ev.batch_ref)
            obs = build_live_delivery_observation(
                chassis.item_plan_ref,
                ev,
                batch_rows,
                official_item=official_item,
            )
            if obs["delay_diagnosis"] is not None:
                obs["delay_diagnosis"] = clone_json(obs["delay_diagnosis"])
        elif entry.category == "downtime":
            hits = chassis.downtime_hits
            assert hits is not None and chassis.item_plan_ref is not None
            task = hits.tasks[entry.payload_key]
            obs = build_downtime_observation(
                *task_downtime_dicts(task, chassis.item_plan_ref),
                chassis.machine_by_id,
                chassis.machine_downtimes,
                hits.response.task_hits,
                hits.response.task_overlaps[entry.payload_key],
                chassis.machine_downtime_revisions,
                chassis.recorded_downtime_time,
            )
        elif entry.category == "actual":
            task_idx, assessment = entry.payload_key
            task = chassis.planned_tasks[task_idx]
            if assessment is None:
                assert unreported_actual_facts is not None
                assessment = evaluate_actual_operation(
                    unreported_actual_facts,
                    board.as_of,
                    operation_ref=task.operation_ref,
                    source=task.source,
                    start_us=task.start_us,
                    end_us=task.end_us,
                    basis_unit_us=task.basis_unit_us,
                    basis_quantity=task.basis_quantity,
                )
            obs = project_actual_assessment(assessment, *task_actual_dicts(task, chassis.item_plan_ref))
        elif entry.category == "material":
            obs = project_material_batch_fact(entry.payload_key)
        else:
            obs = project_external_item(
                entry.item_ref, entry.payload_key, board.external_receipts[entry.payload_key], entry.saved
            )
            assert obs is not None
            return self._decorate(obs, entry.saved, board.as_of)
        item = dict(obs, item_ref=entry.item_ref, navigation=navigation(obs), source_state="current")
        return self._decorate(item, entry.saved, board.as_of)

    def prepare_workspace(
        self,
        board: DashboardBoard,
        query: DashboardQuery,
        *,
        chassis: DashboardPlanChassis,
        check_item_ref: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Filter, sort, paginate lightweight board entries and materialize ONLY the current page (<= query.size)."""
        term = query.query.strip().casefold()
        selected = [
            entry
            for entry in board.entries
            if matches(entry.category, entry.subject, entry.handling or EMPTY_HANDLING_VIEW, query, term)
        ]

        def sort_key(entry: DashboardListEntry):
            handling = entry.handling or EMPTY_HANDLING_VIEW
            value = (
                entry.subject
                if query.sort == "subject"
                else entry.category
                if query.sort == "category"
                else handling[query.sort]
            )
            return value is None, value, entry.item_ref

        selected.sort(key=sort_key, reverse=query.direction == "desc")
        effective_number = min(query.number, page_count(len(selected), query.size))
        page_entries, pagination = page(
            selected, effective_number, query.size, [{"field": query.sort, "direction": query.direction}]
        )
        missing_origin_refs = [
            entry.item_ref
            for entry in page_entries
            if entry.source_state == "not_currently_evaluated" and entry.category != "external"
        ]
        origins_by_ref = self.repo.stored_origins_by_refs(missing_origin_refs) if missing_origin_refs else {}
        missing_actual_op_refs = [
            chassis.planned_tasks[entry.payload_key[0]].operation_ref
            for entry in page_entries
            if entry.category == "actual" and entry.source_state == "current" and entry.payload_key[1] is None
        ]
        unreported_actual_facts: Optional[Dict[str, Any]] = None
        if missing_actual_op_refs:
            ledger = ExecutionLedgerService(self.conn, current_plan_provider=None)
            with ledger.read_snapshot() as scope:
                unreported_ops = ledger.operation_rows(scope, missing_actual_op_refs)
            unreported_actual_facts = {
                "operations": unreported_ops,
                "active_loaded": set(unreported_ops),
                "active_reports": {},
                "current_tasks": {},
                "comparison_tasks": {},
                "latest_pauses": {},
                "finish_estimates": {},
                "plan": None,
            }
        page_items = [
            self._materialize_board_entry(board, chassis, entry, origins_by_ref, unreported_actual_facts)
            for entry in page_entries
        ]
        result: Dict[str, Any] = {
            "plan": clone_json(chassis.plan),
            "as_of": board.as_of_text,
            "categories": clone_json(board.categories),
            "candidate_catalog": clone_json(board.candidate_catalog),
            "items": [self.public_item(item) for item in page_items],
            "page": pagination,
            "scope": query.scope(),
        }
        if check_item_ref is not None:
            result["checked_item"] = {
                "item_ref": check_item_ref,
                "in_scope": any(entry.item_ref == check_item_ref for entry in selected),
            }
        return result
