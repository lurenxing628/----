"""Derive a draft from a saved scenario or refresh a draft against the newest official plan via one replay engine."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple, Union

from core.models.enums import TrialBaseKind
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_plan_scope import parse_local_time
from core.models.workbench_trial import reject
from core.services.workbench.facts.trial_policy import (
    REFRESH_CANDIDATE_ROOT,
    RefreshDraftSpec,
    read_refresh_draft_spec,
    read_scenario_replay_source,
)
from core.services.workbench.run.preflight_facts import LivePreflightFacts
from core.services.workbench.run.schedule_row_constraints import merged_external_group_key
from data.repositories.workbench_preflight_facts_repo import WorkbenchActiveScopeRepository
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository

from .base import prepare_base
from .constraints import original_interval
from .evaluate import Adjustment, EditedRow, replay_adjustments
from .execution_anchors import ExecutionAnchors
from .materials import ParsedBatchReadyDate
from .protection import trial_operation_label
from .validation import TrialEvaluation, TrialValidator

_MISSING_IN_NEW_BASE = "新底稿中没有这道工序的排程行，原调整无法沿用。"
_GROUP_SKIPPED = "同组有工序不能沿用。"


class _Replay(NamedTuple):
    """The net edits a new draft replays onto its base and where they came from (its ``derivation``)."""

    kind: str
    from_ref: str
    from_name: str
    net_edits: List[Dict[str, Any]]


@dataclass(frozen=True)
class LoadedBase:
    """A new draft's base as its managed live read (Phase 1) read it: the admission, rows and live context
    ``prepare_base`` built, the execution anchors, ready dates and source predecessors it resolved on the way, the net
    edits to replay and the draft's name. Its check and replay (``prepare_draft``) read nothing more."""

    admission: Dict[str, Any]
    rows: List[Dict[str, Any]]
    live: Dict[str, Any]
    resolved_anchors: ExecutionAnchors
    batch_ready_dates: Mapping[str, ParsedBatchReadyDate]
    source_predecessors: Mapping[int, Sequence[str]]
    replay: Optional[_Replay]
    name: str


@dataclass(frozen=True)
class PreparedDraft:
    """One prepared trial draft before final validation evaluation."""

    admission: Dict[str, Any]
    rows: List[Dict[str, Any]]
    live: Dict[str, Any]
    validator: TrialValidator
    edited: Mapping[str, EditedRow]
    name: str

    def evaluate(self) -> TrialEvaluation:
        return self.validator.evaluate(edited=self.edited)

    def write_snapshot(self) -> Dict[str, Any]:
        """The full write-ticket snapshot creation and refresh both confirm once the base is rebuilt: the draft's
        admitted input (base and scope, excluding draft display name), its derivation and each row's current arrangement
        by source row. The head the ticket checks before the rebuild (revision, status and the newest official plan) is
        its lightweight head."""
        return {
            "input": self.admission["input"],
            "derivation": self.admission["derivation"],
            "rows": [(row["source_row_ref"], row["current"]) for row in self.rows],
        }


def _draft_from_name(base_kind: str, spec: RefreshDraftSpec) -> str:
    if base_kind == TrialBaseKind.TRIAL_SCENARIO.value:
        return f"基于试调方案《{spec.from_name}》的试调"
    return f"正式计划 v{spec.identity['version']}的试调"


