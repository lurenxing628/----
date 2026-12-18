"""Shared row-level readiness, timing and predecessor constraint operators and the trial row facts they read."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterator, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from core.models.schedule_arrangement import SchedulePointEvidence

#: 试调行一侧的角色，每次核对由 ``trial.constraints.build_trial_intervals`` 一次定死，所有读者只读它。
#: 按完工实绩固定：当前侧是建稿按完工实绩固定、本阶段仍完工的行（``trial.occupancy.holds_completed_anchor``），原安排侧
#: 是来源按完工实绩排成执行种子的行；占本阶段（或来源自己归档）的正时长报工分段，不按计划规则重算。
COMPLETED_ACTUAL = "completed_actual"
#: 按合并外协实际周期固定：当前侧是建稿按合并外协组实际周期固定、这次核对周期仍成立的行，原安排侧是来源按组实际周期
#: 推出的行；不占本厂设备人员。
MERGED_EXTERNAL_ACTUAL = "merged_external_actual"
#: 在制续占：当前侧是本次核对的台账守卫准入了有效续占尾段的行（建稿时已在制、或建稿后现场才开工的都算），原安排侧是
#: 来源按在制续占保留的行；历史段按实占计，尾段占实际设备人员、只核身份与停机，不按标准工时重算。
WIP_CONTINUATION = "wip_continuation"
#: 未证在制：当前侧是已开工（``started`` / ``partial``）、本次既未取得有效续占尾段也未获准入暂停余段的自制有效行。
#: 台账守卫已报出它的阻断（``wip_eta_expired`` / ``paused_remaining_quantity_unknown`` / ``execution_anchor_unproven``
#: 等）；它只占已证实的历史段，释放旧预约段，也不按计划规则或已证实安排的身份再核一遍。
WIP_UNPROVEN = "wip_unproven"
#: 普通预约：其余有行工序（含暂停让机后的未来余段及无完工锚报齐行），预约段占安排的设备人员，已发生报工实绩
#: 同时保留在 ``history_segments``，按计划规则核对。
PLANNED = "planned"

Segment = Tuple[datetime, datetime, Optional[str], Optional[str]]
#: 一侧按时序折叠相邻重复后的 ``(设备永久编号序列, 人员永久编号序列)``；外协行为 ``((), ())``。
ResourceSequence = Tuple[Tuple[str, ...], Tuple[str, ...]]


class TrialSide(NamedTuple):
    """One side (original or current) of one trial row, settled once per check: its admitted display ``span``, the
    instant its work starts (``effective_start``: the current side's precedence start by
    ``fixed_topology.topology_bounds``, the original side its source's first actual start for unfinished internal work,
    else its span's start; a zero-length point report counts as a start, so it never derives from the historical
    segments, which answer how long resources were held), its ``role`` (``COMPLETED_ACTUAL`` / ``MERGED_EXTERNAL_ACTUAL`` /
    ``WIP_CONTINUATION`` / ``WIP_UNPROVEN`` / ``PLANNED``), the ``segments`` it occupies as ``(start, end, machine_ref, operator_ref)`` by permanent resource
    refs (external work and zero-length spans occupy none), its point ``witness`` (None unless that side is a proven
    point event), its closed/truncated historical ``history_segments`` (non-empty whenever a scheduled row also carries
    reported actual segments, including WIP continuation, paused truncated segments, and unanchored completed-report
    segments), the ``(machine_ref, operator_ref)`` its resource release is checked on (``checked_resources``: a
    WIP continuation's tail, an unproven WIP's actual resources, a reservation's arrangement; ``(None, None)`` for
    history, external work and the original side), and the machines and operators its work runs on in time order
    (``resource_sequence``, settled with the side by ``trial.constraints``), the identity a row's change
    compares."""

    span: Tuple[datetime, datetime]
    effective_start: datetime
    role: str
    segments: Tuple[Segment, ...]
    witness: Optional[SchedulePointEvidence]
    history_segments: Tuple[Segment, ...]
    checked_resources: Tuple[Optional[str], Optional[str]]
    resource_sequence: ResourceSequence


class TrialRowFacts(NamedTuple):
    """One trial row's settled facts: its ``original`` and ``current`` sides, its current side's precedence
    endpoints settled once via ``fixed_topology.topology_bounds`` (``start`` is ``current.effective_start``; ``finish``
    the instant it bounds its successors by), the ``execution`` snapshot
    they were settled over (the live one for a draft row still effective, the draft admission's frozen one for a row out
    of the trial's effective scope, the saved one in a scenario), and the current side's selected ``arrangement``: the
    row's current arrangement while it is effective, its pre-replay base (its draft's execution anchor, else its source
    arrangement) once it is out of the trial's effective scope, however it was edited before it left;
    ``confirmed_finish``, that ``execution``'s resolved confirmed finish while it is a valid completion
    (``is_valid_completed_execution``), else None; and ``unrecorded_resources``, whether an internal row's reports
    record no machine and whether they record no operator (``(False, False)`` for external work or no report). Every
    reader of the row's timepoint execution, its actual finish and its current arrangement reads these."""

    original: TrialSide
    current: TrialSide
    finish: datetime
    execution: Mapping[str, Any]
    arrangement: Mapping[str, Any]
    confirmed_finish: Optional[datetime]
    unrecorded_resources: Tuple[bool, bool]

    @property
    def start(self) -> datetime:
        return self.current.effective_start

    def side(self, current: bool) -> TrialSide:
        return self.current if current else self.original


