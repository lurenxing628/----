from __future__ import annotations

import os
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .architecture_scan_cache import aggregate_architecture_scan, scan_files_with_cache
from .quality_gate_entries import (
    build_complexity_entry,
    build_oversize_entry,
    build_silent_entry,
    remove_entries_by_predicate,
)
from .quality_gate_ledger import (
    collect_main_entry_ids,
    complexity_entry_key,
    finalize_ledger_update,
    oversize_entry_key,
    silent_entry_content_equal,
    silent_entry_has_content,
    silent_entry_key,
)
from .quality_gate_scan_primitives import validate_startup_samples
from .quality_gate_shared import (
    COMPLEXITY_THRESHOLD,
    FILE_SIZE_LIMIT,
    STARTUP_SCOPE_PATTERNS,
    QualityGateError,
    collect_quality_rule_files,
    collect_startup_scope_files,
    is_startup_scope_path,
    repo_abs,
)


def refresh_scan_startup_baseline(repo_root: str, ledger: Dict[str, Any]) -> Dict[str, Any]:
    startup_files = collect_startup_scope_files(repo_root)
    oversize_existing = ledger["oversize_allowlist"]
    complexity_existing = ledger["complexity_allowlist"]
    silent_existing = ledger["silent_fallback"]["entries"]

    startup_path_set = set(startup_files)
    # 启动链三类事实共用一次扫描快照。
    startup_scan = _cached_architecture_aggregate(repo_root, startup_files, ("silent", "complexity"))
    startup_silent_scan_entries = startup_scan["silent_fallback_entries"]
    validate_startup_samples(startup_silent_scan_entries)

    startup_oversize = []
    for item in startup_scan["oversize_entries"]:
        existing = _find_existing_entry(oversize_existing, oversize_entry_key, item["path"], "超长文件")
        if existing is not None:
            _reject_fixed_entry(existing, "超长文件")
        startup_oversize.append(build_oversize_entry(item["path"], item["current_value"], existing=existing))

    startup_complexity = []
    for key, item in startup_scan["complexity_map"].items():
        existing = _find_existing_entry(complexity_existing, complexity_entry_key, key, "复杂度")
        if existing is not None:
            _reject_fixed_entry(existing, "复杂度")
        startup_complexity.append(
            build_complexity_entry(item["path"], item["symbol"], item["current_value"], existing=existing)
        )

    _raise_silent_drifts(_fixed_silent_drifts(silent_existing, startup_silent_scan_entries))
    startup_silent = []
    for item in startup_silent_scan_entries:
        existing = _find_existing_entry(silent_existing, silent_entry_key, silent_entry_key(item), "静默回退")
        if existing is None and item["fallback_kind"] == "broad_io_boundary":
            raise QualityGateError(
                f"新处理器用宽泛 except 包住外部 I/O，不登记台账，请收窄为实际会抛出的异常类型：{item['id']}"
            )
        startup_silent.append(build_silent_entry(item, source="baseline_scan", existing=existing))

    next_ledger = {
        **ledger,
        "oversize_allowlist": remove_entries_by_predicate(
            oversize_existing, lambda entry: entry["path"] in startup_path_set
        )
        + startup_oversize,
        "complexity_allowlist": remove_entries_by_predicate(
            complexity_existing, lambda entry: entry["path"] in startup_path_set
        )
        + startup_complexity,
        "silent_fallback": {
            "scope": list(STARTUP_SCOPE_PATTERNS),
            "entries": remove_entries_by_predicate(silent_existing, lambda entry: is_startup_scope_path(entry["path"]))
            + startup_silent,
        },
    }
    main_ids = collect_main_entry_ids(next_ledger)
    for risk in next_ledger["accepted_risks"]:
        for entry_id in risk["entry_ids"]:
            if entry_id not in main_ids:
                raise QualityGateError(
                    f"accepted_risks 引用的条目已退出扫描，请先显式复核风险：{risk['id']} {entry_id}"
                )
    return finalize_ledger_update(next_ledger, current=ledger)


