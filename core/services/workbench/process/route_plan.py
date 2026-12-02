"""One route change against a part's checked template, planned the same way for every route entry.

The form's preview and confirmation and the route file's preview and confirmation all plan a route with
``plan_route`` inside their own read or write transaction, so a confirmation plans again under its write lock and
checks its ticket against what it is about to write. A plan diffs the parsed route against the stored operations by
sequence and name; keeps each stored operation's deliberate choices unless the route rebinds it to another registered
op type; and decides which external groups the change discards and which merged outsourcing segments the defaults then
create (``group_defaults.default_segments``), telling each operation such a segment groups the cycle it will be
scheduled by. ``apply_route_plan`` writes it, and only then are group ids assigned; ``confirm_route_plan`` then
confirms the route it wrote without reading it back.
"""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Tuple, cast

from core.models.workbench_process_route import route_diagnostic
from core.services.process.template_source import SOURCE_MESSAGES
from core.services.process.workflow_state import reset_part_confirmations_from
from core.services.workbench.facts.table_cells import number_text
from data.repositories.part_operation_repo import PartOperationRepository
from data.repositories.part_repo import PartRepository

from .group_defaults import apply_default_segments, default_segments, discard_groups, plan_group_discard
from .projection import project_external_days
from .route_facts import ProcessRouteFacts
from .route_preview import UNKNOWN_OP_TYPE_MESSAGE, ProcessRoutePreviewService

if TYPE_CHECKING:
    from .scope import ProcessFactScope

Row = Dict[str, Any]
Step = Tuple[int, str, Row]
Difference = Tuple[int, str, Optional[str], Optional[Row]]


@dataclass(frozen=True)
class RoutePlan:
    """A route planned against a part's template, in the snapshot of ``facts``.

    ``preview`` is the parsed route whose operations carry their planned choices and issues, and whose diagnostics
    report the route's own problems and then each operation's issues; every preview shows it. ``part`` is the stored
    part row, ``None`` for a part the route file creates; ``stored`` its operations, active and deleted, by sequence;
    ``groups`` its external groups. ``differences`` are ``(sequence, change, before, operation)``, ordered by sequence:
    one for each operation of the route, in route order, and one for each active operation it removes. ``change`` is
    ``added``, ``removed``, ``retained`` or ``changed``, ``before`` the name of the active operation at that sequence
    and ``operation`` the route's operation, ``None`` for a removal; a route that repeats a sequence, which cannot be
    confirmed, thus shows every operation it names. ``steps`` are the operation rows the plan writes as
    ``(sequence, action, values)``: ``insert`` and ``replace`` write the choices in ``values``, ``restore`` revives or
    renames a stored row keeping its choices, ``remove`` deletes one. ``affected_groups`` are the groups a confirmable
    plan discards and ``default_segments`` the merged segments it then creates. ``outsourcing_candidates`` are the
    (op type, supplier) of each operation the plan inserts or rebinds as outsourced, by sequence."""

    facts: ProcessRouteFacts = field(compare=False, repr=False)
    preview: Row
    part: Optional[Row]
    stored: Dict[int, Row]
    groups: List[Row]
    differences: Tuple[Difference, ...]
    steps: Tuple[Step, ...]
    outsourcing_candidates: Dict[int, Tuple[Any, Any]]
    affected_groups: Tuple[Row, ...]
    default_segments: Tuple[Tuple[Tuple[int, ...], str, Any], ...]

    @property
    def can_confirm(self) -> bool:
        return self.preview["can_confirm_route"]

    @property
    def synonymous(self) -> bool:
        """The route names the part's active operations exactly as stored and the part's route is already parsed:
        it writes no operation row, so it is at most another spelling of the stored route."""
        return self.part is not None and self.part["route_parsed"] == "yes" and not self.steps

    @property
    def route_fields(self) -> Row:
        """The part's route columns the plan writes: its text and parsed flag, when either differs."""
        if self.part is None or (self.part["route_raw"], self.part["route_parsed"]) == (self.preview["route_raw"], "yes"):
            return {}
        return {"route_raw": self.preview["route_raw"], "route_parsed": "yes"}

    @property
    def binding(self) -> Row:
        """The plan's reading of the route against the dictionaries: each operation's interpretation and the
        diagnostics. A ticket binds it with the rows the plan read, so it covers what the plan decided as well as what
        it read; registering an op type named like an operation the route did not recognize changes both."""
        return {"operations": self.preview["operations"], "diagnostics": self.preview["diagnostics"]}


