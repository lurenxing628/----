"""Derive a draft from a saved scenario or refresh a draft against the newest official plan via one replay engine."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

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
from core.services.workbench.run.schedule_row_constraints import merged_external_group_key
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository

from .base import prepare_base
from .protection import trial_operation_label
from .validation import EditedRow, TrialEvaluation, TrialValidator

_MISSING_IN_NEW_BASE = "新底稿中没有这道工序的排程行，原调整无法沿用。"
_GROUP_SKIPPED = "同组有工序不能沿用。"


@dataclass(frozen=True)
class PreparedDraft:
    """One prepared trial draft before final validation evaluation."""

    admission: Dict[str, Any]
    rows: List[Dict[str, Any]]
    live: Dict[str, Any]
    validator: TrialValidator
    edited: Mapping[str, EditedRow]
    name: str = ""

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


@dataclass(frozen=True)
class _ReplayApplied:
    old_row: Mapping[str, Any]
    new_row: Dict[str, Any]
    current: Dict[str, Any]
    edited_row: EditedRow
    group_key: Optional[Tuple[Any, Any, Any]]


@dataclass(frozen=True)
class _ReplaySkipped:
    old_row: Mapping[str, Any]
    reason: str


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
    """Replay every already-filtered net edit from ``old_rows`` onto ``new_rows`` through ``validator.adjusted``
    (exact-start, non-cascading). Merged external groups are all-or-nothing: if any member cannot be replayed, every
    member of that group stays untouched and is recorded as skipped."""
    # 净调已由来源读取筛出（``trial_policy``）；没有净调时不建新底稿索引，空结果照常由下面生成。
    new_by_op = {row["operation_ref"]: row for row in new_rows} if old_rows else {}
    outcomes: List[Union[_ReplayApplied, _ReplaySkipped]] = []
    failed_groups: Set[Tuple[Any, Any, Any]] = set()

    for old_row in old_rows:
        new_row = new_by_op.get(old_row["operation_ref"])
        group_key = merged_external_group_key(new_row["original"] if new_row is not None else old_row["original"])
        if new_row is None:
            if group_key is not None:
                failed_groups.add(group_key)
            outcomes.append(_ReplaySkipped(old_row, _MISSING_IN_NEW_BASE))
            continue
        old_current = old_row["current"]
        try:
            replayed_current, edited_row = validator.adjusted(
                new_row,
                start=parse_local_time(old_current["start"]),
                machine_ref=old_current["machine_ref"],
                operator_ref=old_current["operator_ref"],
            )
        except WorkbenchCommandRejected as exc:
            if group_key is not None:
                failed_groups.add(group_key)
            outcomes.append(_ReplaySkipped(old_row, str(exc)))
        else:
            outcomes.append(_ReplayApplied(old_row, new_row, replayed_current, edited_row, group_key))

    carried = 0
    skipped: List[Dict[str, str]] = []
    edited: Dict[str, EditedRow] = {}
    for item in outcomes:
        if isinstance(item, _ReplaySkipped):
            original = item.old_row["original"]
            skipped.append(
                {
                    "operation_ref": item.old_row["operation_ref"],
                    "label": trial_operation_label(original["batch"]["batch_id"], original["operation"]),
                    "reason": item.reason,
                }
            )
        elif item.group_key is not None and item.group_key in failed_groups:
            original = item.old_row["original"]
            skipped.append(
                {
                    "operation_ref": item.old_row["operation_ref"],
                    "label": trial_operation_label(original["batch"]["batch_id"], original["operation"]),
                    "reason": _GROUP_SKIPPED,
                }
            )
        else:
            item.new_row["current"] = item.current
            edited[item.new_row["row_ref"]] = item.edited_row
            carried += 1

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


def prepare_create_draft(
    conn, intent: Dict[str, Any], *, latest: Mapping[str, Any], ledger, evaluated_at: datetime
) -> PreparedDraft:
    """Prepare a new draft from an official plan, a run candidate, or a saved trial scenario on top of ``latest``,
    the newest official plan head the caller read in this transaction."""
    key, ref = next(iter(intent["base"].items()))
    if key == "scenario_ref":
        root, from_name, net_edits = read_scenario_replay_source(WorkbenchTrialRepository(conn), ref)
        replay_source: Optional[Tuple[str, List[Dict[str, Any]]]] = (from_name, net_edits)
    else:
        replay_source = None
        root = intent["base"]
    admission, rows, live, resolved_anchors, batch_ready_dates, source_preds = prepare_base(
        conn, intent, root=root, latest=latest, ledger=ledger, evaluated_at=evaluated_at
    )
    validator = TrialValidator(
        admission,
        rows,
        live,
        resolved_anchors=resolved_anchors,
        batch_ready_dates=batch_ready_dates,
        predecessors_by_op_id=source_preds,
    )
    if replay_source is not None:
        from_name, net_edits = replay_source
        admission["derivation"], edited = replay_net_edits(
            validator,
            rows,
            net_edits,
            kind="trial_scenario",
            from_ref=ref,
            from_name=from_name,
        )
    else:
        edited = {}
    return PreparedDraft(admission, rows, live, validator, edited, name=intent["name"])


def admit_refresh_scalars(repo, draft_ref: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Point-read the draft scalar header and latest official plan head, rejecting missing draft, absent official
    plan, or direct candidate-rooted draft before reading any JSON archives or rows."""
    header = repo.draft_scalar_header(draft_ref)
    if header is None:
        reject("entity_not_found", "未找到指定草稿，未改查其他草稿或最新计划。", 404)
    latest = repo.latest_official_head()
    if latest["version"] is None:
        reject("no_official_plan", "还没有正式计划，不能按现场刷新。", 409)
    if header["base_kind"] == TrialBaseKind.CANDIDATE_REF.value:
        reject("refresh_candidate_root", REFRESH_CANDIDATE_ROOT, 409)
    return header, latest


def prepare_refresh_from_scalars(
    conn,
    repo,
    header: Mapping[str, Any],
    latest: Mapping[str, Any],
    *,
    ledger,
    evaluated_at: datetime,
) -> PreparedDraft:
    """Prepare a refreshed draft of ``header`` on top of ``latest`` official plan; its admitted input
    (``admission["input"]``) is the refresh's base and the draft's own scope."""
    spec = read_refresh_draft_spec(repo, header)
    intent = {"base": {"plan_ref": latest["plan_ref"]}, "scope": spec.scope}
    admission, rows, live, resolved_anchors, batch_ready_dates, source_preds = prepare_base(
        conn, intent, root=intent["base"], latest=latest, ledger=ledger, evaluated_at=evaluated_at
    )
    validator = TrialValidator(
        admission,
        rows,
        live,
        resolved_anchors=resolved_anchors,
        batch_ready_dates=batch_ready_dates,
        predecessors_by_op_id=source_preds,
    )
    admission["derivation"], edited = replay_net_edits(
        validator,
        rows,
        spec.net_edits,
        kind="refresh",
        from_ref=header["draft_ref"],
        from_name=_draft_from_name(header["base_kind"], spec),
    )
    return PreparedDraft(admission, rows, live, validator, edited, name=header["name"])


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
        item["operation_ref"]
        for item in issues
        if "operation_ref" in item and item["operation_ref"] is not None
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
