"""Process actions inside the caller's BEGIN IMMEDIATE and receipt transaction."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence
from uuid import uuid4

from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_identity import WorkbenchEntityIdentity
from core.services.process.workflow_state import (
    project_part_workflow,
    reset_part_confirmations_from,
    stamp_stage_confirmation,
    validate_stage_plan,
)
from data.repositories.external_group_repo import ExternalGroupRepository

from .group_apply import active_group_members, apply_groups_plan, group_changes, plan_groups_write, prepare_groups
from .group_defaults import (
    attach_merged_group_members,
    default_catalog,
    default_segments,
    discard_groups,
    plan_group_discard,
    require_discarded,
)
from .route_plan import apply_route_plan, confirm_route_plan, plan_route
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

#: 前一阶段没确认时，预检与确认共用的一条拒绝提示（按前一阶段说清要先做什么）。
_PREVIOUS_STAGE_PENDING = {
    "route": "工艺路线还没有确认或已变化，这一步没有保存。请先点「确认保存路线」，再继续。",
    "source": "工序归属还没有确认或已变化，工时没有保存。请先点「保存归属并继续」，再填写工时。",
}


@dataclass
class PreparedProcessChange:
    """A stage's change to part ``identity``, prepared from its command's current facts: the part's template
    ``operations`` and stage ``workflow`` it was judged against, and the change; a route's ``changes`` are its
    ``RoutePlan``."""

    action: str
    identity: WorkbenchEntityIdentity
    operations: Sequence[Dict[str, Any]]
    workflow: Dict[str, Any]
    changes: Any
    affected: Sequence[Dict[str, Any]]
    auxiliary: object
    # What a source confirmation's default segments read on apply, the ``group_defaults.default_catalog`` arguments
    # its dictionaries give; for group edits, holds the shared active-members-by-group index built once at review.
    defaults: Optional[Any]
    # For source confirmations, precomputed external_group_issues per affected group_id so stage_preview reuses them.
    affected_issues: Optional[Dict[str, Any]] = None
    # Commit-path confirmation catalog: (raw_ops, raw_groups, op_types_by_id, suppliers, capabilities, profiles).
    confirm_catalog: Optional[tuple] = None


def _newly_outsourced(old, source, type_key):
    """A source change that makes an ungrouped operation outsourced afresh, so the default segments apply to it."""
    return source == "external" and old["ext_group_id"] is None and (
        old["source"] != "external" or old["op_type_id"] != type_key or old["supplier_id"] is None)


def _planned_confirmation_state(
    confirm_catalog,
    *,
    op_patches: Dict[int, Dict[str, Any]],
    group_patches: Dict[str, Dict[str, Any]],
    deleted_group_ids,
    created_groups: Sequence[Dict[str, Any]],
):
    raw_ops, raw_groups, op_types_by_id, suppliers, capabilities, profiles = confirm_catalog
    final_groups = [
        {**group, **group_patches[group["group_id"]]} if group["group_id"] in group_patches else group
        for group in raw_groups
        if group["group_id"] not in deleted_group_ids
    ] + list(created_groups)
    final_ops = [
        {**op, **op_patches[op["id"]]} if op["id"] in op_patches else op
        for op in raw_ops
    ]
    return final_ops, final_groups, op_types_by_id, suppliers, capabilities, profiles


class WorkbenchProcessMutationService:
    def __init__(self, conn):
        self.conn = conn

    def _plan_source_write(self, prepared):
        part_no, operations = prepared.identity.entity_key, prepared.operations
        discard = plan_group_discard(prepared.affected, operations)
        # Each final patch starts as a copy of its detach fields; source changes and new segments update it below.
        op_patches: Dict[int, Dict[str, Any]] = {op_id: dict(fields) for op_id, fields in discard.detach_updates.items()}
        source_updates = source_op_updates(prepared.changes, operations)
        for key, fields in source_updates.items():
            op_patches.setdefault(key, {}).update(fields)
        group_patches = {group_id: {"supplier_id": supplier_id} for group_id, supplier_id in prepared.auxiliary}
        created_groups: List[Dict[str, Any]] = []
        created_attachments = []
        if any(source == "external" for source, _type_key, _supplier, _key in prepared.changes):
            by_id = {row["id"]: row for row in operations if row["status"] == "active"}
            candidates = {
                by_id[key]["seq"]: (type_key, supplier)
                for source, type_key, supplier, key in prepared.changes
                if _newly_outsourced(by_id[key], source, type_key)
            }
            if candidates:
                active = sorted(by_id.values(), key=lambda row: row["seq"])
                seq_to_id = {row["seq"]: row["id"] for row in active}
                segments = default_segments(
                    [row["seq"] for row in active],
                    candidates,
                    catalog_reader=lambda: default_catalog(*prepared.defaults),
                )
                for sequences, supplier_id, total_days in segments:
                    group_id = "WB-" + uuid4().hex
                    created_groups.append({
                        "group_id": group_id,
                        "part_no": part_no,
                        "start_seq": sequences[0],
                        "end_seq": sequences[-1],
                        "merge_mode": "merged",
                        "total_days": total_days,
                        "supplier_id": supplier_id,
                    })
                    member_ids = [seq_to_id[seq] for seq in sequences]
                    created_attachments.append((group_id, supplier_id, [(op_id, supplier_id) for op_id in member_ids]))
                    for op_id in member_ids:
                        op_patches.setdefault(op_id, {}).update(ext_group_id=group_id, supplier_id=supplier_id)
        changed = bool(prepared.affected or prepared.changes or prepared.auxiliary)
        return changed, discard, source_updates, op_patches, group_patches, created_groups, created_attachments

    def _apply_source_write(self, prepared, *, discard_plan, source_updates, created_groups, created_attachments,
                            changed):
        part_no = prepared.identity.entity_key
        discard_groups(self.conn, part_no, discard_plan)
        if prepared.auxiliary:
            group_repo = ExternalGroupRepository(self.conn)
            for group_id, supplier_id in prepared.auxiliary:
                group_repo.update(group_id, {"supplier_id": supplier_id})
        if source_updates:
            apply_source_updates(self.conn, source_updates)
        if created_groups:
            group_repo = ExternalGroupRepository(self.conn)
            for group_row in created_groups:
                group_repo.create(group_row)
            for group_id, supplier_id, members in created_attachments:
                attach_merged_group_members(self.conn, group_id, supplier_id, members)
        if changed:
            reset_part_confirmations_from(self.conn, part_no, "source")

    @staticmethod
    def _identities(identities):
        return {row["ref"]: WorkbenchEntityIdentity.from_row(row) for row in identities}

    def prepare_checked(self, action, payload, identity, scope: ProcessFactScope):
        """Own the actual change prepared from this command's current facts."""
        return self.admit(self._prepare(action, payload, identity, scope, include_preview_details=False), payload)

    @staticmethod
    def admit(prepared, payload):
        """``prepared`` once its command may write it: a route must be confirmable, and a route or source
        confirmation must name exactly the groups it discards."""
        if prepared.action == "route_confirm" and not prepared.changes.can_confirm:
            raise WorkbenchCommandRejected("route_invalid", "路线预检未通过，请核对完整诊断后重新确认。", 422)
        if prepared.action in ("route_confirm", "source_confirm"):
            require_discarded(payload["discard_group_refs"], prepared.affected)
        return prepared

    def prepare_review(self, action, payload, identity, scope: ProcessFactScope):
        """The review projects the same domain change applied on confirmation, from the facts of part ``identity``
        its stage reads in ``scope``: a route the part's template among the route facts, which read the outsourcing
        catalogs only for a route or a stored choice that needs them, and that part's workflow alone; any other stage
        the judged facts. A route is planned in full whether or not it can be confirmed, so its preview shows every
        diagnostic."""
        return self._prepare(action, payload, identity, scope, include_preview_details=True)

    def _prepare(self, action, payload, identity, scope: ProcessFactScope, *, include_preview_details: bool):
        stage = action[:-len("_confirm")]
        if stage == "route":
            route_facts = scope.route_facts()
            part = scope.part_row()
            operations, groups = route_facts.template(identity.entity_key)
            plan = plan_route(ProcessRoutePreviewService(facts=route_facts),
                              payload["route"], part=part, operations=operations,
                              groups=groups)
            return PreparedProcessChange(
                action, identity, operations, project_part_workflow(part), plan, plan.affected_groups, None, None)
        raw = scope.raw_facts()
        operations, groups = raw.operations, raw.groups
        workflows = scope.workflows()
        workflow = workflows.parts[identity.entity_key].workflow
        previous = "route" if stage in ("source", "groups") else "source"
        if workflow[previous]["state"] != "confirmed":
            raise WorkbenchCommandRejected("stage_not_ready", _PREVIOUS_STAGE_PENDING[previous])
        defaults = None
        affected_issues = None
        confirm_catalog = None
        if stage == "hours":
            changes = prepare_hours(payload, operations, groups, workflow=workflows)
            affected, auxiliary = [], None
            if not include_preview_details:
                op_types_by_id = {
                    row["op_type_id"]: row for row in scope.op_type_catalog().references["OpTypes"]
                }
                has_suppliers = any(
                    row["status"] == "active" and row["supplier_id"] is not None for row in operations
                ) or any(
                    row["supplier_id"] is not None for row in groups
                )
                if has_suppliers:
                    outsourcing_refs = scope.outsourcing_catalog().references
                    suppliers = outsourcing_refs["Suppliers"]
                    capabilities = outsourcing_refs["WorkbenchSupplierOpTypes"]
                    profiles = outsourcing_refs["WorkbenchSupplierProfiles"]
                else:
                    suppliers, capabilities, profiles = [], [], []
                confirm_catalog = (operations, groups, op_types_by_id, suppliers, capabilities, profiles)
        else:
            op_types, outsourcing = scope.op_type_catalog(), scope.outsourcing_catalog()
            references = {**op_types.references, **outsourcing.references}
            identities = self._identities(op_types.identities + outsourcing.identities)
            catalog = source_catalog(references)
            if not include_preview_details:
                confirm_catalog = (
                    operations,
                    groups,
                    catalog[0],
                    outsourcing.references["Suppliers"],
                    outsourcing.references["WorkbenchSupplierOpTypes"],
                    outsourcing.references["WorkbenchSupplierProfiles"],
                )
            if stage == "groups":
                changes, affected = prepare_groups(payload, operations, groups, identities, catalog=catalog)
                names = {key: row["name"] for key, row in catalog[1].items()}
                by_group = active_group_members(operations)
                auxiliary = group_changes(changes, affected, names=names, by_group=by_group)
                defaults = by_group
            else:
                changes = prepare_source(payload, operations, identities, catalog=catalog)
                affected, auxiliary, affected_issues = source_group_changes(
                    changes, operations, groups, include_issues=include_preview_details
                )
                _types, suppliers, capabilities = catalog
                if include_preview_details and affected:
                    supplier_refs = {row["entity_key"]: row["ref"] for row in outsourcing.identities}
                    affected = join_group_suppliers(affected, suppliers, supplier_refs)
                defaults = (suppliers, capabilities, references["WorkbenchOpTypePolicies"])
        return PreparedProcessChange(
            action, identity, operations, workflow, changes, affected, auxiliary, defaults,
            affected_issues if include_preview_details else None, confirm_catalog,
        )

    def apply_prepared(self, prepared, *, confirmed_at):
        """Apply the held change directly inside the command's write lock; ``confirmed_at`` is the command's one
        confirmation stamp. A stage already confirmed that writes nothing is unchanged; one still pending is
        confirmed even when nothing changed."""
        if not self.conn.in_transaction:
            raise RuntimeError("工艺动作必须在外层BEGIN IMMEDIATE命令事务内执行。")
        identity, operations, workflow = prepared.identity, prepared.operations, prepared.workflow
        part_no = identity.entity_key
        stage = prepared.action[:-len("_confirm")]
        if stage == "route":
            changed = apply_route_plan(self.conn, part_no, prepared.changes, part_fields={})
            result = "unchanged" if not changed and workflow["route"]["state"] == "confirmed" else "committed"
            if result != "unchanged":
                confirm_route_plan(self.conn, part_no, prepared.changes, confirmed_at=confirmed_at)
            return WorkbenchCommandOutcome(result, {"entity_ref": identity.ref, "business_code": part_no, "stage": stage})
        if stage == "groups":
            plan = plan_groups_write(
                part_no, prepared.changes, prepared.affected, operations,
                changes=prepared.auxiliary, by_group=prepared.defaults,
            )
            if plan is None:
                return WorkbenchCommandOutcome("unchanged", {
                    "entity_ref": identity.ref, "business_code": part_no, "stage": "groups"})
            reconfirm_source = plan.source_reset and workflow["source"]["state"] == "confirmed"
            if reconfirm_source:
                final_ops, final_groups, op_types, suppliers, capabilities, profiles = _planned_confirmation_state(
                    prepared.confirm_catalog,
                    op_patches=plan.op_patches, group_patches=plan.group_patches,
                    deleted_group_ids=plan.discarded_ids, created_groups=plan.created_groups,
                )
                validate_stage_plan(
                    "source", ops=final_ops, groups=final_groups, op_types=op_types,
                    suppliers=suppliers, capabilities=capabilities, profiles=profiles,
                )
            apply_groups_plan(self.conn, part_no, plan)
            if reconfirm_source:
                stamp_stage_confirmation(self.conn, part_no, "source", confirmed_at=confirmed_at)
            return WorkbenchCommandOutcome("committed", {
                "entity_ref": identity.ref, "business_code": part_no, "stage": "groups"})
        if stage == "source":
            (
                changed,
                discard,
                source_updates,
                op_patches,
                group_patches,
                created_groups,
                created_attachments,
            ) = self._plan_source_write(prepared)
            result = "unchanged" if not changed and workflow["source"]["state"] == "confirmed" else "committed"
            if result != "unchanged":
                final_ops, final_groups, op_types, suppliers, capabilities, profiles = _planned_confirmation_state(
                    prepared.confirm_catalog,
                    op_patches=op_patches, group_patches=group_patches,
                    deleted_group_ids=discard.groups_by_id, created_groups=created_groups,
                )
                validate_stage_plan(
                    "source", ops=final_ops, groups=final_groups, op_types=op_types,
                    suppliers=suppliers, capabilities=capabilities, profiles=profiles,
                )
            self._apply_source_write(
                prepared, discard_plan=discard, source_updates=source_updates, created_groups=created_groups,
                created_attachments=created_attachments, changed=changed,
            )
            if result != "unchanged":
                stamp_stage_confirmation(self.conn, part_no, "source", confirmed_at=confirmed_at)
            return WorkbenchCommandOutcome(result, {"entity_ref": identity.ref, "business_code": part_no, "stage": stage})
        updates, group_updates = prepared.changes
        op_changes = hours_op_changes(updates)
        op_patches = dict(op_changes)
        group_patches = {group["group_id"]: {"total_days": days} for group, days in group_updates}
        changed = bool(op_patches or group_patches)
        result = "unchanged" if not changed and workflow["hours"]["state"] == "confirmed" else "committed"
        if result != "unchanged":
            final_ops, final_groups, op_types, suppliers, capabilities, profiles = _planned_confirmation_state(
                prepared.confirm_catalog,
                op_patches=op_patches, group_patches=group_patches,
                deleted_group_ids=(), created_groups=(),
            )
            validate_stage_plan(
                "hours", ops=final_ops, groups=final_groups, op_types=op_types,
                suppliers=suppliers, capabilities=capabilities, profiles=profiles,
            )
        apply_prepared_hours(self.conn, prepared.changes, op_changes=op_changes)
        if result != "unchanged":
            stamp_stage_confirmation(self.conn, part_no, "hours", confirmed_at=confirmed_at)
        return WorkbenchCommandOutcome(result, {"entity_ref": identity.ref, "business_code": part_no, "stage": stage})
