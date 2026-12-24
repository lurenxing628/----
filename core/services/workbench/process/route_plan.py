"""One route change against a part's checked template, planned the same way for every route entry.

The form's preview and save and the route file's preview and save all plan a route with ``plan_route`` inside their
own read or write transaction, so a write plans again under its write lock and checks its ticket against what it is
about to write. A plan decides once, by sequence, what the route does to each stored operation (``_decide``): inserts
it, removes it, restores it, rebinds it to another registered op type, corrects its text alone or keeps it. Its
changes against the active operations, the external groups it discards, the operations its default segments group and
the rows it writes are all read off those decisions: a text correction keeps the operation's binding, its group, its
hours and its stamps, while an insertion, a removal or a rebinding inside a group's span discards that group. A plan
that cannot be confirmed discards none, and decides so before it plans each operation, so every operation it retains
shows the cycle of the group it actually keeps. Each operation shows the choice it still waits for
(``SupplierAvailability.pending``) once its choices are final.
``apply_route_plan`` writes it, and only then are group ids assigned; the command then settles workflow stamps via
``settle_part_workflows``. When a part's stored, parsed route is repeated verbatim (or matched in bulk without new text),
``plan_route`` reads its active stored operations directly via ``preview_stored`` without re-tokenizing compact text,
retaining already-bound operations and binding previously unbound operations in place (``bind_unbound``).
"""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, FrozenSet, Iterable, List, Optional, Tuple, cast

from core.models.duration import us_to_days, us_to_hours
from core.models.workbench_process_route import ProcessRoutePreviewInput, route_diagnostic
from core.services.workbench.facts.table_cells import number_text
from data.repositories.part_operation_repo import PartOperationRepository
from data.repositories.part_repo import PartRepository

from .group_defaults import apply_default_segments, default_segments, discard_groups
from .projection import project_external_days, source_issue_rows
from .route_facts import ProcessRouteFacts
from .route_preview import ProcessRoutePreviewService

if TYPE_CHECKING:
    from .scope import ProcessFactScope

Row = Dict[str, Any]
Step = Tuple[int, str, Row]
Difference = Tuple[int, str, Optional[str], Optional[Row]]
#: ``(sequence, action, stored, routed)``: what a route does at one sequence (``_decide``).
Decision = Tuple[int, str, Optional[Row], Optional[Row]]

#: The decisions that keep a stored active operation's existing binding/group untouched.
_KEEPS = ("rename_text", "retain", "bind_unbound")
#: The change each decision on a stored active operation makes against the active operations.
_CHANGES = {"replace": "changed", "bind_unbound": "changed", "rename_text": "text_corrected", "retain": "retained"}


