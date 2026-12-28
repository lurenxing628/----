"""Process actions inside the caller's BEGIN IMMEDIATE and receipt transaction."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple

from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_identity import WorkbenchEntityIdentity
from core.services.process.workflow_settlement import settle_part_workflows
from data.repositories.external_group_repo import ExternalGroupRepository

from .group_apply import active_group_members, apply_groups_plan, group_changes, plan_groups_write, prepare_groups
from .group_defaults import (
    apply_default_segments,
    default_catalog,
    default_segments,
    discard_groups,
    require_discarded,
)
from .projection import project_created_group
from .route_plan import apply_route_plan, plan_route
from .route_preview import ProcessRoutePreviewService
from .scope import join_group_suppliers
from .stage_apply import (
    apply_prepared_hours,
    apply_source_updates,
    hours_op_changes,
    prepare_hours,
    prepare_source,
    source_catalog,
    source_group_changes,
    source_op_updates,
)

if TYPE_CHECKING:
    from .scope import ProcessFactScope

#: 前一阶段未齐备时，预检与保存共用的一条拒绝提示（按前一阶段说清要先做什么）。
_PREVIOUS_STAGE_PENDING = {
    "route": "工艺路线尚未保存或已变化，这一步没有保存。请先保存工艺路线，再继续。",
    "source": "工序归属尚未齐全，工时没有保存。请先补齐并保存工序归属，再填写工时。",
}


Segment = Tuple[Tuple[int, ...], str, Any]


@dataclass
class PreparedProcessChange:
    """A stage's change to part ``identity``, prepared from its command's current facts: the part's template
    ``operations`` it was judged against and the change; a route's ``changes`` are its ``RoutePlan``."""

    action: str
    identity: WorkbenchEntityIdentity
    operations: Sequence[Dict[str, Any]]
    changes: Any
    affected: Sequence[Dict[str, Any]]
    auxiliary: object
    # The merged segments a source save's defaults create (``group_defaults.default_segments``), planned with the
    # change: its preview shows them and its save writes them.
    segments: Tuple[Segment, ...] = ()
    # For source saves, precomputed external_group_issues per affected group_id so stage_preview reuses them.
    affected_issues: Optional[Dict[str, Any]] = None
    # For source previews, ``segments`` as the preview shows them (``project_created_group``).
    created_groups: Optional[List[Dict[str, Any]]] = None


def _newly_outsourced(old, source, type_key):
    """A source change that makes an operation outsourced afresh, so the default segments apply to it."""
    return source == "external" and (
        old["source"] != "external" or old["op_type_id"] != type_key or old["supplier_id"] is None
    )


def _source_segments(changes, operations, catalog_reader) -> Tuple[Segment, ...]:
    """The merged segments the defaults create among the active ``operations`` as the source ``changes`` leave them:
    the runs of operations the changes newly outsource (``_newly_outsourced``)."""
    by_id = {row["id"]: row for row in operations if row["status"] == "active"}
    candidates = {
        by_id[key]["seq"]: (type_key, supplier)
        for source, type_key, supplier, key in changes
        if _newly_outsourced(by_id[key], source, type_key)
    }
    return default_segments(sorted(row["seq"] for row in by_id.values()), candidates, catalog_reader=catalog_reader)