def _find_existing_entry(
    entries: Sequence[Dict[str, Any]],
    entry_key: Callable[[Dict[str, Any]], Any],
    key: Any,
    label: str,
) -> Optional[Dict[str, Any]]:
    """按业务身份键查找旧登记（保留永久 ID 与人工字段）；同一身份多条旧登记时 fail-loud。"""
    matches = [entry for entry in entries if entry_key(entry) == key]
    if len(matches) > 1:
        raise QualityGateError(f"{label}业务位置存在多条旧登记，请先复核：{key}")
    return matches[0] if matches else None


def _silent_realign_rejection(old_entry: Dict[str, Any], new_entry: Dict[str, Any]) -> Optional[str]:
    """自动对齐的拒绝原因；处理器内容与分类都没变、可以对齐时返回 None。

    调用方只拿同一 path + symbol 组（`_silent_refresh_group_key`）里的新旧条目来比：业务键相同的一对，
    或删除对齐里允许序号前移的幸存者。分类变化（含分类器口径调整）不自动对齐，一律经
    `refresh --mode scan-startup-baseline` 显式重建。
    """
    if not silent_entry_has_content(old_entry):
        return "old handler_signature / handler_context missing; explicit content baseline review required"
    if not silent_entry_content_equal(old_entry, new_entry):
        return "handler_signature / handler_context changed"
    if old_entry["fallback_kind"] != new_entry["fallback_kind"]:
        return (
            f"fallback_kind changed {old_entry['fallback_kind']}->{new_entry['fallback_kind']}; "
            "rebuild with refresh --mode scan-startup-baseline"
        )
    return None


def _silent_deletion_alignment(
    old_ordered: Sequence[Dict[str, Any]],
    new_ordered: Sequence[Dict[str, Any]],
) -> Optional[Tuple[Dict[str, Dict[str, Any]], Set[str]]]:
    """Deletion-only refresh: survivors keep content and order, so later ordinals may shift down.

    Identical handler content inside the group would make the survivor identity ambiguous;
    such groups are left to explicit review.
    """
    for index, item in enumerate(old_ordered):
        if any(silent_entry_content_equal(item, other) for other in old_ordered[index + 1 :]):
            return None
    aligned: Dict[str, Dict[str, Any]] = {}
    retired: Set[str] = set()
    position = 0
    for old_item in old_ordered:
        if position < len(new_ordered) and _silent_realign_rejection(old_item, new_ordered[position]) is None:
            aligned[old_item["id"]] = new_ordered[position]
            position += 1
        else:
            retired.add(old_item["id"])
    if position != len(new_ordered):
        return None
    return aligned, retired


def _silent_group_alignment(
    silent_entries: Sequence[Dict[str, Any]],
    scan_entries: Sequence[Dict[str, Any]],
) -> Tuple[Dict[str, Dict[str, Any]], Set[str]]:
    """只对齐删掉过处理器的组（扫描条数少于登记条数）；其余条目由调用方按业务键对齐。"""
    old_groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    new_groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for entry in silent_entries:
        old_groups.setdefault(_silent_refresh_group_key(entry), []).append(entry)
    for entry in scan_entries:
        new_groups.setdefault(_silent_refresh_group_key(entry), []).append(entry)

    aligned: Dict[str, Dict[str, Any]] = {}
    retired: Set[str] = set()
    for key, old_items in old_groups.items():
        new_items = new_groups.get(key) or []
        if 0 < len(new_items) < len(old_items):
            old_ordered = sorted(old_items, key=lambda item: (item["except_ordinal"], item.get("line_start", 0)))
            new_ordered = sorted(new_items, key=lambda item: (item["except_ordinal"], item["line_start"]))
            deletion = _silent_deletion_alignment(old_ordered, new_ordered)
            if deletion is not None:
                aligned.update(deletion[0])
                retired.update(deletion[1])
    return aligned, retired


def _silent_refresh_group_key(entry: Dict[str, Any]) -> Tuple[str, str]:
    return entry["path"], entry["symbol"]


