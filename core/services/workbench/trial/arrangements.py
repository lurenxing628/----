"""Trial geometry stays separate from saved standard requirement evidence; each segment's names follow who holds it."""

from functools import cached_property
from typing import AbstractSet, Any, Dict, Mapping, NamedTuple, Optional, Sequence, Set, Tuple, Union

from core.models.workbench_trial import same_arrangement
from core.services.execution.ledger_reader import active_report_resource_refs
from core.services.workbench.facts.candidate_facts import operation_type_identity
from core.services.workbench.facts.trial_origin import IDENTITY_CHANGED
from core.services.workbench.facts.trial_source_candidate import CandidateTrialSource
from core.services.workbench.facts.trial_source_official import OfficialTrialSource, settles_seed_segments
from core.services.workbench.plan.official_persistence import (
    NO_RESOURCE,
    AdoptedResource,
    archived_suppliers,
    generation_resource,
)
from core.services.workbench.run.schedule_row_constraints import PLANNED, WIP_CONTINUATION, TrialRowFacts
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository

from .constraints import base_arrangement

#: 新槽与建稿准入按名称取名的表与业务键列，按资源种类。
_NAMED_TABLES = {
    "machine": ("Machines", "machine_id"),
    "operator": ("Operators", "operator_id"),
    "op_type": ("OpTypes", "op_type_id"),
}
_RESOURCE_KINDS = frozenset(("machine", "operator"))


class TrialOperationChange(NamedTuple):
    """How one trial row's current side differs from its original side, judged once per reading from its settled facts
    (``trial_row_change``): whether it changed at all (``changed``), why (``change_kind``: ``trial_edit`` once the trial
    moved its arrangement off its pre-replay base, ``execution_change`` when only the floor's work since the source
    moved it, ``unchanged``), whether it now runs on another proven machine sequence (``machine_changed``) and whether
    a report recording no machine leaves that unproven (``machine_change_pending``). Every count and label of a trial's
    changes reads this one judgment: its batch impacts, its tasks, its saved bill and its history."""

    changed: bool
    change_kind: str
    machine_changed: bool
    machine_change_pending: bool


_UNCHANGED = TrialOperationChange(False, "unchanged", False, False)


def _sequence_change(original: Tuple[str, ...], current: Tuple[str, ...], *, unrecorded: bool) -> Tuple[bool, bool]:
    """``(changed, pending)`` of one resource kind's sequences. While a report records none of that kind
    (``unrecorded``) only a resource the original side never held or more switches than it made prove a change;
    anything else stays pending, never counted as one."""
    if not unrecorded:
        return current != original, False
    if len(current) > len(original) or any(ref not in original for ref in current):
        return True, False
    return False, True


def _time_signature(settled: TrialRowFacts) -> Tuple[Tuple[Any, ...], Tuple[Any, ...]]:
    """Both sides' ``(start, end, reservation, point)``: where the side starts its work (``TrialSide.effective_start``,
    one rule on both sides) and ends it, the reservation a planned side with reported history still holds, and whether
    it is a proven point event."""
    orig, curr = settled.original, settled.current
    original = (
        orig.effective_start,
        orig.span[1],
        orig.span if orig.role == PLANNED and orig.history_segments else None,
        orig.witness is not None,
    )
    if settled.confirmed_finish is not None:
        end, slot = settled.confirmed_finish, None
    elif curr.role == WIP_CONTINUATION:
        end, slot = settled.finish, None
    else:
        end = max([settled.finish, *(seg[1] for seg in curr.history_segments)])
        slot = curr.span if curr.role == PLANNED and curr.history_segments else None
    return original, (curr.effective_start, end, slot, curr.witness is not None)


