"""Bounded dashboard catalog and details; no GET mutates identities or facts."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Tuple, Union

from core.infrastructure.connection_guards import query_only
from core.infrastructure.transaction import TransactionManager
from core.models.content import read_stored_json
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import (
    CATEGORIES,
    MAX_FACT_ROWS,
    DashboardQuery,
    empty_handling,
    page,
    reference,
)
from core.models.workbench_dashboard_input import transition_rules
from core.services.material.stage_availability import MaterialReadiness
from core.shared.strict_json import clone_json
from data.repositories.workbench_dashboard_repo import WorkbenchDashboardRepository

from .chassis import DashboardBoard, DashboardPlanChassis, stored_by_anchor_map
from .compact_rows import (
    EMPTY_HANDLING_VIEW,
    DashboardListEntry,
    entry_identity,
    single_op_execution_facts,
    task_actual_dicts,
    task_delivery_row,
    task_downtime_dicts,
)
from .downtime import build_downtime_observation
from .execution import project_actual_operation
from .external import load_external, load_external_item
from .external_handling import DashboardExternalHandling, handling_counts, project_external_item
from .facts import DashboardFacts, source_issue
from .policy import (
    mapped_anchors,
    read_stored,
)
from .projection import build_delivery_observation, category, delivery, material_batch_observation, safe_material

# 每类风险的目的页与一组定位键（目的页键名, 来源键名）：正式计划甘特用自己的焦点字段 selected_*，
# 现场执行（实际甘特与现场记录）和批次页保留各自的协议；当前未评估的来源不带定位，直接打开目的页概览。
_TARGETS = {
    "delivery": (("gantt",), (("plan_ref", "plan_ref"), ("selected_batch_ref", "batch_ref"))),
    "downtime": (("gantt",), (("plan_ref", "plan_ref"), ("selected_task_ref", "task_ref"))),
    "actual": (("fieldgantt", "field"), (("plan_ref", "plan_ref"), ("task_ref", "task_ref"), ("operation_ref", "operation_ref"))),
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
                    "这条安排已经不是当前正式计划里的了，请先核对原记录。"
                    if views[0] == "fieldgantt"
                    else "这条来源这次没有参与评估；系统保留原记录，不会换成编号相同的另一条。"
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


def _category_counts(categories, observations_by_category, stored):
    handled_by_category = {name: [] for name in categories}
    for row in stored.values():
        if row["category"] in handled_by_category:
            handled_by_category[row["category"]].append(row)
    categories = {name: dict(summary) for name, summary in categories.items()}
    for name, summary in categories.items():
        scope = observations_by_category.get(name, ())
        # 风险计数与证据缺口从两个独立集合分别产出：已确认风险照计入风险数，缺口单列进 evaluation_gaps。
        summary["known_risk_count"] = sum(row["risk"]["active"] is True for row in scope)
        known = name != "candidate" and summary["state"] in ("loaded", "no_data") and not summary["unknown_count"]
        summary["risk_count"] = summary["known_risk_count"] if known else None
        gaps = []
        for row in scope:
            explicit_gap = row["_evaluation_gap"]
            if explicit_gap is not None:
                gaps.append(explicit_gap)
            elif row["risk"]["active"] is None and row["risk"]["code"] != "due_not_applicable":
                gaps.append({
                    "source_ref": row["anchor_ref"],
                    "subject": row["subject"],
                    "code": row["risk"]["code"],
                    "message": row["risk"]["message"],
                })
        summary["evaluation_gaps"] = gaps
        summary.update(handling_counts(handled_by_category[name]))
    return categories


class DashboardSources:
    """Everything one dashboard read takes from SQLite; project() turns it into items without a connection."""

    def __init__(self, facts, material, external, stored, mappings, identities):
        self.facts, self.material, self.external = facts, material, external
        self.stored, self.mappings, self.identities = stored, mappings, identities


@dataclass(frozen=True)
class ExternalItemCapture:
    """One outsourcing item's captured receipt facts (including nullable source_gap), read inside a snapshot."""

    item_ref: str
    now: datetime
    identity: Dict[str, Any]
    saved: Optional[Dict[str, Any]]
    entry: Dict[str, Any]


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
    def __init__(self, conn, *, context_factory=None):
        self.conn, self.context_factory = conn, context_factory
        self.external_handling = DashboardExternalHandling(conn)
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
            "这一条不在当前查询范围里，系统不会改去读别的来源。请刷新后重试。",
            404,
        )

    def item_identity(self, item_ref):
        """One item's identity under the caller's snapshot; a dashboard command reads it first, so that read fixes the
        snapshot before the command samples its clock (``load_command_item``)."""
        self._require_snapshot()
        identity = self.repo.item_by_ref(item_ref)
        if identity is None:
            raise self._not_found()
        return identity

    def load_command_item(
        self,
        item_ref,
        identity,
        as_of,
        *,
        include_diagnosis: bool = True,
    ) -> CommandItemCapture:
        """Read the rest of one item's source closure under the snapshot its ``identity`` (``item_identity``) was read
        in; project_command_item() needs no SQLite."""
        raw_saved = self.repo.stored_by_ref(item_ref)
        saved = (
            None
            if raw_saved is None
            else {
                **identity,
                "revision": raw_saved["revision"],
                "updated_at": raw_saved["updated_at"],
                "handling": read_stored_json(raw_saved["handling_json"], dict),
                "origin": read_stored_json(raw_saved["origin_json"], dict),
            }
        )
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
        """Read one detail item's source closure after verifying its permanent ref and category filter."""
        reference(item_ref)
        identity = self.item_identity(item_ref)
        if query.category != "all" and identity["category"] != query.category:
            raise self._not_found()
        return self.load_command_item(item_ref, identity, as_of)

    def project_command_item(self, captured: CommandItemCapture) -> Dict[str, Any]:
        """Project a single captured command item with the exact list-side decoration and guard."""
        identity, saved, now = captured.identity, captured.saved, captured.now
        if isinstance(captured, ExternalItemCapture):
            projected = project_external_item(
                captured.item_ref,
                identity["outsourcing_ref"],
                captured.entry,
                saved,
            )
            if projected is None:
                raise self._not_found()
            return self._decorate(projected, saved, identity, now)
        if isinstance(captured, MaterialItemCapture):
            found = captured.observations
        elif identity["category"] == "delivery":
            found, _ = delivery(captured.facts)
        else:
            found, _ = captured.facts.observations(identity["category"])
        if found:
            obs = found[0]
            if obs["risk"]["active"] is not True and saved is None:
                raise self._not_found()
            item = dict(obs, item_ref=captured.item_ref, navigation=navigation(obs), source_state="current")
        else:
            if saved is None:
                raise self._not_found()
            item = self._not_currently_evaluated(saved)
        return self._decorate(item, saved, identity, now)

    def project_detail_item(self, captured: CommandItemCapture, query):
        """Project one detail item and verify it matches ``query``'s status and search filters."""
        item = self.project_command_item(captured)
        if not matches(item["category"], item["subject"], item["handling"], query, query.query.strip().casefold()):
            raise self._not_found()
        return item

    def _load_material(self, facts: DashboardFacts, handled_batch_refs):
        with query_only(self.conn):
            if (
                facts.repo.count_rows("BatchMaterials") > MAX_FACT_ROWS
                or facts.repo.count_rows("BatchMaterialArrivals") > MAX_FACT_ROWS
            ):
                return [], category(
                    "unavailable",
                    issues=[
                        source_issue(
                            "material_fact_limit",
                            "全库物料需求或到料记录超过值班台单次评估上限，未截断或改报零风险；请切到「影响分析」按页查看待排批次，或到「批次管理」筛选核对。",
                        )
                    ],
                )
            req_rows = facts.repo.table("BatchMaterials")
            arr_rows = facts.repo.table("BatchMaterialArrivals")
            availability = MaterialReadiness(requirements=req_rows, arrivals=arr_rows)
            day = facts.now.date().isoformat()
            batches = facts.raw["Batches"]
            unknown = 0
            selected_batches = []
            for batch in batches:
                diagnosis = availability.readiness_diagnostics(batch, day)
                status = diagnosis["status"]
                if status is None:
                    unknown += 1
                if status != "yes" or batch["ref"] in handled_batch_refs:
                    selected_batches.append((batch, diagnosis))
            referenced_ids = [
                req["material_id"]
                for batch, _diagnosis in selected_batches
                for req in availability.requirements[batch["batch_id"]]
            ]
            mat_rows = facts.repo.rows_in("Materials", "material_id", referenced_ids)
        return safe_material(batches, selected_batches, availability, mat_rows, unknown=unknown)

    def load(self, as_of):
        """Read every source under the caller's snapshot; project() then needs no SQLite access."""
        self._require_snapshot()
        facts = DashboardFacts(self.conn, as_of).load()
        stored, identities = read_stored(self.repo)
        handled_material_refs = {
            identity["batch_ref"]
            for identity in identities.values()
            if identity["category"] == "material"
        }
        # 齐套要按批次查来源编号，留在读快照里判断；交期、报工、停机在 project() 里只用已读出的事实。
        material = self._load_material(facts, handled_material_refs)
        external_summary, receipts = load_external(self.conn, as_of, facts)
        external_items, handling = self.external_handling.read(receipts, stored, stored_by_anchor_map(identities))
        return DashboardSources(
            facts,
            material,
            ({**external_summary, **handling}, external_items),
            stored,
            self._anchor_mappings(facts, material[0]),
            identities,
        )

    def _anchor_mappings(self, facts, material):
        """各类风险可能评估到的来源映射一次读出；是否条条有映射，投影时按实际评估到的来源核对。"""
        tasks = [task["task_ref"] for task in facts.tasks]
        anchors = {
            "delivery": facts.delivery_batch_refs,
            "downtime": tasks,
            "material": [row["anchor_ref"] for row in material],
            "actual": tasks,
        }
        return {name: self.repo.mappings(name, refs) for name, refs in anchors.items()}

    def project(self, sources):
        """Pure projection of load(); callers may run it after their read snapshot has ended."""
        facts = sources.facts
        delivery_obs, delivery_summary = delivery(facts)
        observations_by_category, categories = {"delivery": delivery_obs}, {"delivery": delivery_summary}
        for name in ("actual", "downtime"):
            found, categories[name] = facts.observations(name)
            observations_by_category[name] = found
        found, categories["material"] = sources.material
        observations_by_category["material"] = found
        external_summary, external_items = sources.external
        categories["candidate"] = category(facts.candidates["state"], issues=facts.candidates["issues"])
        categories["candidate"].update(
            kind="directory_not_risk",
            run_count=facts.candidates["run_count"],
            entry={"view": "analysis", "target": "/api/workbench/v1/scheduling/runs", "enabled": True},
        )
        stored = sources.stored
        items = self._merge(observations_by_category, sources, facts.now)
        items.extend(self._decorate(item, saved, identity, facts.now) for item, saved, identity in external_items)
        categories = _category_counts(categories, observations_by_category, stored)
        categories["external"] = external_summary
        return {
            "plan": facts.plan,
            "as_of": facts.now.isoformat(timespec="seconds"),
            "items": items,
            "candidate_catalog": facts.candidates,
            "categories": {name: categories[name] for name in CATEGORIES},
        }

    @staticmethod
    def _not_currently_evaluated(saved):
        item: Dict[str, Any] = dict(
            clone_json(saved["origin"]),
            source_state="not_currently_evaluated",
            risk={
                "active": None,
                "code": "source_not_currently_evaluated",
                "message": "原来源当前未评估或已非当前正式，不能认定风险已消除。",
            },
            _guard={"source_revision": None},
        )
        item["navigation"] = navigation(item, current=False)
        return item

    def _merge(self, observations_by_category, sources, now):
        found, stored = self._identified(observations_by_category, sources.mappings), sources.stored
        items = []
        for ref, (item, identity) in found.items():
            # 只列出当前有风险或已有处置的条目；其余几千条无风险观察不逐条规整、不签快照。
            if item["risk"]["active"] is True or ref in stored:
                item = dict(item, item_ref=ref, navigation=navigation(item), source_state="current")
                items.append(self._decorate(item, stored.get(ref), identity, now))
        for ref, saved in stored.items():
            if ref in found or saved["category"] == "external":
                continue
            item = self._not_currently_evaluated(saved)
            identity = sources.identities[ref]
            items.append(self._decorate(item, saved, identity, now))
        return items

    @staticmethod
    def _identified(observations_by_category, loaded):
        found = {}
        for name in ("delivery", "actual", "downtime", "material"):
            selected = observations_by_category[name]
            mappings = mapped_anchors(loaded[name], [row["anchor_ref"] for row in selected])
            for item in selected:
                identity = mappings[item["anchor_ref"]]
                found[identity["item_ref"]] = item, identity
        return found

    def _decorate(self, item, saved, identity, now):
        handling = saved["handling"] if saved else empty_handling()
        item["_guard"] = {
            "source_state": item["source_state"],
            "source_revision": item["_guard"]["source_revision"],
            "identity": identity,
            "revision": saved["revision"] if saved else 0,
            "source": item["source"],
            "risk": item["risk"],
            "handling": handling,
        }
        item.update(
            handling=_handling_view(saved, now),
            transition_rules=transition_rules(handling["status"]),
            _handling=handling,
        )
        item["write_context"] = None
        return item

    @staticmethod
    def item_actions(item) -> List[str]:
        return ["reopen"] if item["handling"]["status"] == "closed" else ["transition"]

    def public_item(self, item):
        public = {key: value for key, value in item.items() if not key.startswith("_") and key != "anchor_ref"}
        if self.context_factory:
            public["write_context"] = self.context_factory(item["item_ref"], self.item_actions(item), item["_guard"])
        return public

    @staticmethod
    def selected(data, query):
        term = query.query.strip().casefold()
        selected = [
            item
            for item in data["items"]
            if matches(item["category"], item["subject"], item["handling"], query, term)
        ]

        def key(item):
            value = item[query.sort] if query.sort in ("subject", "category") else item["handling"][query.sort]
            return value is None, value, item["item_ref"]

        return sorted(selected, key=key, reverse=query.direction == "desc")

    def _materialize_board_entry(
        self,
        board: DashboardBoard,
        chassis: DashboardPlanChassis,
        entry: DashboardListEntry,
    ) -> Dict[str, Any]:
        identity = entry_identity(entry)
        if entry.source_state == "not_currently_evaluated" and entry.category != "external":
            assert entry.saved is not None
            return self._decorate(self._not_currently_evaluated(entry.saved), entry.saved, identity, board.as_of)
        if entry.category == "delivery":
            row = chassis.delivery_items[entry.payload_key]
            batch_id = row["batch_id"]
            batch_rows = [task_delivery_row(chassis.tasks[i]) for i in chassis.schedule_rows_by_batch.get(batch_id, ())]
            obs = build_delivery_observation(
                chassis.item_plan_ref, chassis.version_batches[batch_id], batch_rows, clone_json(row)
            )
        elif entry.category == "downtime":
            hits = chassis.downtime_hits
            assert hits is not None and chassis.item_plan_ref is not None
            task = chassis.tasks[hits.task_indices[entry.payload_key]]
            obs, _ = build_downtime_observation(
                *task_downtime_dicts(task, chassis.item_plan_ref),
                chassis.machine_by_id,
                chassis.machine_downtimes,
                hits.response.task_hits,
                hits.response.task_overlaps[entry.payload_key],
                chassis.machine_downtime_revisions,
                chassis.recorded_downtime_time,
            )
        elif entry.category == "actual":
            assert board.execution_facts is not None
            task = chassis.planned_tasks[entry.payload_key]
            op_facts = single_op_execution_facts(board.execution_facts, task.operation_ref)
            obs, _ = project_actual_operation(op_facts, board.as_of, *task_actual_dicts(task, chassis.item_plan_ref))
        elif entry.category == "material":
            batch, diagnosis = board.material_selected[entry.payload_key]
            obs = material_batch_observation(batch, board.material_availability, diagnosis, board.material_by_id)
        else:
            obs = project_external_item(
                entry.item_ref, entry.payload_key, board.external_receipts[entry.payload_key], entry.saved
            )
            assert obs is not None
            return self._decorate(obs, entry.saved, identity, board.as_of)
        item = dict(obs, item_ref=entry.item_ref, navigation=navigation(obs), source_state="current")
        return self._decorate(item, entry.saved, identity, board.as_of)

    def _prepare_board_workspace(
        self,
        board: DashboardBoard,
        chassis: DashboardPlanChassis,
        query: DashboardQuery,
        *,
        check_item_ref: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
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
        page_entries, pagination = page(
            selected, query.number, query.size, [{"field": query.sort, "direction": query.direction}]
        )
        page_items = [self._materialize_board_entry(board, chassis, entry) for entry in page_entries]
        return self._workspace_result(
            clone_json(chassis.plan),
            board.as_of_text,
            clone_json(board.categories),
            clone_json(board.candidate_catalog),
            page_items,
            pagination,
            query,
            check_item_ref,
            in_scope=any(entry.item_ref == check_item_ref for entry in selected) if check_item_ref is not None else False,
        )

    def prepare_workspace(
        self,
        data,
        query: DashboardQuery,
        *,
        chassis: Optional[DashboardPlanChassis] = None,
        check_item_ref: Optional[str] = None,
    ):
        if isinstance(data, DashboardBoard):
            assert chassis is not None
            return self._prepare_board_workspace(data, chassis, query, check_item_ref=check_item_ref)
        selected = self.selected(data, query)
        items, pagination = page(
            selected, query.number, query.size, [{"field": query.sort, "direction": query.direction}]
        )
        return self._workspace_result(
            data["plan"], data["as_of"], data["categories"], data["candidate_catalog"],
            items, pagination, query, check_item_ref,
            in_scope=any(item["item_ref"] == check_item_ref for item in selected) if check_item_ref is not None else False,
        )

    def _workspace_result(
        self, plan, as_of_text, categories, catalog, page_items, pagination, query, check_item_ref, *, in_scope: bool
    ):
        result: Dict[str, Any] = {
            "plan": plan, "as_of": as_of_text, "categories": categories, "candidate_catalog": catalog,
            "items": [self.public_item(item) for item in page_items], "page": pagination, "scope": query.scope(),
        }
        if check_item_ref is not None:
            result["checked_item"] = {"item_ref": check_item_ref, "in_scope": in_scope}
        return result, page_items
