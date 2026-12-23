"""Shared stored scheduling preference codec and same-transaction batch pruning."""

from typing import Any, Collection, Dict, Iterable, List, NoReturn

from core.models.content import StoredJsonCorrupt, read_stored_json
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_preflight import SCHEDULING_PREFERENCES_KEY, check_stored_preferences
from core.shared.strict_json import canonical_json
from data.repositories.system_config_repo import SystemConfigRepository
from data.repositories.workbench_preflight_facts_repo import WorkbenchActiveScopeRepository


def invalid_preferences() -> NoReturn:
    raise WorkbenchCommandRejected(
        "scheduling_preferences_invalid", "保存的排产范围或条件无法读取，请联系维护人员核对。", 409
    )


def decode_stored_preferences(stored: Any) -> Dict[str, Any]:
    """已存排产偏好的唯一读取：信封与偏好键集、值域按保存时同一套规则核对（``check_stored_preferences``），带当次搜索深度或
    缺物料齐套规则都按损坏报 409，不剔除、不补齐。"""
    try:
        value = read_stored_json(stored, dict)
    except StoredJsonCorrupt:
        # 偏好读不出来时给可操作的 409 提示，不按整页 500 报；其他存储失败照常上抛。
        invalid_preferences()
    if set(value) != {"version", "input"} or type(value["version"]) is not int or value["version"] != 1:
        invalid_preferences()
    try:
        return check_stored_preferences(value["input"])
    except WorkbenchCommandRejected:
        invalid_preferences()


def active_chassis_batch_refs(conn) -> List[str]:
    scope_repo = WorkbenchActiveScopeRepository(conn)
    return list(scope_repo.active_chassis_batch_refs(scope_repo.latest_official_head()["version"]))


def without_batches(normalized: Dict[str, Any], excluded: Collection[str]) -> Dict[str, Any]:
    if not excluded or not normalized["batch_refs"]:
        return normalized
    excluded_set = excluded if isinstance(excluded, (set, frozenset)) else set(excluded)
    filtered = [ref for ref in normalized["batch_refs"] if ref not in excluded_set]
    if len(filtered) == len(normalized["batch_refs"]):
        return normalized
    return {**normalized, "batch_refs": filtered}


def prune_batches(conn, batch_refs: Iterable[str]) -> None:
    """在调用方写事务内从已存排产偏好剔除指定批次（如新采用入计的底盘批次或刚撤出的批次）。"""
    excluded = frozenset(batch_refs)
    repo = SystemConfigRepository(conn)
    stored = repo.get_value(SCHEDULING_PREFERENCES_KEY)
    if stored is None:
        return
    try:
        normalized = decode_stored_preferences(stored)
    except WorkbenchCommandRejected:
        # 已存偏好损坏时不阻断正式计划落库或批次撤出；排产页读取偏好时仍报 409 供维护处理。
        return
    pruned = without_batches(normalized, excluded)
    if pruned is normalized:
        return
    repo.set(SCHEDULING_PREFERENCES_KEY, canonical_json({"version": 1, "input": pruned}))
