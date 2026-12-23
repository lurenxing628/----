"""Service-side rulings over calibration adoption storage facts; the repository only reads and writes."""

from datetime import datetime

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.process.template_hours import ProcessTemplateHours
from core.services.process.workflow_settlement import settle_part_workflows

from .facts import to_calibration_template


def require_template(repo, template_operation_ref):
    row = repo.template(template_operation_ref)
    if row is None:
        raise WorkbenchCommandRejected(
            "entity_not_found", "模板永久引用已失效或不存在，不能按图号和序号重新绑定。", 404
        )
    template = {key: value for key, value in row.items() if key != "part_name"}
    cal_template = to_calibration_template(
        {
            **row,
            "operation_ref": row["template_operation_ref"],
            "revision": row["template_revision"],
        }
    )
    return template, cal_template


def adopt_checked_quota(repo, template, unit_us: int, *, now: datetime):
    """Use the shared current-template hours writer in the adoption transaction to set the template's unit time to
    ``unit_us`` microseconds, then settle workflow stamps."""
    changed = ProcessTemplateHours(repo.conn).revise_current(template, {"unit_us": unit_us})
    settled = settle_part_workflows(repo.conn, [template["part_no"]], now=now)
    revision = template["template_revision"] + int(changed)
    return {
        **template,
        "unit_us": unit_us,
        "template_revision": revision,
        "hours_confirmed_at": settled[template["part_no"]].operations[template["id"]]["hours_confirmed_at"],
    }