@dataclass(frozen=True)
class RoutePlan:
    """A route planned against a part's template, in the snapshot of ``facts``.

    ``preview`` is the parsed route whose operations carry their planned choices and issues, and whose diagnostics
    report the route's own problems and then each operation's issues; every preview shows it. ``part`` is the stored
    part row, ``None`` for a part the route file creates; ``stored`` its operations, active and deleted, by sequence;
    ``groups`` its external groups. ``differences`` are ``(sequence, change, before, operation)``, ordered by sequence:
    one for each operation of the route, in route order, and one for each active operation it removes. ``change`` is
    ``added``, ``removed``, ``retained``, ``text_corrected`` or ``changed``, ``before`` the name of the active operation
    at that sequence and ``operation`` the route's operation, ``None`` for a removal; a route that repeats a sequence,
    which cannot be confirmed, thus shows every operation it names. ``steps`` are the operation rows the plan writes as
    ``(sequence, action, values)``: ``insert`` and ``replace`` write the choices in ``values``, ``restore`` revives or
    renames a stored row keeping its choices, ``remove`` deletes one, ``bind_unbound`` fills in the four op-type/source
    fields of an unbound active row without touching external groups. ``affected_groups`` are the groups the plan
    discards, none when it cannot be confirmed, and ``default_segments`` the merged segments it then creates.
    ``outsourcing_reads`` maps sequence to ``op_type_id`` for each operation whose plan read the outsourcing catalog
    (``insert``, ``replace``, or ``bind_unbound`` resolved as outsourced), so ``route_references`` binds those
    supplier catalog rows; ``policy_reads`` holds only the ``op_type_id``s of ``insert``/``replace`` outsourced
    candidates that actually feed ``default_segments``, so ``bind_unbound`` never binds ``WorkbenchOpTypePolicies``."""

    facts: ProcessRouteFacts = field(compare=False, repr=False)
    preview: Row
    part: Optional[Row]
    stored: Dict[int, Row]
    groups: List[Row]
    differences: Tuple[Difference, ...]
    steps: Tuple[Step, ...]
    outsourcing_reads: Dict[int, Any]
    policy_reads: FrozenSet[Any]
    affected_groups: Tuple[Row, ...]
    default_segments: Tuple[Tuple[Tuple[int, ...], str, Any], ...]
    structural_changed: bool
    binds_unbound: bool
    rewrite_synonymous_raw: bool

    @property
    def can_confirm(self) -> bool:
        return self.preview["can_confirm_route"]

    @property
    def synonymous(self) -> bool:
        """The route names the part's active operations exactly as stored and the part's route is already parsed:
        it has no structural/text changes, so it is at most another spelling (possibly binding unbound op types)."""
        return self.part is not None and self.part["route_parsed"] == "yes" and not self.structural_changed

    @property
    def route_fields(self) -> Row:
        """The part's route columns the plan writes: its text and parsed flag, when rewriting is enabled and either differs."""
        if self.synonymous and not self.rewrite_synonymous_raw:
            return {}
        if self.part is None or (self.part["route_raw"], self.part["route_parsed"]) == (
            self.preview["route_raw"],
            "yes",
        ):
            return {}
        return {"route_raw": self.preview["route_raw"], "route_parsed": "yes"}

    @property
    def binding(self) -> Row:
        """The plan's reading of the route against the dictionaries: each operation's interpretation and the
        diagnostics. A ticket binds it with the rows the plan read, so it covers what the plan decided as well as what
        it read; registering an op type named like an operation the route did not recognize changes both."""
        return {"operations": self.preview["operations"], "diagnostics": self.preview["diagnostics"]}


def plan_route(
    parser: ProcessRoutePreviewService,
    request: Optional[ProcessRoutePreviewInput],
    *,
    part: Optional[Row],
    operations: List[Row],
    groups: List[Row],
    rewrite_synonymous_raw: bool = True,
) -> RoutePlan:
    """The plan of the route ``request`` that ``parser`` reads, against ``part``'s checked template: its
    ``operations``, active and deleted, and its external ``groups``. A part the route file creates has neither, and
    ``part`` is ``None``. Callers with a verified already-parsed part and non-empty active operations pass ``request=None``
    (or a text request repeating ``part["route_raw"]``) to read stored active ``(seq, op_type_name)`` rows directly
    without re-tokenizing compact text."""
    facts = parser.facts
    active_stored = [(row["seq"], row["op_type_name"]) for row in operations if row["status"] == "active"]
    if request is None:
        preview = parser.preview_stored(cast(Row, part)["route_raw"], active_stored)
    elif (
        part is not None
        and part["route_parsed"] == "yes"
        and active_stored
        and request["mode"] == "text"
        and request["route_raw"] == part["route_raw"]
    ):
        preview = parser.preview_stored(part["route_raw"], active_stored)
    else:
        preview = parser.preview_normalized(request)
    routed = preview["operations"]
    stored = {row["seq"]: row for row in operations}
    sequences = [row["sequence"] for row in routed]
    decisions = _decide(routed, stored, facts.op_type_refs)
    confirmable = preview["can_confirm_route"]
    # 实际解除集在逐道规划之前定下：保存不了的路线一个段都不解除，保留的序照原段周期显示。
    discarded = _discarded_groups(groups, operations, decisions) if confirmable else []
    steps = _plan_operations(parser, decisions, {group["group_id"] for group in discarded}, confirmable)
    _report_operation_issues(routed, preview["diagnostics"])
    preview["counts"] = _counts(routed)
    structural_changed = False
    binds_unbound = False
    segment_candidates: Dict[int, Tuple[Any, Any]] = {}
    outsourcing_reads: Dict[int, Any] = {}
    for seq, action, values in steps:
        if action == "bind_unbound":
            binds_unbound = True
            if values["source"] == "external":
                outsourcing_reads[seq] = values["op_type_id"]
        else:
            structural_changed = True
            if action in ("insert", "replace") and values["source"] == "external":
                op_type_id = values["op_type_id"]
                segment_candidates[seq] = (op_type_id, values["supplier_id"])
                outsourcing_reads[seq] = op_type_id
    segments = (
        default_segments(sequences, segment_candidates, catalog_reader=lambda: facts.default_catalog)
        if confirmable
        else ()
    )
    _explain_segments(routed, segments)
    policy_reads = frozenset(op_type_id for op_type_id, _supplier_id in segment_candidates.values())
    return RoutePlan(
        facts,
        preview,
        part,
        stored,
        groups,
        _differences(decisions),
        tuple(steps),
        outsourcing_reads,
        policy_reads,
        tuple(discarded),
        segments,
        structural_changed=structural_changed,
        binds_unbound=binds_unbound,
        rewrite_synonymous_raw=rewrite_synonymous_raw,
    )


