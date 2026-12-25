"""死代码扫描用的使用证据：公开引用索引里指向候选强连通分量的环外函数类引用（排除模块变量 LOAD/STORE/DELETE）。"""

from __future__ import annotations

from typing import Dict, FrozenSet, List, Sequence

from .model import FUNCTION_KINDS, CodeRoles, FunctionRecord, UsageEvidence, is_external_to_group
from .reference_index import build_reference_index


def collect_ast_usage(
    repo_root: str,
    records: Dict[str, FunctionRecord],
    rels: Sequence[str],
    roles: CodeRoles,
    *,
    candidate_groups: Sequence[FrozenSet[str]],
) -> Dict[str, List[UsageEvidence]]:
    """解析 rels 列出的文件，只为候选强连通分量收集环外函数类使用证据。"""
    group_of = {qual: group for group in candidate_groups for qual in group}
    index = build_reference_index(repo_root, records, rels, roles, candidate_groups=candidate_groups)
    evidence: Dict[str, List[UsageEvidence]] = {}
    for target, references in index.references.items():
        group = group_of[target]
        items = [
            UsageEvidence(
                target=target,
                source_rel=reference.source_rel,
                line=reference.line,
                kind=reference.kind,
                detail=reference.source_qual,
                origin=reference.origin,
                source_qual=reference.source_qual,
            )
            for reference in references
            if reference.kind in FUNCTION_KINDS and is_external_to_group(reference.source_qual, group)
        ]
        if items:
            evidence[target] = items
    return evidence