def row_supplier_refs(origin, row) -> Tuple[Optional[str], Optional[str]]:
    """The permanent refs of the supplier an external ``row``'s original and current sides name: an official
    version's original the one its plan row froze and its current the admission work's (``TrialLabels.work_supplier``),
    the frozen one again once the operation was deleted or replaced before the draft (``IDENTITY_CHANGED``); a
    candidate's both the run archive's supplier of the operation it scheduled. An operation without a supplier names
    none."""
    key = row["original"]["operation"]["supplier_id"]
    source = origin.source
    if not isinstance(source, OfficialTrialSource):
        ref = source.facts.entity_ref("supplier", key) if key else None
        return ref, ref
    recorded = source.document["suppliers"][row["operation_ref"]]["ref"]
    if origin.exit_reasons.get(row["operation_ref"]) == IDENTITY_CHANGED:
        return recorded, recorded
    return recorded, origin.admission_entity_refs[("supplier", key)] if key else None


def trial_row_change(
    row: Mapping[str, Any],
    settled: TrialRowFacts,
    participating_effective_refs: AbstractSet[str],
    *,
    origin: Any,
) -> TrialOperationChange:
    """One trial row's change (``TrialOperationChange``) from its settled facts (``settled``, ``TrialRowFacts``): only a
    row of a member taking part and still effective (``participating_effective_refs``) can change; a closed-out,
    withdrawn or replaced one is background. Both sides compare their start, end, held reservation and point, then an
    internal row its machine and operator sequences (``TrialSide.resource_sequence``; a report recording no machine or
    operator, ``TrialRowFacts.unrecorded_resources``, leaves that kind pending) and an external row its supplier
    (``row_supplier_refs``)."""
    if row["operation_ref"] not in participating_effective_refs:
        return _UNCHANGED
    original_time, current_time = _time_signature(settled)
    changed = original_time != current_time
    machine_changed = machine_pending = False
    if row["original"]["operation"]["source"] == "external":
        original_supplier, current_supplier = row_supplier_refs(origin, row)
        changed = changed or original_supplier != current_supplier
    else:
        orig_machines, orig_operators = settled.original.resource_sequence
        curr_machines, curr_operators = settled.current.resource_sequence
        machine_unrecorded, operator_unrecorded = settled.unrecorded_resources
        machine_changed, machine_pending = _sequence_change(orig_machines, curr_machines, unrecorded=machine_unrecorded)
        operator_changed, operator_pending = _sequence_change(
            orig_operators, curr_operators, unrecorded=operator_unrecorded
        )
        changed = changed or machine_changed or machine_pending or operator_changed or operator_pending
    if not changed:
        return _UNCHANGED
    kind = "execution_change" if same_arrangement(settled.arrangement, base_arrangement(row)) else "trial_edit"
    return TrialOperationChange(True, kind, machine_changed, machine_pending)


def is_new_slot(arrangement: Mapping[str, Any]) -> bool:
    """Whether a current arrangement is a new slot the trial chose: only such an arrangement carries that slot's own
    requirement (``Adjustment.arrangement_at``), so it holds its operation's own type and the names of its read's
    resources."""
    return "operation_effort" in arrangement


def held_type(source, row, *, new_slot: bool) -> Mapping[str, Any]:
    """The type (``{"ref", "label"}``) a side of ``row`` holds: a new slot its operation's own
    (``TrialSource.slot_operation_types``), every other arrangement the type its source recorded."""
    kinds = source.slot_operation_types if new_slot else source.document["operation_types"]
    return kinds[row["operation_ref"]]


class _SnapshotNames:
    """The names a save locked (``projection.scenario_resources_snapshot``), indexed by ``(kind, ref)`` on first use."""

    def __init__(self, resources: Mapping[str, Any]):
        self._resources = resources

    @cached_property
    def _names(self) -> Dict[Tuple[str, str], str]:
        resources = self._resources
        return {
            **{("machine", item["ref"]): item["label"] for item in resources["machines"]},
            **{("operator", item["ref"]): item["label"] for item in resources["operators"]},
            **{("op_type", item["ref"]): item["name"] for item in resources["op_types"]},
        }

    def name(self, kind: str, ref: str) -> Optional[str]:
        return self._names.get((kind, ref))


