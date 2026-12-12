"""Trial geometry stays separate from saved standard requirement evidence; each segment's names follow who holds it."""

from functools import cached_property
from typing import AbstractSet, Any, Dict, Mapping, Optional, Tuple, Union

from core.models.workbench_trial import same_arrangement
from core.services.workbench.facts.candidate_facts import operation_type_identity
from core.services.workbench.facts.trial_origin import IDENTITY_CHANGED
from core.services.workbench.facts.trial_source_candidate import CandidateTrialSource
from core.services.workbench.facts.trial_source_official import OfficialTrialSource
from core.services.workbench.plan.official_persistence import (
    NO_RESOURCE,
    AdoptedResource,
    archived_suppliers,
    generation_resource,
)

#: 新槽与建稿准入按名称取名的表与业务键列，按资源种类。
_NAMED_TABLES = {
    "machine": ("Machines", "machine_id"),
    "operator": ("Operators", "operator_id"),
    "op_type": ("OpTypes", "op_type_id"),
}


def trial_row_change(
    row: Mapping[str, Any], participating_effective_refs: AbstractSet[str]
) -> Tuple[bool, bool]:
    """Return ``(is_changed, is_machine_changed)`` for one trial row."""
    orig_arr = row["original"]["arrangement"]
    current = row["current"]
    is_changed = row["operation_ref"] in participating_effective_refs and not same_arrangement(current, orig_arr)
    is_machine_changed = is_changed and current["machine_ref"] != orig_arr["machine_ref"]
    return is_changed, is_machine_changed


def is_new_slot(arrangement: Mapping[str, Any]) -> bool:
    """Whether a current arrangement is a new slot the trial chose: only such an arrangement carries that slot's own
    requirement (``TrialValidator.adjusted``), so it holds its operation's own type and the names of its read's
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
            self._admission_names[kind] = {refs[(kind, row[column])]: row["name"] for row in self.origin.tables[table]}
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
        return archived_suppliers(self.origin.tables, self.origin.admission_entity_refs)

    def supplier(self, row) -> AdoptedResource:
        """The supplier an external ``row``'s current side names, by permanent identity. An official version's row whose
        operation was deleted or replaced before the draft (``IDENTITY_CHANGED``) has no admission work and keeps the
        supplier its plan row froze; any other one names its admission work's supplier (``work_supplier``), under the
        name the plan row froze while that still is the same permanent supplier (renamed since or not) and under the
        admission's once it is another one (reassigned, or a supplier deleted and rebuilt under the same code). A
        candidate's names its run archive's."""
        operation = row["original"]["operation"]
        if isinstance(self.source, OfficialTrialSource):
            recorded = self.source.document["suppliers"][row["operation_ref"]]
            if self.origin.exit_reasons.get(row["operation_ref"]) == IDENTITY_CHANGED:
                return AdoptedResource(recorded["ref"], recorded["label"])
            current = self.work_supplier(operation)
            if current.ref == recorded["ref"]:
                return AdoptedResource(recorded["ref"], recorded["label"])
            return current
        return self.work_supplier(operation)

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