class WorkbenchProcessMutationService:
    def __init__(self, conn):
        self.conn = conn

    def _apply_source_write(self, prepared) -> bool:
        """Write a source save: discard its affected groups, revise the merged groups whose supplier it changes, write
        its operations' choices, then create its planned default segments. Returns whether any fact was written."""
        part_no, operations = prepared.identity.entity_key, prepared.operations
        discard_groups(self.conn, part_no, prepared.affected, operations)
        if prepared.auxiliary:
            group_repo = ExternalGroupRepository(self.conn)
            for group_id, supplier_id in prepared.auxiliary:
                group_repo.update(group_id, {"supplier_id": supplier_id})
        source_updates = source_op_updates(prepared.changes, operations)
        if source_updates:
            apply_source_updates(self.conn, source_updates)
        ids = {row["seq"]: row["id"] for row in operations if row["status"] == "active"}
        apply_default_segments(self.conn, part_no, prepared.segments, ids)
        return bool(prepared.affected or prepared.changes or prepared.auxiliary)

    @staticmethod
    def _identities(identities):
        return {row["ref"]: WorkbenchEntityIdentity.from_row(row) for row in identities}

    def prepare_checked(self, action, payload, identity, scope: ProcessFactScope):
        """Own the actual change prepared from this command's current facts."""
        return self.admit(self._prepare(action, payload, identity, scope, include_preview_details=False), payload)

    @staticmethod
    def admit(prepared, payload):
        """``prepared`` once its command may write it: a route must be confirmable, and a route or source
        save must name exactly the groups it discards."""
        if prepared.action == "route_confirm" and not prepared.changes.can_confirm:
            raise WorkbenchCommandRejected("route_invalid", "路线预检未通过，请核对完整诊断后重新保存。", 422)
        if prepared.action in ("route_confirm", "source_confirm"):
            require_discarded(payload["discard_group_refs"], prepared.affected)
        return prepared

    def prepare_review(self, action, payload, identity, scope: ProcessFactScope):
        """The review projects the same domain change applied on save, from the facts of part ``identity``
        its stage reads in ``scope``: a route the part's template among the route facts, which read the outsourcing
        catalogs only for a route or a stored choice that needs them; any other stage the judged facts, with the
        default segments a source save creates. A route is planned in full whether or not it can be saved, so its
        preview shows every diagnostic."""
        return self._prepare(action, payload, identity, scope, include_preview_details=True)

    def _prepare(self, action, payload, identity, scope: ProcessFactScope, *, include_preview_details: bool):
        stage = action[: -len("_confirm")]
        part = scope.part_row()
        if stage == "route":
            route_facts = scope.route_facts()
            operations, groups = route_facts.template(identity.entity_key)
            plan = plan_route(
                ProcessRoutePreviewService(facts=route_facts),
                payload["route"],
                part=part,
                operations=operations,
                groups=groups,
            )
            return PreparedProcessChange(action, identity, operations, plan, plan.affected_groups, None)
        raw = scope.raw_facts()
        operations, groups = raw.operations, raw.groups
        # 前一阶段的零件章由唯一结算器写在零件行上，直接读它判定能否进入这一阶段。
        previous = "route" if stage in ("source", "groups") else "source"
        if part[previous + "_confirmed_at"] is None:
            raise WorkbenchCommandRejected("stage_not_ready", _PREVIOUS_STAGE_PENDING[previous])
        segments: Tuple[Segment, ...] = ()
        affected_issues = None
        created_groups = None
        if stage == "hours":
            changes = prepare_hours(payload, operations, groups)
            affected, auxiliary = [], None
        else:
            op_types, outsourcing = scope.op_type_catalog(), scope.outsourcing_catalog()
            references = {**op_types.references, **outsourcing.references}
            identities = self._identities(op_types.identities + outsourcing.identities)
            catalog = source_catalog(references)
            if stage == "groups":
                changes, affected = prepare_groups(payload, operations, groups, identities, catalog=catalog)
                names = {key: row["name"] for key, row in catalog[1].items()}
                auxiliary = group_changes(changes, affected, names=names, by_group=active_group_members(operations))
            else:
                changes = prepare_source(payload, operations, identities, catalog=catalog)
                affected, auxiliary, affected_issues = source_group_changes(
                    changes, operations, groups, include_issues=include_preview_details
                )
                _types, suppliers, capabilities = catalog
                segments = _source_segments(
                    changes,
                    operations,
                    lambda: default_catalog(suppliers, capabilities, references["WorkbenchOpTypePolicies"]),
                )
                if include_preview_details:
                    created_groups = [
                        project_created_group(sequences, suppliers[supplier_id]["name"], total_us)
                        for sequences, supplier_id, total_us in segments
                    ]
                    if affected:
                        supplier_refs = {row["entity_key"]: row["ref"] for row in outsourcing.identities}
                        affected = join_group_suppliers(affected, suppliers, supplier_refs)
        return PreparedProcessChange(
            action,
            identity,
            operations,
            changes,
            affected,
            auxiliary,
            segments,
            affected_issues if include_preview_details else None,
            created_groups,
        )

    def apply_prepared(self, prepared, *, now: datetime):
        """Apply the held change directly inside the command's write lock; when facts changed, settle workflow stamps
        once with ``now``, otherwise return unchanged without resettling."""
        if not self.conn.in_transaction:
            raise RuntimeError("工艺动作必须在外层BEGIN IMMEDIATE命令事务内执行。")
        identity, operations = prepared.identity, prepared.operations
        part_no = identity.entity_key
        stage = prepared.action[: -len("_confirm")]
        if stage == "route":
            facts_changed = apply_route_plan(self.conn, part_no, prepared.changes, part_fields={})
        elif stage == "groups":
            plan = plan_groups_write(
                part_no,
                prepared.changes,
                prepared.affected,
                operations,
                changes=prepared.auxiliary,
            )
            facts_changed = plan is not None
            if plan is not None:
                apply_groups_plan(self.conn, part_no, plan)
        elif stage == "source":
            facts_changed = self._apply_source_write(prepared)
        else:
            updates, group_updates = prepared.changes
            op_changes = hours_op_changes(updates)
            facts_changed = bool(op_changes or group_updates)
            if facts_changed:
                apply_prepared_hours(self.conn, op_changes, group_updates)
        if not facts_changed:
            return WorkbenchCommandOutcome(
                "unchanged",
                {"entity_ref": identity.ref, "business_code": part_no, "stage": stage},
            )
        settle_part_workflows(self.conn, [part_no], now=now)
        return WorkbenchCommandOutcome(
            "committed",
            {"entity_ref": identity.ref, "business_code": part_no, "stage": stage},
        )
