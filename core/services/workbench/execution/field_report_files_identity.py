"""The identity columns a field report file carries for each row, and how an imported row is matched by them."""

from core.models.workbench_command import WorkbenchCommandRejected


def operation_label(sequence: int, op_type_name: str) -> str:
    """The 工序 shown for a task: its sequence and the operation type name its plan row froze."""
    return f"{sequence} {op_type_name}"


def identity_values(task):
    return {
        "task_ref": task["task_ref"],
        "operation_scope": "共同工序" if task["piece_id"] is None else "单件",
        "piece_id": task["piece_id"],
        "operation_ref": task["operation_ref"],
    }


def source_operation(row, sources) -> str:
    """The operation an imported row reports on, by its 工序永久编号.

    Its 任务编号 must be one of that operation's tasks in some official version (``sources``: the frozen plan row of
    every task ref in the file); the batch, 工序, scope and piece it carries are checked against that version's own
    row, so renaming the operation type or rescheduling after the file was downloaded rejects nothing."""
    value = row["values"]
    source = sources.get(value["task_ref"])
    if source is None:
        # 任务编号由生成这份文件的数据库在发布正式计划时生成；当前库里没有，说明文件来自别的库，或当前库已恢复到不含该计划任务的更早备份。
        raise WorkbenchCommandRejected(
            "invalid_input",
            "当前数据库找不到这条任务编号（文件可能来自其他库或旧版目录，也可能是当前库"
            "已恢复到不含该计划任务的更早备份）。报工文件只能导回保有该任务的原库，"
            "请按当前正式计划在「现场记录」重新下载模板后再填。",
            422,
        )
    if value["operation_ref"] != source["operation_ref"]:
        raise WorkbenchCommandRejected(
            "invalid_input", "任务编号和工序永久编号对不上，不是同一道工序；请保留模板里预填的编号，不要改。", 422
        )
    expected = identity_values(source)
    if (
        value["batch_id"] != source["batch_id"]
        or value["operation_label"] != operation_label(source["seq"], source["op_type_name"])
        or value["operation_scope"] != expected["operation_scope"]
        or (value["piece_id"] or None) != expected["piece_id"]
    ):
        raise WorkbenchCommandRejected(
            "invalid_input", "任务编号和批次、工序、工序范围或单件编号对不上；请保留模板里预填的编号，不要改。", 422
        )
    return source["operation_ref"]
