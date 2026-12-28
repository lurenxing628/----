"""Explicit registration hook; the main integrator owns enabling this slice."""

from flask import current_app, g

from core.models.workbench_calibration import MAX_RESPONSE_BYTES
from core.services.workbench.calibration.adoption import WorkbenchCalibrationAdoptionService
from core.shared.key_sets import keys_conform
from web.api_responses import json_response, query_success
from web.runtime_host import wall_clock

from .api_responses import api_endpoint
from .read_budget import PLAN_READ_SLOTS
from .request_json import BodyTexts, command_body, read_json_body, rejecter
from .write_context import admit_preview, retain_preview


def _service():
    return WorkbenchCalibrationAdoptionService(
        g.db,
        integration_enabled=current_app.config.get("WORKBENCH_CALIBRATION_ADOPTION_ENABLED") is True,
        preview_retainer=retain_preview,
        preview_admitter=admit_preview,
        clock=wall_clock(current_app),
        admission=PLAN_READ_SLOTS.slot,
    )


_REJECTED = "提交的内容不完整或有多余项，还没有采用。请刷新页面后重新填写。"
_BODY = BodyTexts(transport=_REJECTED, malformed=_REJECTED, incomplete=_REJECTED)


@api_endpoint
def calibration_adoption_preview(suggestion_ref):
    if not keys_conform(read_json_body(_BODY), ()):
        rejecter(_REJECTED)()
    data = _service().preview(suggestion_ref)
    # 采用预览靠进程内存预检句柄与确定性摘要防并发，无读快照绑定。
    return query_success(
        data,
        data["generated_at"],
        byte_limit=MAX_RESPONSE_BYTES,
        too_large_message="这次要读的采用明细超过 8 MB，还没有采用。请缩小范围后重试。",
    )


@api_endpoint
def calibration_adoption_confirm(suggestion_ref):
    value = command_body(_BODY)
    result = _service().confirm(suggestion_ref, value["request_key"], value["input"])
    return json_response(result)


def register_calibration_adoption_routes(bp):
    base = "/api/workbench/v1/calibration/<suggestion_ref>"
    bp.add_url_rule(base + "/adopt-preview", view_func=calibration_adoption_preview, methods=["POST"])
    bp.add_url_rule(base + "/adopt", view_func=calibration_adoption_confirm, methods=["POST"])
