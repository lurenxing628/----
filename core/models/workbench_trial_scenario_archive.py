"""Compact saved scenario header and permanent task storage without UI tree bloat."""

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, NoReturn, Sequence, Tuple

from core.models.workbench_trial import MAX_TRIAL_BYTES, reject
from core.models.workbench_trial_codec import encode_trial_text
from core.shared.refs import is_ref

SCENARIO_ROW_FORMAT = "permanent_rows_v1"
OMITTED_SCENARIO_KEYS = frozenset(
    ("tasks", "capacity", "change_history", "resources", "impacts", "impact_summary", "time_scope", "comparison")
)
SCENARIO_RESOURCE_KEYS = frozenset(("machines", "operators", "authorizations", "op_types"))
_HEADER_PREFIX = '{"format":"' + SCENARIO_ROW_FORMAT + '","snapshot":'
_INVALID_SCENARIO = "试调方案数据已损坏，无法打开，请刷新重试或联系维护人员。"
# 一条已保存任务的载荷存保存时现场才有的事实（执行状态 execution 与保护判定 locked），
# 以及三项血缘身份（草稿任务号 draft_task_ref、来源底稿行号 origin_row_ref、来源底稿任务号 origin_task_ref）；
# 现安排存在方案行自身列上；原工作是它所出自的草稿行（source_row_ref）的原样，草稿行写入后永不改动，读回时按它联查。
SCENARIO_TASK_FIELDS = frozenset(("execution", "locked", "draft_task_ref", "origin_row_ref", "origin_task_ref"))
_SNAPSHOT_TASK_FIELDS = ("execution", "locked")


@dataclass(frozen=True)
class EncodedScenarioRow:
    row_ref: str
    task_ref: str
    source_row_ref: str
    ordinal: int
    operation_ref: str
    current_json: str
    payload_json: str


@dataclass(frozen=True)
class EncodedScenario:
    header: str
    rows: Tuple[EncodedScenarioRow, ...]


def check_scenario_bytes(size: int) -> int:
    if size > MAX_TRIAL_BYTES:
        reject(
            "query_too_large",
            f"这次试调的数据超过 {MAX_TRIAL_BYTES // (1024 * 1024)} MB 上限，无法处理。请缩小批次范围。",
            413,
        )
    return size


def _compact_task_payload(task: Mapping[str, Any], row: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "execution": task["execution"],
        "locked": task["locked"],
        "draft_task_ref": row["draft_task_ref"],
        "origin_row_ref": row["source_row_ref"],
        "origin_task_ref": row["source_task_ref"],
    }


def encode_scenario(
    metadata: Mapping[str, Any],
    archive_tasks: Sequence[Mapping[str, Any]],
    rows: Sequence[Mapping[str, Any]],
    *,
    resources_bytes: int,
) -> EncodedScenario:
    """Encode a scenario's compact header ``metadata`` (the save's own fields, already without any
    ``OMITTED_SCENARIO_KEYS``) and its permanent task rows (each of ``rows`` with its save-time payload in
    ``archive_tasks``, in the same order) once under MAX_TRIAL_BYTES: the budget measures what the scenario itself
    stores (its header, ``resources_bytes`` and each row's current arrangement and payload); a row's original stays its
    draft row's."""
    metadata_text, metadata_encoded = encode_trial_text(metadata)
    header = _HEADER_PREFIX + metadata_text + "}"
    header_bytes = len(_HEADER_PREFIX) + len(metadata_encoded) + 1
    check_scenario_bytes(header_bytes + resources_bytes)
    encoded_rows, bodies = [], 0
    for task, row in zip(archive_tasks, rows):
        curr_text, curr_encoded = encode_trial_text(row["current"])
        payload_text, payload_encoded = encode_trial_text(_compact_task_payload(task, row))
        bodies += len(curr_encoded) + len(payload_encoded)
        check_scenario_bytes(header_bytes + resources_bytes + bodies)
        encoded_rows.append(
            EncodedScenarioRow(
                row_ref=row["row_ref"],
                task_ref=row["task_ref"],
                source_row_ref=row["draft_row_ref"],
                ordinal=row["ordinal"],
                operation_ref=row["operation_ref"],
                current_json=curr_text,
                payload_json=payload_text,
            )
        )
    return EncodedScenario(header, tuple(encoded_rows))


def encode_scenario_resources(resources: Dict[str, Any]) -> Tuple[str, int]:
    """Encode save-time resources built by the write path and return its UTF-8 text and byte length."""
    text, encoded = encode_trial_text(resources)
    return text, len(encoded)


def validate_scenario_resources(resources: Any) -> Dict[str, Any]:
    if (
        type(resources) is not dict
        or set(resources) != SCENARIO_RESOURCE_KEYS
        or any(type(resources[key]) is not list for key in SCENARIO_RESOURCE_KEYS)
    ):
        reject("trial_snapshot_invalid", _INVALID_SCENARIO)
    return resources