def _counts(routed) -> Row:
    """How many operations ``routed`` names, and how many of them name a registered op type."""
    recognized = sum(row["op_type_ref"] is not None for row in routed)
    return {"operations": len(routed), "recognized": recognized, "unknown": len(routed) - recognized}


def _action(row, old, op_type_refs) -> str:
    """What the route's operation ``row`` does to ``old``, the stored operation at its sequence (``None`` for none):
    a different name naming another registered op type rebinds it; an active unbound operation whose exact name is now
    registered binds in place (``bind_unbound``); any other different name corrects its text alone, keeping its op type."""
    if old is None:
        return "insert"
    old_ref = None if old["op_type_id"] is None else op_type_refs[old["op_type_id"]]
    if old["op_type_name"] != row["op_type_name"] and row["op_type_ref"] is not None and row["op_type_ref"] != old_ref:
        return "replace"
    if old["status"] != "active":
        return "restore"
    if old["op_type_name"] == row["op_type_name"]:
        if old["op_type_id"] is None and row["op_type_ref"] is not None:
            return "bind_unbound"
        return "retain"
    return "rename_text"


def _decide(routed, stored, op_type_refs) -> Tuple[Decision, ...]:
    """The one decision of each of the route's ``routed`` operations against the ``stored`` operations, active and
    deleted, by sequence (``_action``), in route order, then the removal of each active operation at none of its
    sequences. A route that repeats a sequence, which cannot be confirmed, decides each operation it names there."""
    named = {row["sequence"] for row in routed}
    decisions: List[Decision] = [
        (row["sequence"], _action(row, stored.get(row["sequence"]), op_type_refs), stored.get(row["sequence"]), row)
        for row in routed
    ]
    decisions.extend(
        (seq, "remove", old, None) for seq, old in stored.items() if old["status"] == "active" and seq not in named
    )
    return tuple(decisions)


def _differences(decisions) -> Tuple[Difference, ...]:
    """The changes ``decisions`` make against the active operations, ordered by sequence: an operation at a sequence
    no active operation holds is added, a rebound active one changed, a text-corrected one text_corrected, a kept one
    retained, and a removed one removed."""
    differences: List[Difference] = []
    for seq, action, old, row in decisions:
        if action == "remove":
            differences.append((seq, "removed", old["op_type_name"], None))
        elif old is None or old["status"] != "active":
            differences.append((seq, "added", None, row))
        else:
            differences.append((seq, _CHANGES[action], old["op_type_name"], row))
    return tuple(sorted(differences, key=lambda difference: difference[0]))


