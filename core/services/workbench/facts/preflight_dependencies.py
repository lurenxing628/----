"""Explain exclusions over the same route relations used by candidate input."""

from core.models.workbench_preflight import issue


def material_deferred_ids(rows, settings):
    """Only explicit material waits may remain pending in a stage plan.

    Resource gaps, closed operations, invalid material facts and arbitrary
    omissions never acquire the same adoption permission.
    """
    if settings["material_strategy"] != "stage" or settings["ready_check"] is not True:
        return set()
    material_codes = {"material_not_ready", "material_after_window"}
    result = set()
    for row in rows:
        codes = {item["code"] for item in row["issues"]}
        if (row["status"] == "skipped" and codes & material_codes
                and codes <= material_codes | {"predecessor_excluded"}):
            result.add(row["op_id"])
    return result


def predecessor_satisfied(row):
    if row["status"] in ("eligible", "auto_assign_required"):
        return True
    if row["status"] == "protected" and row.get("external_execution_cycle"):
        return True
    return (row["status"] == "protected" and row["execution"]["execution_state"] == "complete"
            and row["execution"]["data_quality"] != "invalid")


def exclude_predecessors(row, predecessors):
    row["predecessor_refs"] = [previous["operation_ref"] for previous in predecessors]
    if row["status"] == "protected":
        return
    for previous in predecessors:
        if not predecessor_satisfied(previous):
            if row["status"] != "blocked":
                row["status"] = "skipped"
            row["issues"].append(issue("predecessor_excluded", "前道工序没有进这次排产，也没有可信的完工记录，后道工序不能跳过它单独排。",
                                       related_operation_ref=previous["operation_ref"], predecessor_sequence=previous["sequence"]))


def link_chain(chain):
    previous = None
    for row in sorted(chain, key=lambda item: item["sequence"]):
        if previous:
            exclude_predecessors(row, [previous])
        previous = row


def link_predecessors(rows, piece_scope) -> None:
    by_id = {row["op_id"]: row for row in rows}
    for work in sorted(piece_scope.operations, key=lambda item: (item.sequence, item.op_id)):
        exclude_predecessors(by_id[work.op_id], [by_id[key] for key in work.predecessor_op_ids])