class _LiveNames:
    """The names a draft read's live capture holds, read through its own identity and table indexes only when a new
    slot is named; a resource gone since has none."""

    def __init__(self, capture):
        self._capture = capture

    def name(self, kind: str, ref: str) -> Optional[str]:
        key = self._capture.entity_keys_by_ref.get((kind, ref))
        if key is None:
            return None
        table, column = _NAMED_TABLES[kind]
        return self._capture.index(table, column)[key]["name"]


class TrialLabels:
    """The names one reading of a trial shows, each by who holds the segment. The original side shows what its source
    published (``original_resource``, an external row's ``original_supplier``) and the types it recorded. On the current
    side the completed and historical actual segments, kept arrangements, WIP tails and completion seeds show the
    admission's names (``A``, the origin's tables: the bound live capture while the draft is created, its scoped archive
    after); only a new slot (``is_new_slot``) shows the names of its read's resources (``slot_names``): a draft read's
    or a save's live capture (``TrialLabels.live``), the one its save locks its snapshot from
    (``projection.scenario_resources_snapshot``); a reopened scenario's and its adoption's that locked snapshot
    (``TrialLabels.saved``). A resource or type a reading does not hold has no name."""

    def __init__(self, origin, slot_names: Union[_SnapshotNames, _LiveNames]):
        self.origin, self.source, self._slot_names = origin, origin.source, slot_names
        self._admission_names: Dict[str, Dict[str, str]] = {}

    @classmethod
    def saved(cls, origin, resources: Mapping[str, Any]) -> "TrialLabels":
        """A saved scenario's labels: its new slots are named by the resources its save locked."""
        return cls(origin, _SnapshotNames(resources))

    @classmethod
    def live(cls, origin, capture) -> "TrialLabels":
        """A draft read's or a save's labels: its new slots are named by this read's live capture, nothing built before
        one is."""
        return cls(origin, _LiveNames(capture))

    def slot_type(self, row, *, new_slot: bool) -> Tuple[Optional[str], Optional[str]]:
        """The ``(ref, label)`` of the type a side of ``row`` holds once its slot is classified (``is_new_slot``): a new
        slot's named by its read's resources, any other the one its source recorded. An operation without a type
        (``operation_type_identity``) holds neither."""
        kind = held_type(self.source, row, new_slot=new_slot)
        ref = kind["ref"]
        if new_slot and ref is not None:
            return ref, self._slot_names.name("op_type", ref)
        return ref, kind["label"]

    def admission_work_type(self, operation) -> Tuple[Optional[str], Optional[str]]:
        """An operation's own type ``(ref, label)`` as the admission holds it."""
        return operation_type_identity(
            self.origin.admission_entity_refs, self.origin.admission_op_types, operation["op_type_id"]
        )

    def work_type(self, operation) -> Tuple[Optional[str], Optional[str]]:
        """A source member's own type ``(ref, label)`` as the trial's work names it (``TrialOrigin.work_entity_refs`` /
        ``work_op_types``): the admission's for an official source, the run archive's for a candidate."""
        return operation_type_identity(self.origin.work_entity_refs, self.origin.work_op_types, operation["op_type_id"])

    def current_resource(self, kind: str, ref: Optional[str], *, new_slot: bool) -> AdoptedResource:
        """A current-side ``kind`` resource (``machine`` / ``operator``): a new slot's reservation or tail named by
        its read's resources, every actual or historical segment, kept arrangement, WIP tail and completion seed by
        the admission's names."""
        if ref is None:
            return NO_RESOURCE
        return AdoptedResource(ref, self._slot_names.name(kind, ref) if new_slot else self._admission_name(kind, ref))

    def _admission_name(self, kind: str, ref: str) -> Optional[str]:
        if kind not in self._admission_names:
            table, column = _NAMED_TABLES[kind]
            refs = self.origin.admission_entity_refs
            self._admission_names[kind] = {
                refs[(kind, row[column])]: row["name"] for row in self.origin.capture.table(table)
            }
        names = self._admission_names[kind]
        if ref not in names and isinstance(self.source, CandidateTrialSource):
            # 候选的行按运行归档的永久编号占设备人员：建稿前已从现场删除或同号重建的那台（准入里没有它）沿用归档的
            # 名称，准入仍有的取准入的。
            archived = self.source.facts.resources_by_ref.get((kind, ref))
            return None if archived is None else archived["label"]
        return names.get(ref)

    @cached_property
    def _draft_suppliers(self):
        """The draft admission's suppliers, which only an official source's work reads (``work_supplier``)."""
        return archived_suppliers(self.origin.capture)

    def supplier(self, row) -> AdoptedResource:
        """The supplier an external ``row``'s current side names, by permanent identity. An official version's row whose
        operation was deleted or replaced before the draft (``IDENTITY_CHANGED``) has no admission work and keeps the
        supplier its plan row froze; any other one names its admission work's supplier (``work_supplier``), under the
        name the plan row froze while that still is the same permanent supplier (renamed since or not) and under the
        admission's once it is another one (reassigned, or a supplier deleted and rebuilt under the same code). A
        candidate's names its run archive's. Both sides' refs are ``row_supplier_refs``'s, the ones a row's change
        compares."""
        original_ref, current_ref = row_supplier_refs(self.origin, row)
        if isinstance(self.source, OfficialTrialSource) and current_ref == original_ref:
            recorded = self.source.document["suppliers"][row["operation_ref"]]
            return AdoptedResource(recorded["ref"], recorded["label"])
        return self.work_supplier(row["original"]["operation"])

    def original_supplier(self, row) -> AdoptedResource:
        """The supplier an external ``row``'s original side names, as its source published it: an official version the
        ref and name its plan row froze (``OfficialTrialSource.document["suppliers"]``, kept for every version alike); a
        candidate its run archive's supplier of the operation it scheduled."""
        if isinstance(self.source, OfficialTrialSource):
            recorded = self.source.document["suppliers"][row["operation_ref"]]
            return AdoptedResource(recorded["ref"], recorded["label"])
        return generation_resource(self.source.facts, "supplier", row["original"]["operation"]["supplier_id"])

    def work_supplier(self, operation) -> AdoptedResource:
        key = operation["supplier_id"]
        if not isinstance(self.source, OfficialTrialSource):
            return generation_resource(self.source.facts, "supplier", key)
        # 没有供应商的工序（``supplier_id`` 为空）不记供应商。
        return self._draft_suppliers[key] if key else NO_RESOURCE

    def original_resource(self, row, kind: str, ref: Optional[str], *, actual_index: Optional[int]) -> AdoptedResource:
        """The name the source published for a ``kind`` resource ``row``'s original side occupies, ``actual_index``
        being the 0-based report segment of a completed seed or historical segment (None for its planned arrangement):
        a candidate's run archive holds every archived resource's name (``GenerationFacts.resources_by_ref``); an
        official version the name its plan row recorded or, for a frozen report segment, the one carried on the row
        (``source_frozen_segments``) or its completed seed's (``PublishedVersion.segment_name``)."""
        if ref is None:
            return NO_RESOURCE
        source = self.source
        if isinstance(source, CandidateTrialSource):
            return AdoptedResource(ref, source.facts.resources_by_ref[(kind, ref)]["label"])
        if actual_index is None:
            return AdoptedResource(ref, source.published.row_name(row["source_row_ref"], kind))
        frozen = row["original"].get("source_frozen_segments")
        if frozen is not None:
            return AdoptedResource(ref, frozen[actual_index][kind + "_label"])
        return AdoptedResource(ref, source.published.segment_name(row["operation_ref"], kind, ref))


