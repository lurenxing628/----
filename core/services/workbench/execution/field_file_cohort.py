"""报工文件导入的目标集：按文件里的工序永久编号找这道工序在当前正式计划里的在用任务，不看页面筛选。

文件每行带下载时那一版的任务编号与工序永久编号。导入先按任务编号点查它所在那一版冻结的排程行（核对文件身份用），
再按这些行的工序批量点查当前在用任务（新报工记到它和当前正式计划）。
与页面读取共用调用方的读快照与台账（``FieldWorkspaceService.read_snapshot``），不另开读快照、不另建台账。
"""

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from core.services.execution.ledger_reader import ExecutionLedgerReadScope
from data.repositories.workbench_field_query_repo import WorkbenchFieldQueryRepository


@dataclass(frozen=True)
class FieldFileTargets:
    """``sources``：文件里每个找得到的任务编号所在那一版冻结的排程行；``current_tasks``：这些行的工序在当前正式计划里
    的在用任务编号，工序已撤出、删除或结案退出（没有在用任务）时不在里面。"""

    sources: Mapping[str, Mapping[str, Any]]
    current_tasks: Mapping[str, str]


class FieldFileCohortService:
    def __init__(self, ledger):
        self.ledger = ledger
        self.queries = WorkbenchFieldQueryRepository(ledger.conn)

    def targets(
        self,
        ledger_scope: ExecutionLedgerReadScope,
        *,
        task_refs: Sequence[str],
    ) -> FieldFileTargets:
        """``task_refs`` 是待核对行的任务编号。"""
        sources = self.queries.file_source_tasks(task_refs) if task_refs else {}
        operations = list(dict.fromkeys(row["operation_ref"] for row in sources.values()))
        current = self.ledger.current_task_map(ledger_scope, operations)
        return FieldFileTargets(
            sources=sources,
            current_tasks={ref: row["task_ref"] for ref, row in current.items()},
        )
