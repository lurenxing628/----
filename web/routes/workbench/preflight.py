"""Scheduling input checks and remembered form input; host owns worker integration."""

from datetime import datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Optional
from uuid import uuid4

from flask import current_app, g, request
from werkzeug.exceptions import HTTPException

from core.errors import AppError
from core.infrastructure.transaction import TransactionManager
from core.models.content import same
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_preflight import default_preflight_date_window
from core.models.workbench_run_job import AdmittedPreflightInput
from core.services.workbench.facts.work_freshness import disposition_semantics, work_scope_text
from core.services.workbench.run.preferences import SchedulingPreferencesService
from core.services.workbench.run.preflight import PREFLIGHT_CHANGED, PreflightService, evaluate_preflight
from core.services.workbench.run.preflight_facts import SelectedBatchMissing
from core.services.workbench.run.preflight_result import project_preflight_public_data
from core.shared.refs import new_ref
from web.api_responses import failure, json_response, query_success

from .api_responses import api_endpoint, domain_failure, rejection_failure
from .request_json import BodyTexts, command_body, read_json_body
from .request_params import current_snapshot_time
from .write_context import admit_preview, retain_preview

if TYPE_CHECKING:
    from core.services.workbench.run.preflight import LoadedPreflight, PreparedPreflight
    from core.services.workbench.run.preflight_facts import LivePreflightFacts

INPUT_SCOPE = "workbench-preflight-input-v1"
_PREFLIGHT_BODY = BodyTexts(
    transport="提交的内容格式不正确，排产检查没有执行。请刷新页面后重新点「开始排产检查」。",
    malformed="提交的内容读不出来，排产检查没有执行。请刷新页面后重新点「开始排产检查」。",
    incomplete="提交的内容格式不正确，排产检查没有执行。请刷新页面后重新点「开始排产检查」。",
)


def _held_semantics(prepared: "PreparedPreflight"):
    return {
        row["operation_ref"]: (held["basis"], held["start"], held["end"])
        for row in prepared.evaluation_rows
        for held in (row["held"],)
        if held is not None
    }


def _preflight_semantics(prepared: "PreparedPreflight"):
    projections = prepared.execution_projections.by_ref
    rows = [{**row, "execution": projections[row["operation_ref"]]} for row in prepared.evaluation_rows]
    semantics = {
        "dispositions": disposition_semantics(rows),
        "held": _held_semantics(prepared),
    }
    blocker_signatures = frozenset(
        (item["code"], item.get("operation_ref"), item.get("batch_ref")) for item in prepared.blockers
    )
    return semantics, blocker_signatures


def _work_scope(prepared: "PreparedPreflight") -> Optional[str]:
    """这次检查的排产工作范围（``work_scope_text``）：生效的所选批次，与保持安排种子占用的设备、人员。"""
    settings = prepared.run_input.settings
    return work_scope_text(
        prepared.capture,
        baseline_version=prepared.baseline_version,
        batch_refs=settings["batch_refs"],
        assigned_resources=[
            (kind, seed[kind + "_id"])
            for seed in prepared.held_arrangements.seed_results
            for kind in ("machine", "operator")
            if seed[kind + "_id"] is not None
        ],
        ready_check=settings["ready_check"],
    )


def issue_preflight_input_token(prepared: "PreparedPreflight") -> str:
    """签发进程内存排产检查续读句柄：把这次检查定型的排产输入、指纹、处置语义、阻断身份签名集合与排产工作范围一并绑定，
    另绑正式版本与在用底盘，续用时由 ``load_preflight_input`` 先于读表核对。"""
    semantics, blocker_signatures = _preflight_semantics(prepared)
    work_scope = _work_scope(prepared)
    if work_scope is None:
        raise RuntimeError(
            "A checked preflight's selected batches, operations and seed resources all have permanent refs"
        )
    binding = {
        "input": prepared.run_input,
        "fingerprint": prepared.fingerprint,
        "disposition_semantics": semantics,
        "blocker_codes": blocker_signatures,
        "baseline_version": prepared.baseline_version,
        "chassis_batch_refs": prepared.chassis_batch_refs,
        "work_scope": work_scope,
        "check_ref": new_ref(),
    }
    return retain_preview(
        INPUT_SCOPE,
        target_identity=("preflight", prepared.baseline_version, work_scope),
        normalized_input=MappingProxyType(binding),
        preview_output_digest=prepared.fingerprint,
    )


def _resolve_preflight_input_token(input_ref):
    try:
        record = admit_preview(
            INPUT_SCOPE,
            input_ref,
            stale_message="排产检查结果已过期，这次排产没有开始。请重新点「开始排产检查」。",
        )
    except WorkbenchCommandRejected as exc:
        raise WorkbenchCommandRejected(
            "snapshot_stale", "排产检查结果已过期或读不出来，这次排产没有开始。请重新点「开始排产检查」。"
        ) from exc
    return record.normalized_input