def _reject_fixed_entry(entry: Dict[str, Any], label: str) -> None:
    """前置条件：调用方已确认该条目当前仍超限。"""
    if entry["status"] == "fixed":
        raise QualityGateError(f"{label}条目仍超过限制，不能标记为 fixed：{entry['id']}")


def _reject_fixed_tracked_entries_still_current(repo_root: str, ledger: Dict[str, Any]) -> None:
    fixed_oversize_entries = [entry for entry in ledger["oversize_allowlist"] if entry["status"] == "fixed"]
    line_counts = _cached_file_line_counts(repo_root, [entry["path"] for entry in fixed_oversize_entries])
    for entry in fixed_oversize_entries:
        if line_counts[entry["path"]] > FILE_SIZE_LIMIT:
            _reject_fixed_entry(entry, "超长文件")
    complexity_entries = ledger["complexity_allowlist"]
    complexity_scan = _cached_complexity_scan_map(repo_root, sorted({entry["path"] for entry in complexity_entries}))
    for entry in complexity_entries:
        if complexity_entry_key(entry) in complexity_scan:
            _reject_fixed_entry(entry, "复杂度")
    silent_entries = ledger["silent_fallback"]["entries"]
    fixed_silent_paths = _existing_ledger_paths(
        repo_root, [entry for entry in silent_entries if entry["status"] == "fixed"]
    )
    _raise_silent_drifts(
        _fixed_silent_drifts(silent_entries, architecture_silent_scan_entries(repo_root, fixed_silent_paths))
    )


def refresh_auto_fields(repo_root: str, ledger: Dict[str, Any]) -> Dict[str, Any]:
    oversize_entries = ledger["oversize_allowlist"]
    complexity_entries = ledger["complexity_allowlist"]
    silent_entries = ledger["silent_fallback"]["entries"]
    accepted_entry_ids = {entry_id for risk in ledger["accepted_risks"] for entry_id in risk["entry_ids"]}

    line_counts = _cached_file_line_counts(repo_root, [entry["path"] for entry in oversize_entries])
    refreshed_oversize = []
    for entry in oversize_entries:
        current_value = line_counts[entry["path"]]
        if current_value <= FILE_SIZE_LIMIT:
            if entry["id"] in accepted_entry_ids:
                raise QualityGateError(f"超长文件条目已达成退出条件但仍被 accepted_risks 引用：{entry['id']}")
            continue
        _reject_fixed_entry(entry, "超长文件")
        refreshed_oversize.append(build_oversize_entry(entry["path"], current_value, existing=entry))

    complexity_scan = _cached_complexity_scan_map(
        repo_root, sorted({entry["path"] for entry in complexity_entries}), include_all=True
    )
    refreshed_complexity = []
    for entry in complexity_entries:
        key = complexity_entry_key(entry)
        if key not in complexity_scan:
            raise QualityGateError(f"复杂度条目已无法通过当前扫描对齐：{key}")
        item = complexity_scan[key]
        if item["current_value"] <= COMPLEXITY_THRESHOLD:
            if entry["id"] in accepted_entry_ids:
                raise QualityGateError(f"复杂度条目已达成退出条件但仍被 accepted_risks 引用：{entry['id']}")
            continue
        _reject_fixed_entry(entry, "复杂度")
        refreshed_complexity.append(
            build_complexity_entry(item["path"], item["symbol"], item["current_value"], existing=entry)
        )

    silent_scan_entries = architecture_silent_scan_entries(repo_root, _existing_ledger_paths(repo_root, silent_entries))
    silent_scan = {silent_entry_key(entry): entry for entry in silent_scan_entries}
    silent_scan_groups = {_silent_refresh_group_key(entry) for entry in silent_scan_entries}
    silent_group_alignment, retired_silent_ids = _silent_group_alignment(silent_entries, silent_scan_entries)
    _raise_silent_drifts(_fixed_silent_drifts(silent_entries, silent_scan_entries))
    refreshed_silent = []
    removed_silent_ids: Set[str] = set()
    for entry in silent_entries:
        entry_id = entry["id"]
        if entry["status"] == "fixed" and not is_startup_scope_path(entry["path"]):
            removed_silent_ids.add(entry_id)
            continue
        if entry_id in retired_silent_ids:
            removed_silent_ids.add(entry_id)
            continue
        matched_entry = silent_group_alignment.get(entry_id)
        if matched_entry is None:
            matched_entry = silent_scan.get(silent_entry_key(entry))
            if matched_entry is None:
                if _silent_refresh_group_key(entry) in silent_scan_groups:
                    raise QualityGateError(f"静默回退条目已无法通过当前扫描对齐：{entry_id}")
                removed_silent_ids.add(entry_id)
                continue
            rejection = _silent_realign_rejection(entry, matched_entry)
            if rejection is not None:
                raise QualityGateError(f"静默回退条目自动对齐被拒绝：{entry_id} {rejection}")
        refreshed_silent.append(build_silent_entry(matched_entry, source=entry["source"], existing=entry))

    removed_accepted_ids = removed_silent_ids & accepted_entry_ids
    if removed_accepted_ids:
        raise QualityGateError(
            f"静默回退条目已达成退出条件但仍被 accepted_risks 引用，请先显式复核风险：{sorted(removed_accepted_ids)}"
        )

    next_ledger = {
        **ledger,
        "oversize_allowlist": refreshed_oversize,
        "complexity_allowlist": refreshed_complexity,
        "silent_fallback": {"scope": list(STARTUP_SCOPE_PATTERNS), "entries": refreshed_silent},
    }
    return finalize_ledger_update(next_ledger, current=ledger)