def _report_operation_issues(routed, diagnostics):
    """Once every operation's choices are final, report each one's issues among the route's ``diagnostics`` as
    warnings, then give each operation the route's errors at its sequence."""
    errors = defaultdict(list)
    for diagnostic in diagnostics:
        if diagnostic["severity"] == "error" and "sequence" in diagnostic:
            errors[diagnostic["sequence"]].append({"code": diagnostic["code"], "message": diagnostic["message"]})
    for row in routed:
        diagnostics.extend(
            route_diagnostic(issue["code"], issue["message"], severity="warning", sequence=row["sequence"])
            for issue in row["issues"]
        )
        row["issues"].extend(errors[row["sequence"]])


def _discarded_groups(groups, operations, decisions):
    """The groups the ``decisions`` of a confirmable plan dissolve: those an operation, active or deleted, at a
    sequence they change (any decision but a text correction, a retention, or an in-place bind) belongs to, and those
    whose span holds such a sequence."""
    if not groups:
        return []
    changes = {seq for seq, action, _old, _row in decisions if action not in _KEEPS}
    if not changes:
        return []
    changed = sorted(changes)
    linked = {row["ext_group_id"] for row in operations if row["seq"] in changes and row["ext_group_id"] is not None}
    discarded = []
    for group in groups:
        index = bisect_left(changed, group["start_seq"])
        if group["group_id"] in linked or (index < len(changed) and changed[index] <= group["end_seq"]):
            discarded.append(group)
    return discarded


def _explain_segments(operations, segments):
    """Tell each operation a default segment groups the cycle it will be scheduled by."""
    merged = {seq: (sequences, total_us) for sequences, _supplier, total_us in segments for seq in sequences}
    if not merged:
        return
    for row in operations:
        if row["sequence"] in merged:
            sequences, total_us = merged[row["sequence"]]
            row["basis"] += (
                "保存后将归入合并外协组 "
                + str(sequences[0])
                + " 至 "
                + str(sequences[-1])
                + "，按统一周期 "
                + number_text(us_to_days(total_us))
                + " 天计算一次。"
            )


def _plan_operations(parser: ProcessRoutePreviewService, decisions, discarded, confirmable) -> List[Step]:
    """The step that writes each of ``decisions``, whose operations take their planned choices: an inserted or rebound
    operation the route's suggestion, with its supplier (``ProcessRoutePreviewService.suggest_supplier``), and any
    other its stored choices (``_retain``); each then shows the choice it still waits for. A rebinding tells what
    saving it changes, or, for a route that cannot be ``confirmable``, that this route changes nothing yet."""
    facts = parser.facts
    steps: List[Step] = []
    for seq, action, old, row in decisions:
        if row is None:
            steps.append((seq, "remove", {}))
            continue
        if action in ("insert", "replace", "bind_unbound"):
            parser.suggest_supplier(row)
            if action == "replace":
                _rebind(row, old, confirmable)
            elif action == "bind_unbound":
                _bind_unbound(row, confirmable)
            values = _suggested(row, facts)
            steps.append((seq, action, values))
            row["pending"] = facts.availability.pending(values)
            continue
        _retain(row, old, facts, discarded)
        if action != "retain":
            steps.append((seq, action, {"op_type_name": row["op_type_name"]}))
    return steps


def _suggested(row, facts) -> Row:
    """The columns an inserted or rebound operation takes from the route's suggestion; only a suggested supplier,
    which only an outsourced op type has, is looked up in the outsourcing catalogs, and its default cycle is the
    operation's own (``ProcessRoutePreviewService.suggest_supplier`` shows the same value)."""
    supplier_id = None if row["supplier_ref"] is None else facts.outsourcing.supplier_keys[row["supplier_ref"]]
    return {
        "op_type_name": row["op_type_name"],
        "source": row["source_suggestion"],
        "op_type_id": None if row["op_type_ref"] is None else facts.op_type_keys[row["op_type_ref"]],
        "supplier_id": supplier_id,
        "ext_us": None if supplier_id is None else facts.outsourcing.suppliers[supplier_id]["default_ext_us"],
    }


