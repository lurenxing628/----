"""Official plan base source and published version facts for trial drafts and scenarios."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from typing import Any, Callable, Dict, FrozenSet, Iterable, Mapping, Optional, Sequence, Tuple

from core.models.workbench_preflight import HoldWindowSpec, RunDates, admit_run_window


class PublishedVersion:
    """What one official version published that a trial reads, held as its read transaction already read it, never
    read from the database again: each plan row's machine and operator names (``Schedule.machine_label`` /
    ``operator_label``, by the row's ``task_ref``; ``rows`` gives every plan row's ``task_ref`` and both labels) and
    each internal execution seed's frozen report segments (``frozen_segments`` gives them by operation ref as
    ``history_documents.gantt_graph_frozen_segments`` reads them, decoded on first use from text already read): the
    periods and permanent resource refs that seed occupied and the machine and operator names they recorded. A plan
    row records the name its adopted source held and a frozen segment the name at publication, so one version may hold
    one resource under two names: each name is read where the version recorded it, never through one version-wide
    table. The version's own segments are its seeds' occupancy as published, whatever its reports became since."""

    def __init__(
        self,
        rows: Sequence[Mapping[str, Any]],
        frozen_segments: Callable[[], Mapping[str, Sequence[Mapping[str, Any]]]],
    ):
        self._rows, self._frozen_segments = rows, frozen_segments

    @classmethod
    def from_baseline(cls, baseline: Mapping[str, Any]) -> "PublishedVersion":
        """The official plan a draft admission captured (``production_capture.official_baseline``): its plan rows (a
        stored admission's archived ``Schedule`` rows, ``trial_policy.admit_draft_header``) and frozen segments are
        already in the admission, so nothing is read or decoded again."""
        return cls(baseline["rows"], lambda: baseline["frozen_segments"])

    @cached_property
    def _row_names(self) -> Dict[Tuple[str, str], Optional[str]]:
        return {
            (row["task_ref"], kind): row[kind + "_label"] for row in self._rows for kind in ("machine", "operator")
        }

    @cached_property
    def _seeds(self) -> Dict[str, Tuple[Tuple[Tuple[datetime, datetime, str, str], ...], Dict[Tuple[str, str], str]]]:
        return {
            operation_ref: (
                tuple(
                    (
                        datetime.fromisoformat(segment["start"]),
                        datetime.fromisoformat(segment["end"]),
                        segment["machine_ref"],
                        segment["operator_ref"],
                    )
                    for segment in segments
                ),
                {
                    (kind, segment[kind + "_ref"]): segment[kind + "_label"]
                    for segment in segments
                    for kind in ("machine", "operator")
                },
            )
            for operation_ref, segments in self._frozen_segments().items()
        }

    def row_name(self, task_ref: str, kind: str) -> Optional[str]:
        """The ``kind`` (machine / operator) name the plan row ``task_ref`` recorded."""
        return self._row_names[(task_ref, kind)]

    def seed_segments(self, operation_ref: str) -> Tuple[Tuple[datetime, datetime, str, str], ...]:
        """The ``(start, end, machine_ref, operator_ref)`` report segments the execution seed of ``operation_ref``
        occupied as the version froze them, in their recorded order."""
        return self._seeds[operation_ref][0]

    def segment_name(self, operation_ref: str, kind: str, ref: str) -> str:
        """The name the frozen report segments of the execution seed of ``operation_ref`` recorded for its ``kind``
        resource ``ref``."""
        return self._seeds[operation_ref][1][(kind, ref)]


def settles_seed_segments(original: Mapping[str, Any]) -> bool:
    """Whether a trial row's original side occupies its version's frozen seed segments (``PublishedVersion.
    seed_segments``, read where ``trial.constraints._original_side`` settles it): an internal execution seed whose
    original arrangement has a positive length. Only such a row needs the version's frozen segments."""
    arrangement = original["arrangement"]
    return (
        original["source_basis_kind"] == "execution_seed"
        and original["operation"]["source"] == "internal"
        and arrangement["start"] != arrangement["end"]
    )


@dataclass(frozen=True)
class OfficialTrialSource:
    """An official plan base as its draft stores it (``trial/base._plan_capture``): the slot types and suppliers it
    arranged, the plan's validated material policy, its own batch heads (``batch_heads``: the plan's
    ``ScheduleVersionBatches`` by permanent batch ref, as published) and the pending work the plan's own archive
    recorded (``ScheduleDeferredOperations``): its deferred operations by permanent ref (``deferred_operation_refs``),
    and each of them deleted or replaced since (``retired_deferred``) as the plan's source archive held it, with its
    batch's permanent ref, so it keeps its identity.

    The plan records only its material policy (``ready_check``, ``material_strategy``, the run dates and the optional
    hold window), not a whole run input: ``dates`` and ``hold_spec`` are that policy's run window, admitted once
    (``admit_run_window``) when the source is built (``of``). ``published`` is what the version published
    (``PublishedVersion``: its resource names and its execution seeds' frozen segments): a stored draft based on the plan
    its admission captured takes it from that plan (``from_baseline``), one based on an older plan reads what its
    reading uses from that version's permanent archive in the same read transaction
    (``trial_policy.load_draft_source``), so a draft stores none of its own."""

    document: Dict[str, Any]
    dates: RunDates
    hold_spec: HoldWindowSpec
    published: PublishedVersion

    @classmethod
    def of(cls, document: Dict[str, Any], published: PublishedVersion) -> "OfficialTrialSource":
        dates, hold_spec = admit_run_window(document["material_policy"])
        return cls(document, dates, hold_spec, published)

    @property
    def settings(self) -> Dict[str, Any]:
        return self.document["material_policy"]

    @property
    def slot_operation_types(self) -> Dict[str, Dict[str, Any]]:
        """The type a new slot of each arranged operation holds, by operation ref: the operation's own type when the
        draft was created (``trial_operation_types``), recorded for the rows taking part in the trial (only they can be
        moved to a new slot; ``trial.base.prepare_base`` records them once the admission judged who takes part). The
        plan's recorded types (``operation_types``) stay as they were adopted, so after a rename the two differ."""
        return self.document["trial_operation_types"]

    def source_execution(self, admission: Mapping[str, Any]) -> Mapping[str, Any]:
        """The source-time execution snapshot of an official plan base: the draft admission's execution map."""
        return admission["execution"]

    def delivery_scope(
        self,
        rows: Iterable[Mapping[str, Any]],
        *,
        admission_op_ids: Mapping[str, int],
        admission_operations: Mapping[int, Dict[str, Any]],
        admission_entity_refs: Mapping[Tuple[str, str], str],
        admission_batches: Mapping[str, Dict[str, Any]],
    ) -> Tuple[
        Dict[str, Dict[str, Any]],
        Dict[str, list],
        Dict[int, str],
        FrozenSet[str],
        FrozenSet[str],
        Dict[str, Dict[str, Any]],
    ]:
        """An official plan's members: its arranged rows and its deferred operations, a batch with only deferred ones
        included; a deferred one still under its permanent ref as the admission holds it, one replaced or deleted
        since with the operation and batch the draft's source recorded for it (``retired_deferred``, judged once by
        ``trial.base._version_batches``), so it stays in the scope."""
        by_batch: Dict[str, list] = defaultdict(list)
        batches: Dict[str, Dict[str, Any]] = {}
        refs: Dict[int, str] = {}
        for row in rows:
            original = row["original"]
            batches[original["batch_ref"]] = original["batch"]
            by_batch[original["batch"]["batch_id"]].append(original["operation"])
            refs[original["operation"]["id"]] = row["operation_ref"]
        # 正式计划来源在创建试调时就从这一版自己的归档记下了待料工序的永久编号。仍是同一永久身份的批次与工序取草稿
        # 准入时的现场原样（建稿前改的交期、数量照样算数）；建稿前已删除或被替换的工序没有现场原样，取来源存档的，
        # 所在批次随来源记下（retired_deferred，建稿时已判定取现场还是取这一版的批次头），这里不再重判；它们不参与
        # 本次试调（bind_admission），只作只读背景。
        document = self.document
        source_batch_heads = document["batch_heads"]
        source_deferred = frozenset(document["deferred_operation_refs"])
        retired = {item["operation_ref"]: item for item in document["retired_deferred"]}
        deferred_only = {}
        for ref in document["deferred_operation_refs"]:
            if ref in admission_op_ids:
                op = admission_operations[admission_op_ids[ref]]
                batch_ref = admission_entity_refs[("batch", op["batch_id"])]
                batch = admission_batches[op["batch_id"]]
            else:
                item = retired[ref]
                op, batch_ref, batch = item["operation"], item["batch_ref"], item["batch"]
            if batch_ref not in batches:
                deferred_only[batch_ref] = batch
            by_batch[op["batch_id"]].append(op)
            refs[op["id"]] = ref
        # 只有待料工序的批次排在有排程行的批次之后，按批次号；同批成员按工序编号。
        batches.update(sorted(deferred_only.items(), key=lambda item: item[1]["batch_id"]))
        for members in by_batch.values():
            members.sort(key=lambda op: op["id"])
        return batches, by_batch, refs, source_deferred, frozenset(), source_batch_heads

    def unarranged_context(
        self, ref: str, member: Mapping[str, Any], execution: Mapping[str, Any]
    ) -> Dict[str, Any]:
        """Bind one unarranged member's source-time execution; official plan sources carry no dispositions."""
        return {**member, "execution": execution}

    def record_slot_operation_types(self, resolver: Callable[[], Dict[str, Dict[str, Any]]]) -> None:
        """新槽位只会给参与本次试调的行（整批结案与已退出的行只读）：正式计划来源只按这次判定的参与行解析建稿时的
        工种，随来源文档一起存进准入；退役成员的工种可能已删除。"""
        self.document["trial_operation_types"] = resolver()
