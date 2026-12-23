"""报工文件导入的目标集：按文件里的工序永久编号找这道工序在当前正式计划里的在用任务，不看页面筛选。

文件每行带下载时那一版的任务编号与工序永久编号。导入先按任务编号点查它所在那一版冻结的排程行（核对文件身份用），
再按这些行的工序批量点查当前在用任务（新报工记到它和当前正式计划），只为空单号行的工序读报工历史、建内容索引。
与页面读取共用调用方的读快照与台账（``FieldWorkspaceService.read_snapshot``），不另开读快照、不另建台账。
"""

from dataclasses import dataclass
from typing import AbstractSet, Any, Dict, List, Mapping, Sequence, Tuple

from core.models.workbench_execution import ExecutionProjection
from core.services.execution.ledger_reader import ExecutionLedgerReadScope, project_loaded_operation
from core.services.execution.projection import generated_report_content_index
from data.repositories.workbench_field_query_repo import WorkbenchFieldQueryRepository

ContentIndex = Tuple[Dict[Tuple[Any, ...], List[str]], Dict[str, Dict[str, Any]]]


@dataclass(frozen=True)
class FieldFileTargets:
    """``sources``：文件里每个找得到的任务编号所在那一版冻结的排程行；``current_tasks``：这些行的工序在当前正式计划里
    的在用任务编号，工序已撤出、删除或结案退出（没有在用任务）时不在里面；``content_indexes``：空单号行的工序当前有效
    报工里由空单号生成的单号内容索引与表头（``generated_report_content_index``），按工序；``before_projections``：
    认领空单号时已算好的同快照批前投影，供后续模拟复用不再二次投影。"""

    sources: Mapping[str, Mapping[str, Any]]
    current_tasks: Mapping[str, str]
    content_indexes: Mapping[str, ContentIndex]
    before_projections: Mapping[str, ExecutionProjection]


class FieldFileCohortService:
    def __init__(self, ledger):
        self.ledger = ledger
        self.queries = WorkbenchFieldQueryRepository(ledger.conn)

    def targets(
        self,
        ledger_scope: ExecutionLedgerReadScope,
        *,
        task_refs: Sequence[str],
        blank_number_task_refs: AbstractSet[str],
    ) -> FieldFileTargets:
        """``task_refs`` 是待核对行的任务编号，``blank_number_task_refs`` 是其中空单号行的任务编号。"""
        sources = self.queries.file_source_tasks(task_refs) if task_refs else {}
        operations = list(dict.fromkeys(row["operation_ref"] for row in sources.values()))
        current = self.ledger.current_task_map(ledger_scope, operations)
        blank_operations = list(
            dict.fromkeys(
                sources[ref]["operation_ref"] for ref in task_refs if ref in blank_number_task_refs and ref in sources
            )
        )
        content_indexes, before_projections = self._content_indexes(ledger_scope, blank_operations)
        return FieldFileTargets(
            sources=sources,
            current_tasks={ref: row["task_ref"] for ref, row in current.items()},
            content_indexes=content_indexes,
            before_projections=before_projections,
        )

    def _content_indexes(
        self, ledger_scope: ExecutionLedgerReadScope, operations: List[str]
    ) -> Tuple[Dict[str, ContentIndex], Dict[str, ExecutionProjection]]:
        """空单号认领只看报工本身，不对照任何一版的任务：带历史装载这些工序，按投影出的有效报工建内容索引并交付批前投影。"""
        if not operations:
            return {}, {}
        facts = self.ledger.load(ledger_scope, operations, include_history=True)
        projections = {ref: project_loaded_operation(facts, ref) for ref in operations}
        content_facts = {
            "active_reports": {
                ref: [facts["reports"][ref][report.report_ref][-1] for report in projection.reports]
                for ref, projection in projections.items()
            },
            "projections": projections,
        }
        return {ref: generated_report_content_index(content_facts, ref) for ref in operations}, projections