def plan_route(parser: ProcessRoutePreviewService, request, *, part: Optional[Row], operations: List[Row],
               groups: List[Row]) -> RoutePlan:
    """The plan of the route ``request`` that ``parser`` reads, against ``part``'s checked template: its
    ``operations``, active and deleted, and its external ``groups``. A part the route file creates has neither, and
    ``part`` is ``None``."""
    facts = parser.facts
    preview = parser.preview_normalized(request)
    routed = preview["operations"]
    stored = {row["seq"]: row for row in operations}
    active = {seq: row["op_type_name"] for seq, row in stored.items() if row["status"] == "active"}
    sequences = [row["sequence"] for row in routed]
    differences = _differences(active, routed, set(sequences))
    changed = [seq for seq, change, _before, _operation in differences if change != "retained"]
    discarded = _discarded_groups(groups, operations, changed)
    steps = _plan_operations(parser, routed, stored, {group["group_id"] for group in discarded})
    steps.extend((seq, "remove", {}) for seq, change, _before, _operation in differences if change == "removed")
    _report_operation_issues(routed, preview["diagnostics"])
    recognized = sum(row["op_type_ref"] is not None for row in routed)
    preview["counts"] = {"operations": len(routed), "recognized": recognized, "unknown": len(routed) - recognized}
    candidates = _outsourcing_candidates(steps)
    confirmable = preview["can_confirm_route"]
    segments = default_segments(sequences, candidates, catalog_reader=lambda: facts.default_catalog) if confirmable else ()
    _explain_segments(routed, segments)
    return RoutePlan(facts, preview, part, stored, groups, differences, tuple(steps), candidates,
                     tuple(discarded) if confirmable else (), segments)


def _differences(active, routed, sequences) -> Tuple[Difference, ...]:
    """Each of the route's ``routed`` operations against the ``active`` operation names by sequence, and each active
    operation at none of the route's ``sequences`` as removed; the stable sort keeps the route's order of the
    operations it names at one sequence."""
    differences: List[Difference] = [(seq, "removed", name, None) for seq, name in active.items() if seq not in sequences]
    for row in routed:
        before = active.get(row["sequence"])
        change = "added" if before is None else "retained" if before == row["op_type_name"] else "changed"
        differences.append((row["sequence"], change, before, row))
    return tuple(sorted(differences, key=lambda difference: difference[0]))


def _report_operation_issues(routed, diagnostics):
    """Once every operation's choices are final, report each one's issues among the route's ``diagnostics`` as
    warnings, then give each operation the route's errors at its sequence."""
    errors = defaultdict(list)
    for diagnostic in diagnostics:
        if diagnostic["severity"] == "error" and "sequence" in diagnostic:
            errors[diagnostic["sequence"]].append({"code": diagnostic["code"], "message": diagnostic["message"]})
    for row in routed:
        diagnostics.extend(route_diagnostic(issue["code"], issue["message"], severity="warning", sequence=row["sequence"])
                           for issue in row["issues"])
        row["issues"].extend(errors[row["sequence"]])


def _discarded_groups(groups, operations, changed):
    """The groups a change at the sorted ``changed`` sequences dissolves: those an operation, active or deleted, at a
    changed sequence belongs to, and those whose span holds a changed sequence."""
    if not groups or not changed:
        return []
    changes = set(changed)
    linked = {row["ext_group_id"] for row in operations if row["seq"] in changes and row["ext_group_id"] is not None}
    discarded = []
    for group in groups:
        index = bisect_left(changed, group["start_seq"])
        if group["group_id"] in linked or (index < len(changed) and changed[index] <= group["end_seq"]):
            discarded.append(group)
    return discarded


def _outsourcing_candidates(steps) -> Dict[int, Tuple[Any, Any]]:
    """The (op type, supplier) of each operation the plan inserts or rebinds as outsourced, by sequence."""
    return {seq: (values["op_type_id"], values["supplier_id"]) for seq, action, values in steps
            if action in ("insert", "replace") and values["source"] == "external"}