def set_entry_fields(
    repo_root: str, ledger: Dict[str, Any], entry_id: str, updates: Dict[str, Optional[str]]
) -> Dict[str, Any]:
    if entry_id not in collect_main_entry_ids(ledger):
        raise QualityGateError(f"未找到主条目：{entry_id}")
    non_null_updates = {key: value for key, value in updates.items() if value is not None}

    def updated(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [{**entry, **non_null_updates} if entry["id"] == entry_id else entry for entry in entries]

    next_ledger = {
        **ledger,
        "oversize_allowlist": updated(ledger["oversize_allowlist"]),
        "complexity_allowlist": updated(ledger["complexity_allowlist"]),
        "silent_fallback": {**ledger["silent_fallback"], "entries": updated(ledger["silent_fallback"]["entries"])},
    }
    if updates.get("status") == "fixed":
        _reject_fixed_tracked_entries_still_current(repo_root, next_ledger)
    return finalize_ledger_update(next_ledger, current=ledger)


def upsert_risk(
    ledger: Dict[str, Any],
    risk_id: str,
    entry_ids: List[str],
    owner: str,
    reason: str,
    review_after: str,
    exit_condition: str,
    notes: Optional[str] = None,
) -> Dict[str, Any]:
    """新增或整条覆盖同 id 风险（sort_ledger 按 id 排序）；悬空的 entry_ids 由 finalize_ledger_update 的准入拒绝。"""
    risk: Dict[str, Any] = {
        "id": risk_id,
        "entry_ids": entry_ids,
        "owner": owner,
        "reason": reason,
        "review_after": review_after,
        "exit_condition": exit_condition,
    }
    if notes is not None:
        risk["notes"] = notes
    accepted_risks = [current for current in ledger["accepted_risks"] if current["id"] != risk_id] + [risk]
    next_ledger = {**ledger, "accepted_risks": accepted_risks}
    return finalize_ledger_update(next_ledger, current=ledger)


def delete_risk(ledger: Dict[str, Any], risk_id: str) -> Dict[str, Any]:
    accepted_risks = ledger["accepted_risks"]
    new_risks = [risk for risk in accepted_risks if risk["id"] != risk_id]
    if len(new_risks) == len(accepted_risks):
        raise QualityGateError(f"未找到 accepted_risks 条目：{risk_id}")
    next_ledger = {**ledger, "accepted_risks": new_risks}
    return finalize_ledger_update(next_ledger, current=ledger)


DRIFT_REPORT_LIMIT = 10
_UNREVIEWED_HANDLER_PRESCRIPTION = (
    "删掉宽泛吞错、改捕实际会抛出的精确异常；只有启动链里复核确属受控边界的处理器，"
    "才用 scripts/sync_debt_ledger.py refresh --mode scan-startup-baseline 登记或重建登记",
    "禁止把 try/except 拆迁到下层 helper、改成 .get()/or 默认值，或不复核就刷台账、手改台账 JSON 迎合扫描",
)
# 静默回退漂移类别 -> (源头修法, 禁止修法)。
_SILENT_DRIFT_PRESCRIPTIONS: Dict[str, Tuple[str, str]] = {
    "fixed still in scan": (
        "删掉该函数里仍被命中的宽泛吞错后再标 fixed；还没修完的用 scripts/sync_debt_ledger.py set-entry-fields 把 status 改回 open",
        "禁止删台账条目、改 symbol，或把吞错挪进别的函数来保住 fixed",
    ),
    "missing_in_ledger": _UNREVIEWED_HANDLER_PRESCRIPTION,
    "missing_in_scan": (
        "处理器已删除或已收窄：用 scripts/sync_debt_ledger.py refresh --mode refresh-auto-fields 让条目退出台账，被 accepted_risks 引用的先显式复核风险",
        "禁止为保住台账条目把吞错写回，或手改条目的 path / symbol / except_ordinal 去对齐别的处理器",
    ),
    "handler content drift": _UNREVIEWED_HANDLER_PRESCRIPTION,
    "fallback_kind drift": _UNREVIEWED_HANDLER_PRESCRIPTION,
}
# 一条漂移：(扫描条目或台账条目, 漂移类别, 事实细节)；两种条目都带 path / line_start。
_SilentDrift = Tuple[Dict[str, Any], str, str]


def _raise_silent_drifts(drifts: Sequence[_SilentDrift]) -> None:
    """按业务键稳定排序（同键保持检查顺序），截前 DRIFT_REPORT_LIMIT 条四段处方行一次报出。"""
    ordered = sorted(drifts, key=lambda drift: silent_entry_key(drift[0]))[:DRIFT_REPORT_LIMIT]
    if ordered:
        raise QualityGateError(
            "\n".join(
                f"[SF-DRIFT] {entry['path']}:{entry['line_start']}｜事实：{kind}：{detail}"
                f"｜源头修法：{_SILENT_DRIFT_PRESCRIPTIONS[kind][0]}｜禁止修法：{_SILENT_DRIFT_PRESCRIPTIONS[kind][1]}"
                for entry, kind, detail in ordered
            )
        )


def _fixed_silent_drifts(
    ledger_entries: Sequence[Dict[str, Any]], scan_entries: Sequence[Dict[str, Any]]
) -> List[_SilentDrift]:
    """台账标为 fixed 的条目所在函数（path + symbol）仍被当前扫描命中。"""
    scan_groups = {_silent_refresh_group_key(entry) for entry in scan_entries}
    return [
        (
            entry,
            "fixed still in scan",
            f"治理台账把 {entry['id']} 标为 fixed，但函数 {entry['symbol']} 里仍有静默回退被当前扫描命中",
        )
        for entry in ledger_entries
        if entry["status"] == "fixed" and _silent_refresh_group_key(entry) in scan_groups
    ]


def reconcile_silent_entries(
    scan_entries: Sequence[Dict[str, Any]],
    ledger_entries: Sequence[Dict[str, Any]],
) -> None:
    """静默回退扫描与治理台账的唯一对账，依次查 fixed 复活、未登记、已消失、处理器内容与分类。

    启动链全部处理器和其他治理文件的静默吞错共用同一范围视图。
    """
    scan_by_key = {silent_entry_key(entry): entry for entry in scan_entries}
    active_by_key = {silent_entry_key(entry): entry for entry in ledger_entries if entry["status"] != "fixed"}
    drifts = _fixed_silent_drifts(ledger_entries, scan_entries)
    for key in scan_by_key.keys() - active_by_key.keys():
        drifts.append(
            (scan_by_key[key], "missing_in_ledger", f"当前扫描出的静默回退 {scan_by_key[key]['id']} 没有登记在治理台账")
        )
    for key, stored in active_by_key.items():
        current = scan_by_key.get(key)
        if current is None:
            drifts.append((stored, "missing_in_scan", f"治理台账登记的静默回退 {stored['id']} 在当前扫描里已不存在"))
        elif not silent_entry_content_equal(current, stored):
            drifts.append((current, "handler content drift", f"{stored['id']} 的处理器内容与台账登记不一致"))
        elif current["fallback_kind"] != stored["fallback_kind"]:
            drifts.append(
                (
                    current,
                    "fallback_kind drift",
                    f"{stored['id']} 当前分类为 {current['fallback_kind']}，台账登记为 {stored['fallback_kind']}",
                )
            )
    _raise_silent_drifts(drifts)


def _raise_unregistered_startup_size_or_complexity(
    startup_oversize_by_path: Dict[str, Dict[str, Any]],
    registered_oversize_paths: Set[str],
    startup_complexity_map: Dict[str, Dict[str, Any]],
    registered_complexity_keys: Set[str],
) -> None:
    violations: List[str] = []
    for path in sorted(startup_oversize_by_path.keys() - registered_oversize_paths):
        current_value = startup_oversize_by_path[path]["current_value"]
        violations.append(
            f"[STARTUP-OVERSIZE] {path}｜事实：启动冻结域文件共 {current_value} 行，"
            f"超过上限 {FILE_SIZE_LIMIT} 行且未登记在治理台账"
            f"｜源头修法：按职责拆分模块将文件降到 {FILE_SIZE_LIMIT} 行及以下，"
            "或将非启动辅助代码移出 web/bootstrap/"
            "｜禁止修法：禁止未复核直接跑 scan-startup-baseline 吸收、手改台账 JSON，"
            "或把超长逻辑原样搬进新包装壳掩盖问题"
        )
    for key in sorted(startup_complexity_map.keys() - registered_complexity_keys):
        item = startup_complexity_map[key]
        violations.append(
            f"[STARTUP-COMPLEXITY] {item['path']}::{item['symbol']}｜事实：启动冻结域符号圈复杂度 "
            f"{item['current_value']} 超过阈值 {COMPLEXITY_THRESHOLD} 且未登记在治理台账"
            f"｜源头修法：按阶段拆解分支与职责，将圈复杂度降到 {COMPLEXITY_THRESHOLD} 及以下"
            "｜禁止修法：禁止未复核直接跑 scan-startup-baseline 吸收、手改台账 JSON，"
            "或把分支原样搬进新 helper/兜底壳掩盖复杂度"
        )
    if violations:
        raise QualityGateError("\n".join(violations))


def validate_ledger_against_current_scan(repo_root: str, ledger: Dict[str, Any]) -> Dict[str, Any]:
    """把已准入台账与当前扫描逐条对账；静默回退与超长/复杂度都对齐后才校验启动链样本。

    ledger 必须来自 load_ledger（已经过 validate_ledger 准入）；唯一生产调用者是
    scripts/sync_debt_ledger.py 的 check 子命令。
    """
    silent_entries = ledger["silent_fallback"]["entries"]
    scan_paths = collect_quality_rule_files(repo_root) + _existing_ledger_paths(repo_root, silent_entries)
    silent_scan = architecture_silent_scan_entries(repo_root, scan_paths)
    startup_scan_entries = [entry for entry in silent_scan if is_startup_scope_path(entry["path"])]
    reconcile_silent_entries(silent_scan, silent_entries)

    oversize_entries = ledger["oversize_allowlist"]
    complexity_entries = ledger["complexity_allowlist"]

    startup_paths = collect_startup_scope_files(repo_root)
    startup_path_set = set(startup_paths)
    startup_scan = _cached_architecture_aggregate(repo_root, startup_paths, ("complexity",))
    startup_oversize_by_path = {item["path"]: item for item in startup_scan["oversize_entries"]}
    startup_complexity_map = startup_scan["complexity_map"]

    _raise_unregistered_startup_size_or_complexity(
        startup_oversize_by_path,
        {oversize_entry_key(entry) for entry in oversize_entries},
        startup_complexity_map,
        {complexity_entry_key(entry) for entry in complexity_entries},
    )

    line_counts = _cached_file_line_counts(repo_root, [entry["path"] for entry in oversize_entries])
    for entry in oversize_entries:
        current_value = line_counts[entry["path"]]
        if current_value > FILE_SIZE_LIMIT:
            _reject_fixed_entry(entry, "超长文件")
        if current_value != entry["current_value"]:
            raise QualityGateError(f"oversize 条目 current_value 与当前扫描不一致：{entry['id']}")

    non_startup_complexity_paths = [
        entry["path"] for entry in complexity_entries if entry["path"] not in startup_path_set
    ]
    complexity_scan = dict(startup_complexity_map)
    if non_startup_complexity_paths:
        complexity_scan.update(_cached_complexity_scan_map(repo_root, non_startup_complexity_paths))
    for entry in complexity_entries:
        key = complexity_entry_key(entry)
        if key not in complexity_scan:
            raise QualityGateError(f"复杂度条目无法通过当前扫描定位：{entry['id']}")
        current_value = complexity_scan[key]["current_value"]
        _reject_fixed_entry(entry, "复杂度")
        if current_value != entry["current_value"]:
            raise QualityGateError(f"复杂度条目 current_value 与当前扫描不一致：{entry['id']}")
    return {"samples": validate_startup_samples(startup_scan_entries)}


def _cached_architecture_aggregate(
    repo_root: str,
    paths: Sequence[str],
    fact_kinds: Sequence[str],
    include_all_complexity: bool = False,
) -> Dict[str, Any]:
    return aggregate_architecture_scan(
        scan_files_with_cache(repo_root, paths, fact_kinds=fact_kinds),
        include_all_complexity=include_all_complexity,
    )


def _cached_file_line_counts(repo_root: str, paths: Sequence[str]) -> Dict[str, int]:
    return {fact["path"]: fact["line_count"] for fact in scan_files_with_cache(repo_root, paths, fact_kinds=())}


def _cached_complexity_scan_map(
    repo_root: str, paths: Sequence[str], include_all: bool = False
) -> Dict[str, Dict[str, Any]]:
    return _cached_architecture_aggregate(repo_root, paths, ("complexity",), include_all_complexity=include_all)[
        "complexity_map"
    ]


def _existing_ledger_paths(repo_root: str, entries: Sequence[Dict[str, Any]]) -> List[str]:
    """台账条目登记的、仍在磁盘上的文件；整文件删除的条目不送扫描，按“处理器已不在扫描里”对账或退出。"""
    return sorted(path for path in {entry["path"] for entry in entries} if os.path.isfile(repo_abs(repo_root, path)))


def architecture_silent_scan_entries(repo_root: str, paths: Sequence[str]) -> List[Dict[str, Any]]:
    """静默回退门禁的唯一范围视图：台账 check、refresh-auto-fields 与 `quality_gate_scan --strict`
    都拿它与台账比较，各自只决定扫描哪些文件。

    启动链范围保留全部分类的扫描结果；非启动链范围当前只续管旧
    `tests/gate_meta/test_architecture_fitness.py` 计数器迁移而来的遗留静默吞异常命中，一律按
    `silent_swallow` 计，不据此把 `silent_default_fallback` / `observable_degrade` 扩展为全仓新增门禁。
    """
    entries = []
    for entry in _cached_architecture_aggregate(repo_root, paths, ("silent",))["silent_fallback_entries"]:
        if is_startup_scope_path(entry["path"]):
            entries.append(entry)
        elif entry["legacy_swallow_hit"]:
            entries.append({**entry, "fallback_kind": "silent_swallow"})
    return entries