def _reject_invalid_scenario() -> NoReturn:
    reject("trial_snapshot_invalid", _INVALID_SCENARIO)


def scenario_snapshot(
    archive: Dict[str, Any],
    decoded_rows: Iterable[Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any], Dict[str, Any]]],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Reconstruct the compact saved scenario metadata and its scenario rows in one pass: the decoded header's whole
    envelope and metadata are admitted before the first row is streamed."""
    if (
        set(archive) != {"format", "snapshot"}
        or archive["format"] != SCENARIO_ROW_FORMAT
        or type(archive["snapshot"]) is not dict
    ):
        _reject_invalid_scenario()
    metadata = archive["snapshot"]
    if (
        any(key in metadata for key in OMITTED_SCENARIO_KEYS)
        or "operation_effort" not in metadata
        or not _unique_refs_valid(metadata.get("frozen_operation_refs"))
        or not _unique_refs_valid(metadata.get("admitted_paused_refs"))
        or not _freeze_policy_valid(metadata.get("freeze_policy"))
        or not _unplanned_execution_valid(metadata.get("unplanned_execution"))
        or not _continuation_tails_valid(metadata.get("continuation_tails"))
        or not _merged_cycles_valid(metadata.get("merged_cycles"))
    ):
        _reject_invalid_scenario()
    tasks, rows = [], []
    for columns, original, current, payload in decoded_rows:
        if payload.keys() != SCENARIO_TASK_FIELDS:
            _reject_invalid_scenario()
        tasks.append({key: payload[key] for key in _SNAPSHOT_TASK_FIELDS})
        rows.append(
            {
                "row_ref": columns["row_ref"],
                "task_ref": columns["task_ref"],
                "operation_ref": columns["operation_ref"],
                "ordinal": columns["ordinal"],
                "original": original,
                "current": current,
                "draft_row_ref": columns["source_row_ref"],
                "draft_task_ref": payload["draft_task_ref"],
                "source_row_ref": payload["origin_row_ref"],
                "source_task_ref": payload["origin_task_ref"],
            }
        )
    return dict(metadata, tasks=tasks), rows


def _unique_refs_valid(refs: Any) -> bool:
    """A saved scenario records operation ref sets (frozen operations, admitted paused remainders) as distinct stored refs."""
    return type(refs) is list and all(is_ref(ref) for ref in refs) and len(refs) == len(set(refs))


def _freeze_policy_valid(policy: Any) -> bool:
    """A saved scenario records the hold window its save held (``archive_freeze_policy``): ``{"hold_window": None}``
    or a ``{"start", "end"}`` pair of non-empty local ISO texts."""
    if type(policy) is not dict or set(policy) != {"hold_window"}:
        return False
    hw = policy["hold_window"]
    return hw is None or (
        type(hw) is dict
        and set(hw) == {"start", "end"}
        and type(hw["start"]) is str
        and bool(hw["start"])
        and type(hw["end"]) is str
        and bool(hw["end"])
    )


def _unplanned_execution_valid(unplanned_exec: Any) -> bool:
    """A saved scenario records save-time execution snapshots for effective unarranged members by permanent ref."""
    return type(unplanned_exec) is dict and all(
        is_ref(key) and type(value) is dict for key, value in unplanned_exec.items()
    )


_TAIL_KEYS = frozenset(("start", "end", "machine_ref", "operator_ref"))


def _continuation_tails_valid(tails: Any) -> bool:
    """A saved scenario records the effective WIP continuation tail its save settled each such row on, by permanent
    operation ref (``scenario_build._scenario_archive_fields``; ``{}`` without one): non-empty ``start``/``end`` local
    ISO texts on the permanent machine and operator refs the tail occupies."""
    return type(tails) is dict and all(
        is_ref(ref)
        and type(tail) is dict
        and tail.keys() == _TAIL_KEYS
        and all(type(tail[key]) is str and bool(tail[key]) for key in ("start", "end"))
        and is_ref(tail["machine_ref"])
        and is_ref(tail["operator_ref"])
        for ref, tail in tails.items()
    )


_CYCLE_KEYS = frozenset(("start", "end"))


def _merged_cycles_valid(cycles: Any) -> bool:
    """A saved scenario records the merged external cycle its save settled each effective member on, by permanent
    operation ref (``scenario_build._scenario_archive_fields``; ``{}`` without one): non-empty ``start``/``end`` local
    ISO texts."""
    return type(cycles) is dict and all(
        is_ref(ref)
        and type(cycle) is dict
        and cycle.keys() == _CYCLE_KEYS
        and all(type(cycle[key]) is str and bool(cycle[key]) for key in _CYCLE_KEYS)
        for ref, cycle in cycles.items()
    )