def _bind_unbound(row, confirmable):
    if confirmable:
        message = "已自动匹配已登记同名工种，保存后将补齐工种、归属及可用默认外协信息。"
    else:
        message = (
            "已匹配到已登记同名工种；路线还有错误，本次不会补绑。改好保存后，才会补齐工种、归属及可用默认外协信息。"
        )
    row["basis"] = message + row["basis"]


def _rebind(row, old, confirmable):
    cleared = [
        label + " " + str(us_to_hours(old[column])) + " 小时"
        for column, label in (("setup_us", "换型工时"), ("unit_us", "单件工时"))
        if old[column] is not None
    ]
    was_unbound = old["op_type_id"] is None
    if confirmable:
        message = (
            "原工序未关联工种，本次改为已登记工种，将采用本行的工种、归属、供应商和周期，保存后按新工种判定归属与工时。"
            if was_unbound
            else "名称已改为另一已登记工种，将采用本行的工种、归属、供应商和周期，保存后按新工种重新判定归属与工时。"
        )
        if cleared:
            message += "将清除原" + "、".join(cleared) + "，避免沿用其他工种的定额。"
        if old["ext_us"] is not None:
            message += "原外协周期 " + str(us_to_days(old["ext_us"])) + " 天将改为本行显示的周期，未填写表示需要补齐。"
    else:
        # 保存不了的路线本次什么都不改：只说改好保存后才会换绑。
        message = (
            "原工序未关联工种，本次改为已登记工种；路线还有错误，本次不会换绑。改好保存后，才会采用本行的工种、归属、供应商和周期"
            if was_unbound
            else "名称已改为另一已登记工种；路线还有错误，本次不会换绑。改好保存后，才会采用本行的工种、归属、供应商和周期"
        )
        if cleared:
            message += "，并清除原" + "、".join(cleared)
        if old["ext_us"] is not None:
            message += "，原外协周期 " + str(us_to_days(old["ext_us"])) + " 天改为本行显示的周期"
        message += "。"
    row["basis"] = message + row["basis"]
    row["issues"].append({"code": "route_operation_rebound", "message": message})


def _retain(row, old, facts, discarded):
    """A text correction, a restoration or a repeated confirmation keeps the stored operation's deliberate choices in
    place of the route's suggestion and its issues, and shows the source diagnosis of those choices with the group it
    keeps (``ProcessRouteFacts.source_issues``, as the detail shows them), the choice it still waits for, and the cycle
    it will be scheduled by, with that cycle's issues: its merged group's, unless the plan discards that group. The
    stored op type is named among every op type: its foreign key keeps the row."""
    supplier_ref, supplier = facts.supplier(old["supplier_id"])
    group_id = old["ext_group_id"]
    kept = None if group_id is None or group_id in discarded else facts.groups_by_id[group_id]
    row.update(
        op_type_ref=None if old["op_type_id"] is None else facts.op_type_refs[old["op_type_id"]],
        source_suggestion=old["source"],
        supplier_ref=supplier_ref,
        supplier_label=None if supplier is None else supplier["name"],
        issues=source_issue_rows(facts.source_issues(old, kept)),
        pending=facts.availability.pending(old),
    )
    type_name = "未选择" if old["op_type_id"] is None else facts.op_type_rows[old["op_type_id"]]["name"]
    row["basis"] = "保留原工序已选的实际工种“" + type_name + "”、归属、供应商和工时；本次没有重新套用默认值。"
    group = None if kept is None else facts.group_projection(group_id)
    days, source = project_external_days(old, old["source"], group, row["issues"])
    if source == "group":
        # project_external_days 只在 group 非空时返回 group 周期。
        merged = cast(Row, group)
        row["external_days"] = merged["total_days"]
        row["basis"] += (
            "按合并外协组 "
            + str(merged["start_sequence"])
            + " 至 "
            + str(merged["end_sequence"])
            + " 的统一周期计算一次；原逐序周期不参与排产。"
        )
    else:
        row["external_days"] = days
        if group_id in discarded:
            row["basis"] += "本次会解除原合并外协组，保存后按本序周期计算，请核对显示值。"


