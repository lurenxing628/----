"""Generate a new batch's operations from its part's process template, in the creating transaction.

Form and file-import creation generate operations right after writing the batch heads when the part's process is
settled (its hours stamp, the one conclusion that every operation's source and hours are complete on a non-empty
route); copies and splits clone their source's operations instead and never come here.
"""

from collections import defaultdict
from typing import Any, Dict, List, Mapping, Sequence, Tuple

from core.models.workbench_command import WorkbenchCommandOutcome
from core.services.process.workflow_state import project_part_workflow
from core.services.scheduler.template_lineage import TemplateCopyTarget, TemplateLineageWriter
from data.repositories.workbench_batch_entry_repo import WorkbenchBatchEntryRepository

from .service import BatchChange, WorkbenchBatchService

#: 零件工艺卡在哪一段（``project_part_workflow`` 的 ``stage``）的界面说法。
WORKFLOW_STAGE_LABELS = {"route": "工艺路线", "source": "工序归属", "hours": "工时定额"}
OPERATIONS_NOT_GENERATED = {
    "code": "operations_not_generated",
    "message": "零件工艺还没齐，批次已建好；工艺齐了以后到批次列表点「批量生成工序」。",
}


def generate_template_operations(conn, targets: Sequence[Tuple[str, str]]) -> Dict[str, int]:
    """``targets`` 是 ``(批次号, 图号)``，调用方已认定这些零件的工艺已齐（表单与导入由 ``create_batches`` 按零件行筛出，
    批量生成由同一套分组的第一组给出），这里不再判。一次读出全部零件的现用模板工序、外协组与模板身份，一次准备全部模板
    再按零件分组，最后一次写入全部批次的新工序与出生血缘。返回每个批次生成的道数。调用方持有写事务。"""
    if not targets:
        return {}
    tables = WorkbenchBatchEntryRepository(conn).template_tables({part_no for _batch_id, part_no in targets})
    writer = TemplateLineageWriter(conn)
    prepared: Dict[str, List[Any]] = defaultdict(list)
    for template in writer.prepare_templates(tables["PartOperations"], facts=tables,
                                             groups={row["group_id"]: row for row in tables["ExternalGroups"]}):
        prepared[template.row["part_no"]].append(template)
    writer.copy_prepared_templates([TemplateCopyTarget(batch_id, prepared[part_no]) for batch_id, part_no in targets])
    return {batch_id: len(prepared[part_no]) for batch_id, part_no in targets}


def create_batches(
    service: WorkbenchBatchService, creations: Sequence[Tuple[BatchChange, Mapping[str, Any]]]
) -> List[WorkbenchCommandOutcome]:
    """表单与文件导入新建批次的组合入口：``creations`` 是 ``prepare_create`` 交出的（建批变更, 零件行）。先写批头，再给
    零件工艺已齐的那些按模板生成工序。回执每项带 ``operation_count``；零件工艺未齐的项只建了批次，生成 0 道，带
    ``operations_not_generated`` 提醒。"""
    outcomes = service.apply_prepared_many([change for change, _part in creations])
    ready = [project_part_workflow(part)["ready"] for _change, part in creations]
    counts = generate_template_operations(service.conn, [
        (change.business_code, part["part_no"]) for (change, part), settled in zip(creations, ready) if settled])
    for (change, _part), outcome, settled in zip(creations, outcomes, ready):
        outcome.data["operation_count"] = counts[change.business_code] if settled else 0
        if not settled:
            outcome.warnings.append(OPERATIONS_NOT_GENERATED)
    return outcomes
