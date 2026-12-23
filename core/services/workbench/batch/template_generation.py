"""Generate a new batch's operations from its part's process template, in the creating transaction.

Form and file-import creation generate operations right after writing the batch heads when the part's process is
settled (its hours stamp, the one conclusion that every operation's source and hours are complete on a non-empty
route); copies and splits clone their source's operations instead and never come here.
"""

from collections import defaultdict
from typing import Any, Dict, List, Mapping, Sequence, Tuple, cast

from core.models.batch import Batch
from core.models.duration import total_internal_demand_us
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


def require_template_demand(templates: Sequence[Mapping[str, Any]], quantity: int) -> None:
    """按批次数量 ``quantity`` 给零件现用模板工序 ``templates`` 生成工序之前，核对每道自制工序的总工时上限，超限按数量
    拒收。按模板生成的都是整批工序，目标数量就是批次数量；只有工艺已齐的零件才生成，工时章保证自制工序的换型、单件
    工时都已填。表单与文件新建（预检与确认）、批量生成（预检；确认由写票指纹守卫）与按工艺更新工序共用这一道。"""
    for row in templates:
        if row["source"] == "internal":
            total_internal_demand_us(
                row["setup_us"],
                row["unit_us"],
                quantity,
                field="fields.quantity",
                subject="零件工艺第 " + str(row["seq"]) + " 道（" + row["op_type_name"] + "）",
            )


def templates_by_part(rows: Sequence[Mapping[str, Any]]) -> Dict[str, List[Mapping[str, Any]]]:
    """现用模板工序行（``status='active'``）按图号分组（``require_template_demand`` 的输入）；没读模板的图号是空表。
    清除重导预检的整表快照含已软删的模板工序（工时可能未填），只收现用行。"""
    grouped: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        if row["status"] == "active":
            grouped[row["part_no"]].append(row)
    return grouped


class TemplateGeneration:
    """按 ``tables``（与 ``template_tables`` 同形：现用模板工序、外协组与模板身份）一次准备全部模板再按图号分组；调用方
    已认定要生成的零件工艺已齐（表单与导入由 ``create_batches`` 按零件行筛出，批量生成由同一套分组的第一组给出）。
    ``write`` 一次写入全部批次的新工序与出生血缘。调用方持有写事务。"""

    def __init__(self, conn, tables: Mapping[str, Any]):
        self._writer = TemplateLineageWriter(conn)
        self._prepared: Dict[str, List[Any]] = defaultdict(list)
        for template in self._writer.prepare_templates(
            tables["PartOperations"], facts=tables, groups={row["group_id"]: row for row in tables["ExternalGroups"]}
        ):
            self._prepared[template.row["part_no"]].append(template)

    def write(self, targets: Sequence[Tuple[str, str]]) -> Dict[str, int]:
        """``targets`` 是 ``(批次号, 图号)``；返回每个批次生成的道数。"""
        self._writer.copy_prepared_templates(
            [TemplateCopyTarget(batch_id, self._prepared[part_no]) for batch_id, part_no in targets]
        )
        return {batch_id: len(self._prepared[part_no]) for batch_id, part_no in targets}


def create_batches(
    service: WorkbenchBatchService, creations: Sequence[Tuple[BatchChange, Mapping[str, Any]]]
) -> List[WorkbenchCommandOutcome]:
    """表单与文件导入新建批次的组合入口：``creations`` 是 ``prepare_create`` 交出的（建批变更, 零件行）。零件工艺已齐的
    那些先读出模板、按各自数量核对总工时上限（``require_template_demand``，超限时还没写批头），再写批头并按模板
    生成工序。回执每项带 ``operation_count``；零件工艺未齐的项只建了批次，生成 0 道，带 ``operations_not_generated``
    提醒。"""
    ready = [project_part_workflow(part)["ready"] for _change, part in creations]
    generated = [(change, part) for (change, part), settled in zip(creations, ready) if settled]
    tables = WorkbenchBatchEntryRepository(service.conn).template_tables(
        {part["part_no"] for _change, part in generated}
    )
    templates = templates_by_part(tables["PartOperations"])
    for change, part in generated:
        require_template_demand(templates[part["part_no"]], cast(Batch, change.created).quantity)
    outcomes = service.apply_prepared_many([change for change, _part in creations])
    counts = TemplateGeneration(service.conn, tables).write(
        [(change.business_code, part["part_no"]) for change, part in generated]
    )
    for (change, _part), outcome, settled in zip(creations, outcomes, ready):
        outcome.data["operation_count"] = counts[change.business_code] if settled else 0
        if not settled:
            outcome.warnings.append(OPERATIONS_NOT_GENERATED)
    return outcomes