def replay_net_edits(
    validator: TrialValidator,
    new_rows: Sequence[Dict[str, Any]],
    old_rows: Sequence[Mapping[str, Any]],
    *,
    kind: str,
    from_ref: str,
    from_name: str,
) -> Tuple[Dict[str, Any], Dict[str, EditedRow]]:
    """Replay every already-filtered net edit from ``old_rows`` onto ``new_rows`` at its exact start on its resources,
    without cascading: each row is admitted here (``TrialValidator.admit_adjustment``) and the admitted ones are
    estimated in one kernel frame (``replay_adjustments``). Merged external groups are all-or-nothing: if any member
    cannot be admitted, every member of that group stays untouched and is recorded as skipped, without an estimate
    (an admitted external member's estimate is its cycle and always stands)."""
    # 净调已由来源读取筛出（``trial_policy``）；没有净调时不建新底稿索引，空结果照常由下面生成。
    new_by_op = {row["operation_ref"]: row for row in new_rows} if old_rows else {}
    failed_groups: Set[Tuple[Any, Any, Any]] = set()
    # 每条净调落成被拒理由，或它所属的合并外协组（不属于是 None）、准入好的调整与请求开工。
    entries: List[Union[str, Tuple[Optional[Tuple[Any, Any, Any]], Adjustment, datetime]]] = []
    for old_row in old_rows:
        new_row = new_by_op.get(old_row["operation_ref"])
        group = merged_external_group_key(new_row["original"] if new_row is not None else old_row["original"])
        if new_row is None:
            reason = _MISSING_IN_NEW_BASE
        else:
            old_current = old_row["current"]
            start = parse_local_time(old_current["start"])
            try:
                adjustment = validator.admit_adjustment(
                    new_row,
                    machine_ref=old_current["machine_ref"],
                    operator_ref=old_current["operator_ref"],
                    start=start,
                    original=original_interval(new_row),
                )
            except WorkbenchCommandRejected as exc:
                reason = str(exc)
            else:
                entries.append((group, adjustment, start))
                continue
        if group is not None:
            failed_groups.add(group)
        entries.append(reason)
    # 组里有成员沿用不了时，同组已准入的成员当场跳过；其余调整一帧估时，按原顺序取回结果。
    slots: List[Union[str, Tuple[Adjustment, datetime]]] = []
    for entry in entries:
        if isinstance(entry, str):
            slots.append(entry)
        else:
            group, adjustment, start = entry
            slots.append(_GROUP_SKIPPED if group in failed_groups else (adjustment, start))
    replayed = iter(replay_adjustments(validator, [slot for slot in slots if not isinstance(slot, str)]))

    carried = 0
    skipped: List[Dict[str, str]] = []
    edited: Dict[str, EditedRow] = {}
    for old_row, slot in zip(old_rows, slots):
        if isinstance(slot, str):
            reason = slot
        else:
            result = next(replayed)
            if not isinstance(result, WorkbenchCommandRejected):
                new_row = slot[0].row
                new_row["current"], edited[new_row["row_ref"]] = result
                carried += 1
                continue
            reason = str(result)
        original = old_row["original"]
        skipped.append(
            {
                "operation_ref": old_row["operation_ref"],
                "label": trial_operation_label(original["batch"]["batch_id"], original["operation"]),
                "reason": reason,
            }
        )

    return (
        {
            "kind": kind,
            "from": from_ref,
            "from_name": from_name,
            "carried": carried,
            "skipped": skipped,
        },
        edited,
    )


def load_create_base(
    facts: LivePreflightFacts, intent: Dict[str, Any], *, latest: Mapping[str, Any], evaluated_at: datetime
) -> LoadedBase:
    """Read, in the caller's managed live read ``facts``, a new draft's base from an official plan, a run candidate, or
    a saved trial scenario (its root base and net edits) on top of ``latest``, the newest official plan head the caller
    read in this read transaction."""
    key, ref = next(iter(intent["base"].items()))
    if key == "scenario_ref":
        root, from_name, net_edits = read_scenario_replay_source(WorkbenchTrialRepository(facts.conn), ref)
        replay: Optional[_Replay] = _Replay("trial_scenario", ref, from_name, net_edits)
    else:
        replay = None
        root = intent["base"]
    base = prepare_base(facts, intent, root=root, latest=latest, evaluated_at=evaluated_at)
    return LoadedBase(*base, replay=replay, name=intent["name"])