def apply_route_plan(conn, part_no, plan: RoutePlan, *, part_fields: Row) -> bool:
    """Write ``plan`` in the caller's transaction, with the part's other changed ``part_fields`` in the same part
    update: discard its affected groups, write its operation rows, then create its default segments, which only now
    get group ids. Workflow stamps are settled afterwards by the caller via ``settle_part_workflows``. Returns whether
    any fact column was written."""
    discard_groups(conn, part_no, plan.affected_groups, plan.stored.values())
    repo = PartOperationRepository(conn)
    ids = {}
    for seq, action, values in plan.steps:
        if action == "insert":
            ids[seq] = repo.insert_route_operation(part_no=part_no, seq=seq, **values)
            continue
        stored = plan.stored[seq]
        if action == "replace":
            repo.update_fields_by_id(stored["id"], {**values, "status": "active", "setup_us": None, "unit_us": None})
            ids[seq] = stored["id"]
        elif action == "bind_unbound":
            repo.update_fields_by_id(
                stored["id"],
                {
                    "op_type_id": values["op_type_id"],
                    "source": values["source"],
                    "supplier_id": values["supplier_id"],
                    "ext_us": values["ext_us"],
                },
            )
        elif action == "restore":
            repo.restore_with_op_type_name(stored["id"], values["op_type_name"])
        elif action == "rename_text":
            repo.update_fields_by_id(stored["id"], {"op_type_name": values["op_type_name"]})
        else:
            repo.mark_deleted_by_id(stored["id"])
    fields = {**part_fields, **plan.route_fields}
    if fields:
        PartRepository(conn).update(part_no, fields)
    apply_default_segments(conn, part_no, plan.default_segments, ids)
    return bool(plan.steps or fields)


def project_affected_groups(plan: RoutePlan) -> List[Row]:
    """The groups ``plan`` discards, projected with their active members."""
    return [plan.facts.group_projection(group["group_id"]) for group in plan.affected_groups]


def route_review(part_ref, plan: RoutePlan) -> Row:
    """The form's route preview of ``plan``: the parsed route with its planned choices, its changes against the
    active operations, the template it replaces and the groups it discards."""
    preview = plan.preview
    changes: Dict[str, List[int]] = {
        "added": [],
        "removed": [],
        "retained": [],
        "text_corrected": [],
        "same_sequence_changed": [],
    }
    for seq, change, _before, _operation in plan.differences:
        changes["same_sequence_changed" if change == "changed" else change].append(seq)
    active = sum(row["status"] == "active" for row in plan.stored.values())
    return {
        **preview,
        "part_ref": part_ref,
        "baseline": {
            "operation_count": active,
            "external_group_count": len(plan.groups),
            "has_published_template": bool(active),
        },
        "changes": changes,
        "write_context": None,
        "affected_groups": project_affected_groups(plan),
    }


def route_ticket(scope: ProcessFactScope, plan: RoutePlan, route_input) -> Row:
    """What a form route ticket binds, built the same way when the preview issues it and when the confirmation,
    having planned again under its write lock, checks it: the part's closure with the dictionary rows the plan read
    (``route_references``), the plan's own reading of the route (``RoutePlan.binding``) and the route input."""
    return {
        "state": scope.state_fingerprint(shared_dictionaries=route_references(plan.facts, (plan,))),
        "plan": plan.binding,
        "input": route_input,
    }


