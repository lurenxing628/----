"""Compact saved scenario header and permanent task storage without UI tree bloat."""

from dataclasses import dataclass
from typing import Any, Callable, Dict, NoReturn, Sequence, Tuple

from core.models.workbench_trial import MAX_TRIAL_BYTES, reject
from core.models.workbench_trial_codec import encode_trial_text, load_object
from core.shared.refs import is_ref

SCENARIO_ROW_FORMAT = "permanent_rows_v1"
OMITTED_SCENARIO_KEYS = frozenset(("tasks", "capacity", "change_history", "resources"))
SCENARIO_RESOURCE_KEYS = frozenset(("machines", "operators", "authorizations", "op_types"))
_HEADER_PREFIX = '{"format":"' + SCENARIO_ROW_FORMAT + '","snapshot":'
_INVALID_SCENARIO = "试调方案任务的永久行或原始顺序不完整。请刷新后重试。"
# 一条已保存任务的载荷只存保存时现场才有的事实：当时的执行状态（execution）和当时的保护判定（locked）。
# 其余字段都由绑定回来的来源草稿行（保存后被 wb_trial_closed_rows 锁定）、草稿存档和方案头里保存时的核对结果
# 在读取时重新投影（trial/projection.scenario_tasks），不另存副本；所在永久行的列也不进载荷。
SCENARIO_TASK_FIELDS = frozenset(("execution", "locked"))
# 已保存任务所在永久行的身份列：row_ref 是主键，task_ref 唯一，source_row_ref 外键指向来源草稿行。
_ROW_COLUMNS = ("row_ref", "task_ref", "source_row_ref")


@dataclass(frozen=True)
class EncodedScenario:
    header: str
    tasks: Tuple[str, ...]


def check_scenario_bytes(size: int) -> int:
    if size > MAX_TRIAL_BYTES:
        reject("query_too_large", f"这次试调的数据超过 {MAX_TRIAL_BYTES // (1024 * 1024)} MB 上限，没有读取。请缩小批次范围。", 413)
    return size


def _compact_metadata(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    metadata = {key: value for key, value in snapshot.items() if key not in OMITTED_SCENARIO_KEYS}
    metadata["comparison"] = {key: value for key, value in metadata["comparison"].items() if key != "preparation_common"}
    metadata["unplanned_operations"] = [
        {key: value for key, value in item.items() if key != "operation_effort"}
        for item in metadata["unplanned_operations"]
    ]
    return metadata


def _compact_task(row: Dict[str, Any]) -> Dict[str, Any]:
    return {key: row[key] for key in SCENARIO_TASK_FIELDS}


def encode_scenario(snapshot: Dict[str, Any], *, resources_bytes: int) -> EncodedScenario:
    """Encode compact scenario header and permanent task rows once under MAX_TRIAL_BYTES."""
    metadata = _compact_metadata(snapshot)
    metadata_text, metadata_encoded = encode_trial_text(metadata)
    header = _HEADER_PREFIX + metadata_text + "}"
    header_bytes = len(_HEADER_PREFIX) + len(metadata_encoded) + 1
    check_scenario_bytes(header_bytes + resources_bytes)
    tasks, bodies = [], 0
    for row in snapshot["tasks"]:
        text, encoded = encode_trial_text(_compact_task(row))
        tasks.append(text)
        bodies += len(encoded)
        check_scenario_bytes(header_bytes + resources_bytes + bodies)
    return EncodedScenario(header, tuple(tasks))


def encode_scenario_resources(resources: Dict[str, Any]) -> Tuple[str, int]:
    """Encode save-time resources built by the write path and enforce the byte budget."""
    text, encoded = encode_trial_text(resources)
    return text, check_scenario_bytes(len(encoded))


def validate_scenario_resources(resources: Any) -> Dict[str, Any]:
    if type(resources) is not dict or set(resources) != SCENARIO_RESOURCE_KEYS or any(
        type(resources[key]) is not list for key in SCENARIO_RESOURCE_KEYS
    ):
        reject("trial_snapshot_invalid", _INVALID_SCENARIO)
    return resources


def _reject_invalid_scenario() -> NoReturn:
    reject("trial_snapshot_invalid", _INVALID_SCENARIO)


def admit_scenario_header(
    archive: Dict[str, Any], *, on_invalid: Callable[[], NoReturn] = _reject_invalid_scenario
) -> Dict[str, Any]:
    """Admit a decoded scenario header dict's top-level envelope and return its ``metadata``."""
    if (
        set(archive) != {"format", "snapshot"}
        or archive["format"] != SCENARIO_ROW_FORMAT
        or type(archive["snapshot"]) is not dict
    ):
        on_invalid()
    return archive["snapshot"]


def load_scenario_header(
    raw: Any, *, on_invalid: Callable[[], NoReturn] = _reject_invalid_scenario
) -> Dict[str, Any]:
    """Decode and admit a stored scenario header JSON under MAX_TRIAL_BYTES; returns its metadata dict."""
    return admit_scenario_header(load_object(raw), on_invalid=on_invalid)


def scenario_snapshot(
    archive: Dict[str, Any], tasks: Sequence[Tuple[Dict[str, Any], Dict[str, Any]]]
) -> Dict[str, Any]:
    """Reconstruct the compact saved scenario from its header metadata and ordered permanent ``(payload, row)`` pairs."""
    metadata = admit_scenario_header(archive)
    if (
        any(key in metadata for key in OMITTED_SCENARIO_KEYS)
        or "operation_effort" not in metadata
        or any(type(payload) is not dict or payload.keys() != SCENARIO_TASK_FIELDS for payload, _ in tasks)
        or not _frozen_refs_valid(metadata.get("frozen_operation_refs"))
    ):
        _reject_invalid_scenario()
    return dict(
        metadata,
        tasks=[{**payload, **{key: columns[key] for key in _ROW_COLUMNS}} for payload, columns in tasks],
    )


def _frozen_refs_valid(frozen: Any) -> bool:
    """A saved scenario records the operations it kept for the hold window as distinct stored refs.

    That they are operations of this scenario is checked once its tasks are bound to their source draft rows
    (``facts/trial_scenario_archive.bind_scenario_rows``), against the rows' real identities.
    """
    return (type(frozen) is list and all(is_ref(ref) for ref in frozen)
            and len(frozen) == len(set(frozen)))