class TrialIntervals(NamedTuple):
    """Every trial row's settled facts by permanent operation ref (``rows``; the refs stay when a draft is saved as a
    scenario), and ``current_bounds``: the first current start and the last current end over every row's selected
    current span (``TrialRowFacts.current``)."""

    rows: Mapping[str, TrialRowFacts]
    current_bounds: Tuple[datetime, datetime]


@dataclass(frozen=True)
class PredecessorNode:
    """One operation of a precedence check: ``start`` is its own start, ``finish`` the instant it bounds its
    successors by."""

    key: Any
    op_id: int
    predecessor_keys: Sequence[Any]
    start: datetime
    finish: datetime
    cycle_token: Any
    merged_group_key: Optional[Tuple[Any, Any, Any]]


@dataclass(frozen=True)
class PredecessorViolation:
    kind: str
    op_id: int


def _late_material_day(material_day: Optional[str], start: datetime) -> Optional[str]:
    # SQLite DECLTYPES returns date objects in the application; snapshots use ISO text.
    # batch_model has already rejected invalid dates using the same parser.
    return material_day if material_day and start < datetime.fromisoformat(material_day) else None


def readiness_issues(
    checks: Any,
    batch: Any,
    op: Any,
    start: datetime,
    policy: Mapping[str, Any],
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    problems, material_day = checks.operation_readiness(batch, op, policy)
    return problems, _late_material_day(material_day, start)


def merged_external_group_key(original: Mapping[str, Any]) -> Optional[Tuple[Any, Any, Any]]:
    """The ``(batch_id, group_ref, piece_id)`` key of a merged external group, or None."""
    group = original["external_group"]
    if group and group["merge_mode"] == "merged":
        return (original["batch"]["batch_id"], group["group_ref"], original["operation"]["piece_id"])
    return None


def iter_predecessor_violations(nodes: Sequence[PredecessorNode]) -> Iterator[PredecessorViolation]:
    by_key = {node.key: node for node in nodes}
    for node in nodes:
        node_group = node.merged_group_key
        for pred_key in node.predecessor_keys:
            previous = by_key.get(pred_key)
            if previous is None:
                yield PredecessorViolation("predecessor_missing", node.op_id)
                continue
            if node_group is not None and node_group == previous.merged_group_key:
                if previous.cycle_token != node.cycle_token:
                    yield PredecessorViolation("merged_group_split", node.op_id)
                continue
            if previous.finish > node.start:
                yield PredecessorViolation("precedence_violation", node.op_id)


def batch_operation_label(batch_id: str, piece_id: Optional[str], seq: int, op_type_name: str) -> str:
    """Neutral display label of one operation of batch ``batch_id``, naming its piece when ``piece_id`` is set."""
    piece = f"（分件 {piece_id}）" if piece_id is not None else " "
    return f"{batch_id}{piece}第{seq}道（{op_type_name}）"


def successor_operation_label(batch_id: str, piece_id: Optional[str], seq: int, op_type_name: str) -> str:
    """``batch_operation_label`` of a successor operation."""
    return "后道工序 " + batch_operation_label(batch_id, piece_id, seq, op_type_name)