def route_references(facts: ProcessRouteFacts, plans: Iterable[RoutePlan]) -> Row:
    """The dictionary rows and active identities ``plans`` read, which their ticket binds.

    Every op type a planned operation names binds in full. Every outsourced operation whose supplier suggestion read
    the outsourcing catalog (``insert``, ``replace``, or ``bind_unbound`` resolved as outsourced) binds its capable
    suppliers' capabilities, active capable suppliers' rows and profiles, and inactive capable suppliers' status (plus
    name when displayed). Only operations that actually enter ``default_segments`` (``policy_reads``, i.e. ``insert``
    or ``replace`` outsourced candidates) bind ``WorkbenchOpTypePolicies``. Any other supplier a plan displays, on a
    retained operation or a discarded group, binds only its name. Plans of internal work alone, displaying no
    supplier, read no outsourcing catalog, so none binds."""
    op_types, outsourced, policies, displayed = set(), set(), set(), set()
    for plan in plans:
        outsourcing_reads = plan.outsourcing_reads
        outsourced.update(outsourcing_reads.values())
        policies.update(plan.policy_reads)
        displayed.update(group["supplier_id"] for group in plan.affected_groups if group["supplier_id"] is not None)
        for row in plan.preview["operations"]:
            if row["op_type_ref"] is not None:
                op_types.add(facts.op_type_keys[row["op_type_ref"]])
            if row["sequence"] not in outsourcing_reads and row["supplier_ref"] is not None:
                displayed.add(facts.outsourcing.supplier_keys[row["supplier_ref"]])
    bound = {
        "OpTypes": _bound_rows(facts.op_types, "op_type_id", op_types),
        "WorkbenchOpTypePolicies": [],
        "Suppliers": [],
        "WorkbenchSupplierProfiles": [],
        "WorkbenchSupplierOpTypes": [],
    }
    identities = [{"ref": facts.op_type_refs[key], "kind": "op_type", "entity_key": key} for key in op_types]
    if outsourced or displayed:
        outsourcing = facts.outsourcing
        references = outsourcing.references
        capabilities = (
            sorted(
                (row for row in references["WorkbenchSupplierOpTypes"] if row["op_type_id"] in outsourced),
                key=lambda row: (row["supplier_id"], row["op_type_id"]),
            )
            if outsourced
            else []
        )
        capable = {row["supplier_id"] for row in capabilities}
        supplier_rows = _bound_rows(references["Suppliers"], "supplier_id", capable | displayed)
        active_capable = {
            row["supplier_id"] for row in supplier_rows if row["supplier_id"] in capable and row["status"] == "active"
        }
        bound_suppliers = []
        for row in supplier_rows:
            supplier_id = row["supplier_id"]
            if supplier_id in active_capable:
                bound_suppliers.append(row)
            elif supplier_id in capable:
                entry = {"supplier_id": supplier_id, "status": row["status"]}
                if supplier_id in displayed:
                    entry["name"] = row["name"]
                bound_suppliers.append(entry)
            else:
                bound_suppliers.append({"supplier_id": supplier_id, "name": row["name"]})
        bound.update(
            {
                "WorkbenchOpTypePolicies": _bound_rows(references["WorkbenchOpTypePolicies"], "op_type_id", policies),
                "Suppliers": bound_suppliers,
                "WorkbenchSupplierProfiles": _bound_rows(
                    references["WorkbenchSupplierProfiles"], "supplier_id", active_capable
                ),
                "WorkbenchSupplierOpTypes": capabilities,
            }
        )
        identities.extend(
            {"ref": outsourcing.supplier_refs[key], "kind": "supplier", "entity_key": key}
            for key in active_capable | displayed
        )
    bound["identities"] = sorted(identities, key=lambda item: item["ref"])
    return bound


def _bound_rows(rows, column, keys) -> List[Row]:
    """``rows`` whose ``column`` is one of ``keys``, ordered by it; no scan at all for no keys."""
    if not keys:
        return []
    return sorted((row for row in rows if row[column] in keys), key=lambda row: row[column])