def _explain_segments(operations, segments):
    """Tell each operation a default segment of several operations groups the cycle it will be scheduled by."""
    merged = {seq: (sequences, total_days) for sequences, _supplier, total_days in segments if len(sequences) > 1
              for seq in sequences}
    if not merged:
        return
    for row in operations:
        if row["sequence"] in merged:
            sequences, total_days = merged[row["sequence"]]
            row["basis"] += ("保存后将归入外协段 " + str(sequences[0]) + " 至 " + str(sequences[-1]) + "，按统一周期 "
                             + number_text(total_days) + " 天计算一次。")


def _plan_operations(parser: ProcessRoutePreviewService, routed, stored, discarded) -> List[Step]:
    """The step that writes each of the route's ``routed`` operations, which take their planned choices: an inserted
    or rebound operation the route's suggestion, with its supplier (``ProcessRoutePreviewService.suggest_supplier``),
    and a retained one its stored choices (``_retain``)."""
    facts = parser.facts
    steps: List[Step] = []
    for row in routed:
        seq, old = row["sequence"], stored.get(row["sequence"])
        if old is None:
            parser.suggest_supplier(row)
            steps.append((seq, "insert", _suggested(row, facts)))
            continue
        old_ref = None if old["op_type_id"] is None else facts.op_type_refs[old["op_type_id"]]
        replace = old["op_type_name"] != row["op_type_name"] and row["op_type_ref"] is not None and row["op_type_ref"] != old_ref
        if replace:
            parser.suggest_supplier(row)
            _rebind(row, old)
            steps.append((seq, "replace", _suggested(row, facts)))
            continue
        _retain(row, old, old_ref, facts, discarded)
        if old["op_type_name"] != row["op_type_name"] or old["status"] != "active":
            steps.append((seq, "restore", {"op_type_name": row["op_type_name"]}))
    return steps


def _suggested(row, facts) -> Row:
    """The columns an inserted or rebound operation takes from the route's suggestion; only a suggested supplier,
    which only an outsourced op type has, is looked up in the outsourcing catalogs."""
    return {"op_type_name": row["op_type_name"], "source": row["source_suggestion"],
            "op_type_id": None if row["op_type_ref"] is None else facts.op_type_keys[row["op_type_ref"]],
            "supplier_id": None if row["supplier_ref"] is None else facts.outsourcing.supplier_keys[row["supplier_ref"]],
            "ext_days": row["external_days"]}


def _rebind(row, old):
    cleared = [label + " " + str(old[column]) + " 小时" for column, label in
               (("setup_hours", "换型工时"), ("unit_hours", "单件工时")) if old[column] is not None]
    message = "名称已改为另一已登记工种，将采用本行的工种、归属、供应商和周期，并重新确认归属与工时。"
    if cleared:
        message += "将清除原" + "、".join(cleared) + "，避免沿用其他工种的定额。"
    if old["ext_days"] is not None:
        message += "原外协周期 " + str(old["ext_days"]) + " 天将改为本行显示的周期，未填写表示需要补齐。"
    row["basis"] = message + row["basis"]
    row["issues"].append({"code": "route_operation_rebound", "message": message})


def _binding_issues(routed_ref, old, old_ref, supplier_ref) -> List[Row]:
    """The issues of a retained operation's own binding: no op type, as an unregistered name or, when the route's
    name ``routed_ref`` is registered by now, a choice still to make; and an outsourced one's missing supplier."""
    issues = []
    if old_ref is None and routed_ref is None:
        issues.append({"code": "unknown_op_type", "message": UNKNOWN_OP_TYPE_MESSAGE})
    elif old_ref is None:
        issues.append({"code": "op_type_unbound",
                       "message": "这道工序还没选定工种；同名工种已经登记，请在归属步骤选定，暂时不能据此排产。"})
    if old["source"] == "external" and supplier_ref is None:
        issues.append({"code": "supplier_missing", "message": "这道工序" + SOURCE_MESSAGES["supplier_missing"]})
    return issues


