"""范围外报工的唯一装载口径：排产准备与试调核对都按它找出、读出实际占用可能伸进某一时刻之后的非外协工序。"""

from typing import Any, Dict, Iterable, List, Tuple

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_OPERATIONS
from core.services.execution.ledger_reader import (
    AdmittedExecutionProjections,
    ExecutionLedgerReadScope,
    project_loaded_fact_map,
)


def reported_since(
    ledger: ExecutionLedgerReadScope,
    since: str,
    *,
    exclude_refs: Iterable[str],
    scene: str,
) -> List[str]:
    """有一条未撤销报工缺完工时间、或在 ``since`` 之后才完工的范围外非外协工序编号（按编号排序），并按保护上限把关。

    查询走 ``idx_wb_exec_reports_active_end`` 部分覆盖索引与 SQL 过滤，不读 ``WorkbenchProductionReports`` 整表；
    ``since`` 是准入过的工厂本地时间（``YYYY-MM-DDTHH:MM:SS``）。外协工序不占本厂设备人员，既不在 SQL 返回也不计入上限。
    """
    refs = ledger.reader.repo.internal_operations_reported_since(
        since, exclude_refs=exclude_refs, limit=MAX_WINDOW_OPERATIONS + 1
    )
    require_protection_window(len(refs), scene)
    return refs


def require_protection_window(count: int, scene: str) -> None:
    """真实执行保护范围的唯一上限：``count`` 道工序超过 ``MAX_WINDOW_OPERATIONS`` 就整次拒绝，不截断范围外占用。
    ``scene`` 是提示里的场景（“排产”“试调”）。"""
    if count > MAX_WINDOW_OPERATIONS:
        raise WorkbenchCommandRejected(
            "query_too_large",
            f"{scene}要核对的真实执行保护范围超过{MAX_WINDOW_OPERATIONS}道工序，范围外占用没有截断，这次{scene}没有继续。",
            413,
        )


def load_execution(
    ledger: ExecutionLedgerReadScope, refs: Iterable[str]
) -> Tuple[AdmittedExecutionProjections, Dict[str, Dict[str, Any]]]:
    """在调用方的台账快照里读一次 ``refs`` 的有效报工：(按工序索引的执行投影, 台账工序行)。"""
    loaded = ledger.reader.load(ledger, sorted(refs), include_history=False)
    return project_loaded_fact_map(loaded), loaded["operations"]
