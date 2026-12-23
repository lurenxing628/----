"""一次扫描共享文件快照，按调用方需要收集台账事实。"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Sequence

from .quality_gate_ledger import entry_sort_key
from .quality_gate_scan_primitives import ScanContext, complexity_scan_map, scan_silent_fallback_entries
from .quality_gate_shared import COMPLEXITY_THRESHOLD, FILE_SIZE_LIMIT


def scan_files_with_cache(repo_root: str, paths: Sequence[str], fact_kinds: Sequence[str]) -> List[Dict[str, Any]]:
    """对 repo_root 下给定路径直扫并返回 facts；同一路径可能被调用方重复传入，这里只扫一次。"""
    context = ScanContext(repo_root)
    scan_silent = "silent" in fact_kinds
    scan_complexity = "complexity" in fact_kinds
    return [
        {
            "path": rel_path,
            "line_count": len(context.source_lines(rel_path)),
            "silent_fallback_entries": scan_silent_fallback_entries(rel_path, context=context) if scan_silent else [],
            "complexity_by_key": complexity_scan_map(rel_path, context=context) if scan_complexity else {},
        }
        for rel_path in sorted(set(paths))
    ]


def aggregate_architecture_scan(
    file_facts: Sequence[Mapping[str, Any]],
    *,
    include_all_complexity: bool = False,
) -> Dict[str, Any]:
    silent_entries: List[Dict[str, Any]] = []
    oversize_entries: List[Dict[str, Any]] = []
    complexity_map: Dict[str, Dict[str, Any]] = {}

    for fact in file_facts:
        path = fact["path"]
        silent_entries.extend(fact["silent_fallback_entries"])

        line_count = fact["line_count"]
        if line_count > FILE_SIZE_LIMIT:
            oversize_entries.append({"path": path, "current_value": line_count})

        # 默认只保留超阈值块；include_all 供需要区分“已退出”与“找不到”的调用方。
        complexity_map.update(
            (key, block)
            for key, block in fact["complexity_by_key"].items()
            if include_all_complexity or block["current_value"] > COMPLEXITY_THRESHOLD
        )

    silent_entries = sorted(silent_entries, key=entry_sort_key)
    return {
        "silent_fallback_entries": silent_entries,
        "oversize_entries": oversize_entries,
        "complexity_map": complexity_map,
    }


__all__ = [
    "aggregate_architecture_scan",
    "scan_files_with_cache",
]