def _collect_execution_resource_refs(execution: Mapping[str, Mapping[str, Any]], refs: Set[Optional[str]]) -> None:
    for snap in execution.values():
        for report in snap["reports"]:
            refs.add(report["actual_machine_ref"])
            refs.add(report["actual_operator_ref"])


def trial_resource_codes(
    conn,
    origin,
    rows: Sequence[Mapping[str, Any]],
    *,
    live_capture=None,
    live_loaded: Optional[Mapping[str, Any]] = None,
    saved_resources: Optional[Mapping[str, Any]] = None,
    saved_scenario: Optional[Mapping[str, Any]] = None,
) -> Dict[str, str]:
    """Resolve ``resource_ref -> business_code`` for machines and operators inside the caller's read snapshot from
    captured identity maps and saved resources first, querying ``WorkbenchIdentityRepository.map_by_refs`` only for
    any historical refs still missing."""
    codes: Dict[str, str] = {
        ref: key for (kind, ref), key in origin.capture.entity_keys_by_ref.items() if kind in _RESOURCE_KINDS
    }
    source = origin.source
    if isinstance(source, CandidateTrialSource):
        for (kind, ref), key in source.facts.archived_capture.entity_keys_by_ref.items():
            if kind in _RESOURCE_KINDS:
                codes.setdefault(ref, key)
    if live_capture is not None:
        for (kind, ref), key in live_capture.entity_keys_by_ref.items():
            if kind in _RESOURCE_KINDS:
                codes.setdefault(ref, key)
    if saved_resources is not None:
        for bucket in ("machines", "operators"):
            for item in saved_resources[bucket]:
                codes.setdefault(item["ref"], item["business_code"])

    referenced: Set[Optional[str]] = set()
    for row in rows:
        original = row["original"]
        for arr in (original["arrangement"], row["current"]):
            referenced.add(arr["machine_ref"])
            referenced.add(arr["operator_ref"])
        frozen = original.get("source_frozen_segments")
        if frozen is not None:
            for seg in frozen:
                referenced.add(seg["machine_ref"])
                referenced.add(seg["operator_ref"])
        anchor = original.get("execution_anchor")
        if anchor is not None:
            anchor_arr = anchor["arrangement"]
            referenced.add(anchor_arr["machine_ref"])
            referenced.add(anchor_arr["operator_ref"])
        for report in original["execution"]["reports"]:
            referenced.add(report["actual_machine_ref"])
            referenced.add(report["actual_operator_ref"])
        if isinstance(source, OfficialTrialSource) and settles_seed_segments(original):
            for _, _, seg_machine_ref, seg_operator_ref in source.published.seed_segments(row["operation_ref"]):
                referenced.add(seg_machine_ref)
                referenced.add(seg_operator_ref)
    _collect_execution_resource_refs(origin.admission["execution"], referenced)
    if isinstance(source, CandidateTrialSource):
        _collect_execution_resource_refs(source.facts.execution, referenced)
    if live_loaded is not None:
        referenced.update(active_report_resource_refs(live_loaded))
    if saved_scenario is not None:
        for task in saved_scenario["tasks"]:
            for report in task["execution"]["reports"]:
                referenced.add(report["actual_machine_ref"])
                referenced.add(report["actual_operator_ref"])
        _collect_execution_resource_refs(saved_scenario["unplanned_execution"], referenced)
        for tail in saved_scenario["continuation_tails"].values():
            referenced.add(tail["machine_ref"])
            referenced.add(tail["operator_ref"])

    missing = sorted(ref for ref in referenced if ref is not None and ref not in codes)
    if missing:
        for ref, identity in WorkbenchIdentityRepository(conn).map_by_refs(missing).items():
            if identity.kind in _RESOURCE_KINDS:
                codes[ref] = identity.entity_key
    return codes