def _retain(row, old, old_ref, facts, discarded):
    """A cosmetic rename or a repeated confirmation keeps the stored operation's deliberate choices in place of the
    route's suggestion and its issues, and shows the issues of those choices (``_binding_issues``) and the cycle it
    will be scheduled by, with that cycle's issues: its merged group's, unless the plan discards that group. The
    stored op type is named among every op type: its foreign key keeps the row."""
    supplier_ref, supplier = facts.supplier(old["supplier_id"])
    issues = _binding_issues(row["op_type_ref"], old, old_ref, supplier_ref)
    row.update(op_type_ref=old_ref, source_suggestion=old["source"], supplier_ref=supplier_ref,
               supplier_label=None if supplier is None else supplier["name"], issues=issues)
    type_name = "未选择" if old["op_type_id"] is None else facts.type_names[old["op_type_id"]]
    row["basis"] = "保留原工序已选的实际工种“" + type_name + "”、归属、供应商和工时；本次没有重新套用默认值。"
    group_id = old["ext_group_id"]
    group = None if group_id is None or group_id in discarded else facts.group_projection(group_id)
    days, source = project_external_days(old, old["source"], group, row["issues"])
    if source == "group":
        # project_external_days 只在 group 非空时返回 group 周期。
        merged = cast(Row, group)
        row["external_days"] = merged["total_days"]
        row["basis"] += ("按外协段 " + str(merged["start_sequence"]) + " 至 " + str(merged["end_sequence"])
                         + " 的统一周期计算一次；原逐序周期不参与排产。")
    else:
        row["external_days"] = days
        if group_id in discarded:
            row["basis"] += "本次会解除原外协段，保存后按本序周期计算，请核对显示值。"


def apply_route_plan(conn, part_no, plan: RoutePlan, *, part_fields: Row) -> bool:
    """Write ``plan`` in the caller's transaction, with the part's other changed ``part_fields`` in the same part
    update: discard its affected groups, write its operation rows, then create its default segments, which only now
    get group ids. Only a plan that writes operation rows resets the part's confirmations from the route on, so
    another spelling of the same route keeps them. Returns whether anything was written."""
    discard_groups(conn, part_no, plan_group_discard(plan.affected_groups, plan.stored.values()))
    repo = PartOperationRepository(conn)
    ids = {}
    for seq, action, values in plan.steps:
        if action == "insert":
            ids[seq] = repo.insert_route_operation(part_no=part_no, seq=seq, **values)
            continue
        stored = plan.stored[seq]
        if action == "replace":
            repo.update_fields_by_id(stored["id"], {
                **values, "status": "active", "setup_hours": None, "unit_hours": None,
                "source_confirmed_at": None, "hours_confirmed_at": None})
            ids[seq] = stored["id"]
        elif action == "restore":
            repo.restore_with_op_type_name(stored["id"], values["op_type_name"])
        else:
            repo.mark_deleted_by_id(stored["id"])
    fields = {**part_fields, **plan.route_fields}
    if fields:
        PartRepository(conn).update(part_no, fields)
    apply_default_segments(conn, part_no, plan.default_segments, ids)
    if plan.steps and plan.part is not None and plan.part["route_confirmed_at"] is not None:
        reset_part_confirmations_from(conn, part_no, "route")
    return bool(plan.steps or fields)


def confirm_route_plan(conn, part_no, plan: RoutePlan, *, confirmed_at) -> None:
    """Confirm the route of part ``part_no`` that ``plan``, a confirmable plan, has just written in the caller's
    transaction, with the command's one stamp ``confirmed_at``. The plan has already checked every operation it leaves
    active and holds the part row it wrote over, so nothing is read back: a new part or a plan that wrote operation rows
    is stamped; a synonymous route on an already-confirmed part keeps its existing confirmation."""
    if plan.part is None or plan.steps:
        PartRepository(conn).set_stage_confirmed_at(part_no, "route", confirmed_at)


def project_affected_groups(plan: RoutePlan) -> List[Row]:
    """The groups ``plan`` discards, projected with their active members."""
    return [plan.facts.group_projection(group["group_id"]) for group in plan.affected_groups]


