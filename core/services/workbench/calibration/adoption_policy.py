"""Service-side rulings over calibration adoption storage facts; the repository only reads and writes."""

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.process.template_hours import ProcessTemplateHours

from .facts import to_calibration_template


def require_template(repo, template_operation_ref):
    row = repo.template(template_operation_ref)
    if row is None:
        raise WorkbenchCommandRejected("entity_not_found", "这道工艺模板已失效或不存在，请刷新后重新选择。", 404)
    template = {key: value for key, value in row.items() if key != "part_name"}
    cal_template = to_calibration_template(
        {
            **row,
            "operation_ref": row["template_operation_ref"],
            "revision": row["template_revision"],
        }
    )
    return template, cal_template


def adopt_checked_quota(repo, template, unit_us: int):
    """Use the shared current-template hours writer in the adoption transaction to set the template's unit time to
    ``unit_us`` microseconds; template hours confirmation stays unchanged because valid adoption only revises an
    already-confirmed non-null quota to a non-null quota."""
    changed = ProcessTemplateHours(repo.conn).revise_current(template, {"unit_us": unit_us})
    revision = template["template_revision"] + int(changed)
    return {
        **template,
        "unit_us": unit_us,
        "template_revision": revision,
        "hours_confirmed_at": template["hours_confirmed_at"],
    }