def admit_preflight_input_token(input_ref: str) -> AdmittedPreflightInput:
    """纯内存核验并定型排产检查续读句柄，一次取出绑定内容；失效即抛 409 snapshot_stale。"""
    bound = _resolve_preflight_input_token(input_ref)
    return AdmittedPreflightInput(
        input_ref=input_ref,
        run_input=bound["input"],
        fingerprint=bound["fingerprint"],
        disposition_semantics=bound["disposition_semantics"],
        blocker_codes=bound["blocker_codes"],
        baseline_version=bound["baseline_version"],
        chassis_batch_refs=bound["chassis_batch_refs"],
        work_scope=bound["work_scope"],
    )


def load_preflight_input(conn, admitted: AdmittedPreflightInput, *, facts: "LivePreflightFacts") -> "LoadedPreflight":
    """续用排产检查票的第一阶段，在调用方 ``facts`` 的读事务里：先核签票时的正式版本与在用底盘（``expected_scope``），
    再读完检查要用的事实；所选批次已删除或同号重建即按检查已变拒绝。"""
    try:
        return PreflightService(conn).load(
            admitted.run_input, facts=facts, expected_scope=(admitted.baseline_version, admitted.chassis_batch_refs)
        )
    except SelectedBatchMissing as exc:
        raise WorkbenchCommandRejected("snapshot_stale", PREFLIGHT_CHANGED) from exc


def evaluate_preflight_input(
    loaded: "LoadedPreflight", admitted: AdmittedPreflightInput, *, material_day: str, evaluated_at: datetime
) -> "PreparedPreflight":
    """续用排产检查票的第二阶段，不开 SQLite 事务：在读完的事实上重做检查。指纹变了再比排产工作范围、处置语义、保持安排
    与阻断身份：只有非工作改动（备注、展示名、排产偏好）免重检放行。"""
    prepared = evaluate_preflight(loaded, material_day=material_day, evaluated_at=evaluated_at)
    if prepared.fingerprint == admitted.fingerprint:
        return prepared
    semantics, blocker_signatures = _preflight_semantics(prepared)
    if (
        _work_scope(prepared) != admitted.work_scope
        or not same(semantics, admitted.disposition_semantics)
        or blocker_signatures != admitted.blocker_codes
    ):
        raise WorkbenchCommandRejected("snapshot_stale", PREFLIGHT_CHANGED)
    return prepared


def scheduling_preflight():
    try:
        body = read_json_body(_PREFLIGHT_BODY)
        as_of = current_snapshot_time()
        prepared = PreflightService(g.db).evaluate_input(
            body, material_day=as_of.date().isoformat(), evaluated_at=as_of
        )
        data = project_preflight_public_data(prepared)
        token = issue_preflight_input_token(prepared)
        data.update(
            input_ref=token,
            capabilities={"scheduling.preflight": True, "scheduling.run": False},
            blocked_reasons=data["run_blocked_reasons"],
        )
        response = query_success(data, as_of)
    except WorkbenchCommandRejected as exc:
        response = rejection_failure(exc)
    except AppError as exc:
        response = domain_failure(exc)
    except HTTPException as exc:
        response = failure(
            "invalid_input",
            "提交的内容读不出来，排产检查没有执行。请刷新页面后重新点「开始排产检查」。",
            exc.code or 400,
        )
    except Exception:
        request_ref = uuid4().hex
        current_app.logger.exception("只读排产前检查失败 request_ref=%s", request_ref)
        response = failure(
            "storage_failure",
            "排产检查没有完成，没有生成这次排产，也没有改动任何业务数据。请刷新重试；仍不行请联系维护人员，并告知下方编号。",
            500,
            request_ref=request_ref,
        )
    return response


@api_endpoint
def scheduling_preferences_read():
    if request.args:
        raise WorkbenchCommandRejected("invalid_input", "排产范围读取条件不正确。", 400)
    as_of = current_snapshot_time()
    start_date, end_date = default_preflight_date_window(as_of.date())
    with TransactionManager(g.db).transaction():
        data, config_digest = SchedulingPreferencesService(g.db).snapshot()
        data["default_date_window"] = {"start_date": start_date, "end_date": end_date}
        data["config_digest"] = config_digest
    return query_success(data, as_of)


@api_endpoint
def scheduling_preferences_write():
    body = command_body(
        BodyTexts(
            transport="排产范围的保存内容格式不正确。",
            malformed="排产范围的保存内容格式不正确。",
            incomplete="排产范围的保存内容不完整或有多余项。",
        )
    )
    result = SchedulingPreferencesService(g.db, current_app.logger).save(body["input"])
    return json_response(result)


def register_preflight_routes(bp):
    bp.add_url_rule("/api/workbench/v1/scheduling/preflight", view_func=scheduling_preflight, methods=["POST"])
    bp.add_url_rule("/api/workbench/v1/scheduling/preferences", view_func=scheduling_preferences_read, methods=["GET"])
    bp.add_url_rule(
        "/api/workbench/v1/scheduling/preferences", view_func=scheduling_preferences_write, methods=["POST"]
    )