def admit_refresh_scalars(
    repo: WorkbenchTrialRepository, active_scope: WorkbenchActiveScopeRepository, draft_ref: str
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Point-read the draft scalar header and the latest official plan head (once in this read snapshot), rejecting
    missing draft, absent official plan, or direct candidate-rooted draft before reading any JSON archives or rows."""
    header = repo.draft_scalar_header(draft_ref)
    if header is None:
        reject("entity_not_found", "未找到指定草稿，未改查其他草稿或最新计划。", 404)
    latest = active_scope.latest_official_head()
    if latest["version"] is None:
        reject("no_official_plan", "还没有正式计划，不能按现场刷新。", 409)
    if header["base_kind"] == TrialBaseKind.CANDIDATE_REF.value:
        reject("refresh_candidate_root", REFRESH_CANDIDATE_ROOT, 409)
    return header, latest


def load_refresh_base(
    facts: LivePreflightFacts,
    repo,
    header: Mapping[str, Any],
    latest: Mapping[str, Any],
    *,
    evaluated_at: datetime,
) -> LoadedBase:
    """Read, in the caller's managed live read ``facts``, the refreshed base of ``header`` on top of ``latest`` official
    plan and the draft's net edits; its admitted input (``admission["input"]``) is the refresh's base and the draft's
    own scope."""
    spec = read_refresh_draft_spec(repo, header)
    intent = {"base": {"plan_ref": latest["plan_ref"]}, "scope": spec.scope}
    base = prepare_base(facts, intent, root=intent["base"], latest=latest, evaluated_at=evaluated_at)
    replay = _Replay("refresh", header["draft_ref"], _draft_from_name(header["base_kind"], spec), spec.net_edits)
    return LoadedBase(*base, replay=replay, name=header["name"])


def prepare_draft(base: LoadedBase) -> PreparedDraft:
    """Check ``base`` (read and sealed in its read transaction) and replay its net edits, with no transaction open."""
    validator = TrialValidator(
        base.admission,
        base.rows,
        base.live,
        resolved_anchors=base.resolved_anchors,
        batch_ready_dates=base.batch_ready_dates,
        predecessors_by_op_id=base.source_predecessors,
    )
    if base.replay is None:
        edited: Dict[str, EditedRow] = {}
    else:
        base.admission["derivation"], edited = replay_net_edits(
            validator,
            base.rows,
            base.replay.net_edits,
            kind=base.replay.kind,
            from_ref=base.replay.from_ref,
            from_name=base.replay.from_name,
        )
    return PreparedDraft(base.admission, base.rows, base.live, validator, edited, name=base.name)


def _issue_subject(batch_id: str, operation: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "batch_id": batch_id,
        "sequence": operation["seq"],
        "process_label": operation["op_type_name"],
        "piece_id": operation["piece_id"],
    }


def issue_subjects(
    issues: Sequence[Mapping[str, Any]],
    rows: Sequence[Mapping[str, Any]],
    *,
    origin: Any,
) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """建稿、另起与按现场刷新预检的问题对象索引：预检不含 ``tasks`` / ``unplanned_operations``，只按问题引用
    投影 ``by_task_ref`` 与 ``by_operation_ref``，成员与公开任务/未安排工序同形
    （``{batch_id, sequence, process_label, piece_id}``），不改写问题本身。"""
    task_refs = {
        item[key]
        for item in issues
        for key in ("task_ref", "related_task_ref")
        if key in item and item[key] is not None
    }
    op_refs = {
        item["operation_ref"] for item in issues if "operation_ref" in item and item["operation_ref"] is not None
    }
    by_task_ref: Dict[str, Dict[str, Any]] = {}
    by_operation_ref: Dict[str, Dict[str, Any]] = {}
    row_op_refs: Set[str] = set()
    for ref in op_refs:
        member = origin.unarranged.get(ref)
        if member is not None:
            by_operation_ref[ref] = _issue_subject(member["batch"]["batch_id"], member["operation"])
        else:
            row_op_refs.add(ref)
    if task_refs or row_op_refs:
        for row in rows:
            t_ref = row["task_ref"]
            op_ref = row["operation_ref"]
            if t_ref in task_refs:
                by_task_ref[t_ref] = _issue_subject(
                    row["original"]["batch"]["batch_id"],
                    row["original"]["operation"],
                )
            if op_ref in row_op_refs:
                by_operation_ref[op_ref] = _issue_subject(
                    row["original"]["batch"]["batch_id"],
                    row["original"]["operation"],
                )
    return {"by_task_ref": by_task_ref, "by_operation_ref": by_operation_ref}