def route_review(part_ref, plan: RoutePlan) -> Row:
    """The form's route preview of ``plan``: the parsed route with its planned choices, its changes against the
    active operations, the template it replaces and the groups it discards."""
    preview = plan.preview
    changes: Dict[str, List[int]] = {"added": [], "removed": [], "retained": [], "same_sequence_changed": []}
    for seq, change, _before, _operation in plan.differences:
        changes["same_sequence_changed" if change == "changed" else change].append(seq)
    active = sum(row["status"] == "active" for row in plan.stored.values())
    return {
        **preview,
        "part_ref": part_ref,
        "baseline": {"operation_count": active, "external_group_count": len(plan.groups),
                     "has_published_template": bool(active)},
        "changes": changes,
        "write_context": None,
        "affected_groups": project_affected_groups(plan),
    }


def route_ticket(scope: ProcessFactScope, plan: RoutePlan, route_input) -> Row:
    """What a form route ticket binds, built the same way when the preview issues it and when the confirmation,
    having planned again under its write lock, checks it: the part's closure with the dictionary rows the plan read
    (``route_references``), the plan's own reading of the route (``RoutePlan.binding``) and the route input."""
    return {"state": scope.state_fingerprint(shared_dictionaries=route_references(plan.facts, (plan,))),
            "plan": plan.binding, "input": route_input}


def route_references(facts: ProcessRouteFacts, plans: Iterable[RoutePlan]) -> Row:
    """The dictionary rows and active identities ``plans`` read, which their ticket binds.

    Every op type a planned operation names binds in full. An outsourcing candidate, an operation a plan inserts or
    rebinds as outsourced, also binds its op type's policy, its capable suppliers' capabilities, active capable
    suppliers' rows and profiles, and inactive capable suppliers' status (plus name when displayed). Any other
    supplier a plan displays, on a retained operation or a discarded group, binds only its name. Plans of internal
    work alone, displaying no supplier, read no outsourcing catalog, so none binds."""
    op_types, outsourced, displayed = set(), set(), set()
    for plan in plans:
        candidates = plan.outsourcing_candidates
        outsourced.update(op_type for op_type, _supplier in candidates.values())
        displayed.update(group["supplier_id"] for group in plan.affected_groups if group["supplier_id"] is not None)
        for row in plan.preview["operations"]:
            if row["op_type_ref"] is not None:
                op_types.add(facts.op_type_keys[row["op_type_ref"]])
            if row["sequence"] not in candidates and row["supplier_ref"] is not None:
                displayed.add(facts.outsourcing.supplier_keys[row["supplier_ref"]])
    bound = {"OpTypes": _bound_rows(facts.op_types, "op_type_id", op_types), "WorkbenchOpTypePolicies": [],
             "Suppliers": [], "WorkbenchSupplierProfiles": [], "WorkbenchSupplierOpTypes": []}
    identities = [{"ref": facts.op_type_refs[key], "kind": "op_type", "entity_key": key} for key in op_types]
    if outsourced or displayed:
        outsourcing = facts.outsourcing
        references = outsourcing.references
        capabilities = sorted((row for row in references["WorkbenchSupplierOpTypes"] if row["op_type_id"] in outsourced),
                              key=lambda row: (row["supplier_id"], row["op_type_id"])) if outsourced else []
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
        bound.update({
            "WorkbenchOpTypePolicies": _bound_rows(references["WorkbenchOpTypePolicies"], "op_type_id", outsourced),
            "Suppliers": bound_suppliers,
            "WorkbenchSupplierProfiles": _bound_rows(references["WorkbenchSupplierProfiles"], "supplier_id", active_capable),
            "WorkbenchSupplierOpTypes": capabilities,
        })
        identities.extend({"ref": outsourcing.supplier_refs[key], "kind": "supplier", "entity_key": key}
                          for key in active_capable | displayed)
    bound["identities"] = sorted(identities, key=lambda item: item["ref"])
    return bound


def _bound_rows(rows, column, keys) -> List[Row]:
    """``rows`` whose ``column`` is one of ``keys``, ordered by it; no scan at all for no keys."""
    if not keys:
        return []
    return sorted((row for row in rows if row[column] in keys), key=lambda row: row[column])
