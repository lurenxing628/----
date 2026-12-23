"""Recovery presentation only: templates and external journal, never Flask or SQLite."""

import json
from pathlib import Path
from urllib.parse import quote

from jinja2 import Environment, FileSystemLoader, select_autoescape
from werkzeug.wrappers import Request, Response

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_system import validate_maintenance_job_ref
from core.services.workbench.facts.system_journal import ORIGIN_LABELS

from .paths import runtime_base_dir

DIAGNOSTIC_FILENAME = "维护诊断.json"
_HISTORY_OVER_CAPACITY = "维护记录条数超过一次能列出的上限，这里不是完整清单。可以用维护记录编号单独查一条记录。"
_HISTORY_UNREADABLE = "维护记录损坏或读不出来，这里无法列出记录。请不要再操作，联系维护人员。"
_RESULT_UNREADABLE = "维护记录损坏或读不出来，不能确认这次恢复的结果。系统已停下，请不要再操作，联系维护人员。"
_ACTIVE_UNREADABLE = "当前维护记录损坏或读不出来，不能确认本次维护的最终结果。系统已停下，请不要再操作，联系维护人员。"
_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}


def _admit_query(request):
    """在扫描 .system-journal 前先校验查询参数与非空 32 位十六进制编号；返回 None 表示省略 reference，
    空串表示显式传空，非空表示已通过格式校验的维护记录编号。"""
    args = request.args
    if (
        set(args) - {"reference", "download", "view"}
        or any(len(args.getlist(key)) != 1 for key in args)
        or args.get("download", "") not in ("", "diagnostic")
    ):
        raise WorkbenchCommandRejected("invalid_input", "这一页只能查看，查询条件不对，没有执行任何操作。", 400)
    if "reference" in args:
        reference = args["reference"].strip()
        if reference:
            validate_maintenance_job_ref(reference)
        return reference
    return None


def _recent_records(journal, records):
    records = sorted(records, key=lambda row: row["updated_at"], reverse=True)
    return [journal.public(row) for row in records[:20]]


def _history(journal, logger):
    """Single directory scan returning ``(records_by_ref, overflow_paths, error)``."""
    try:
        records, overflow_paths = journal.capture_bounded()
    except (OSError, RuntimeError):
        # 损坏的维护记录抛 RuntimeError，底层文件读取错误抛 OSError；这一页是恢复期唯一入口，读不出也要照常展示并留下原因。
        logger.exception("恢复页读取维护记录列表失败")
        return None, None, _HISTORY_UNREADABLE
    if records is None:
        return None, overflow_paths, _HISTORY_OVER_CAPACITY
    return {row["job_ref"]: row for row in records}, None, ""


def _resolve_unbound_host(request, status, journal, records_by_ref, overflow_paths, history_error, logger):
    """Resolve first unfinished job_ref using the already-captured records or overflow paths (zero extra scandir)."""
    if status["job_ref"] is not None or status["state"] != "recovery_required":
        return status, records_by_ref, history_error
    if records_by_ref is not None:
        unfinished = journal.readiness_of(records_by_ref.values()).unfinished
        if unfinished is not None:
            return {**status, "job_ref": unfinished["job_ref"]}, records_by_ref, history_error
        return status, records_by_ref, history_error
    if overflow_paths is not None and "reference" not in request.args:
        try:
            unfinished_row = journal.readiness_in_paths(overflow_paths).unfinished
        except (OSError, RuntimeError):
            logger.exception("恢复页读取维护记录列表失败")
            return status, None, _HISTORY_UNREADABLE
        if unfinished_row is not None:
            return (
                {**status, "job_ref": unfinished_row["job_ref"]},
                {unfinished_row["job_ref"]: unfinished_row},
                history_error,
            )
    return status, records_by_ref, history_error


def _read_record(reference, journal, records_by_ref, logger):
    row = records_by_ref.get(reference) if records_by_ref is not None else None
    if row is not None:
        return row, ""
    try:
        return journal.lookup_job(reference), ""
    except (OSError, RuntimeError):
        logger.exception("恢复页查询维护记录失败：reference=%s", reference)
        return None, _RESULT_UNREADABLE


def _observe_active(status, active_ref, observe_job, logger):
    try:
        active_status, active_row, _ = observe_job(active_ref)
    except (OSError, RuntimeError):
        logger.exception("恢复页同步当前活跃维护记录失败：active_ref=%s", active_ref)
        return status, None, _ACTIVE_UNREADABLE
    return active_status, active_row, ""


def _lookup(reference, status, observe_job, format_result, journal, records_by_ref, logger):
    """Returns ``(status, result, synced_row, error, active_error)`` for the admitted query reference."""
    if not reference:
        return status, None, None, "", ""
    is_hot = status["references"] != "unconfirmed_do_not_use"
    active_ref = status["job_ref"]
    if is_hot and active_ref and reference == active_ref:
        try:
            observed_status, row, observed_journal = observe_job(reference)
        except (OSError, RuntimeError):
            logger.exception("恢复页查询维护记录失败：reference=%s", reference)
            return status, None, None, _RESULT_UNREADABLE, ""
        return observed_status, format_result(row, observed_status, observed_journal), row, "", ""
    synced_row, active_error = None, ""
    if is_hot and active_ref:
        status, synced_row, active_error = _observe_active(status, active_ref, observe_job, logger)
    row, error = _read_record(reference, journal, records_by_ref, logger)
    if error:
        return status, None, synced_row, error, active_error
    return status, format_result(row, status, journal), synced_row, "", active_error


def recovery_response(environ, journal_factory, status, observe_job, format_result, logger):
    request = Request(environ)
    try:
        explicit_reference = _admit_query(request)
    except WorkbenchCommandRejected as exc:
        data = {
            "host": status,
            "result": None,
            "query_error": str(exc),
            "active_error": None,
            "history_error": None,
            "query": {"reference": ""},
            "recent_records": [],
            "scope": "read_only_maintenance",
            "result_source": "external_maintenance_journal",
            "database_checked_by_page": False,
            "history_limit": 20,
            "action_origin": ORIGIN_LABELS["unconfirmed"],
            "source_facts": [],
            "note": "这一页只显示本次读到的维护状态，不含数据库内容和完整日志；打开这一页不会改动任何数据。",
        }
        return _page(data, None, exc.status, history_loaded=False)
    journal = journal_factory()
    records_by_ref, overflow_paths, history_error = _history(journal, logger)
    history_records = records_by_ref
    status, records_by_ref, history_error = _resolve_unbound_host(
        request, status, journal, records_by_ref, overflow_paths, history_error, logger
    )
    reference = (status["job_ref"] or "") if explicit_reference is None else explicit_reference
    status, result, synced_row, error, active_error = _lookup(
        reference, status, observe_job, format_result, journal, records_by_ref, logger
    )
    if history_records is None:
        rows = []
    else:
        if synced_row is not None:
            history_records[synced_row["job_ref"]] = synced_row
        rows = _recent_records(journal, history_records.values())
    operation = result["operation"] if result and result["kind"] == "file_operation" else None
    data = {
        "host": status,
        "result": result,
        "query_error": error or None,
        "active_error": active_error or None,
        "history_error": history_error or None,
        "query": {"reference": reference},
        "recent_records": rows,
        "scope": "read_only_maintenance",
        "result_source": "external_maintenance_journal",
        "database_checked_by_page": False,
        "history_limit": 20,
        "action_origin": operation["action_origin"] if operation else ORIGIN_LABELS["unconfirmed"],
        "source_facts": operation["source_facts"] if operation else [],
        "note": "这一页只显示本次读到的维护状态，不含数据库内容和完整日志；打开这一页不会改动任何数据。",
    }
    if request.args.get("download") == "diagnostic":
        # 与工作台里的「导出维护诊断」同名：维护诊断.json；ASCII 备用名给不认 UTF-8 文件名的浏览器。
        headers = {
            **_HEADERS,
            "Content-Disposition": (
                "attachment; filename=\"maintenance-diagnostic.json\"; filename*=UTF-8''" + quote(DIAGNOSTIC_FILENAME)
            ),
        }
        return Response(
            json.dumps(data, ensure_ascii=True, indent=2, allow_nan=False),
            content_type="application/json",
            headers=headers,
        )
    if synced_row is None:
        active_operation = None
    elif operation and operation["job_ref"] == synced_row["job_ref"]:
        active_operation = operation
    else:
        active_operation = journal.public(synced_row)
    return _page(data, active_operation, 503, history_loaded=True)


def _page(data, active_operation, code, *, history_loaded):
    status, result = data["host"], data["result"]
    operation = result["operation"] if result and result["kind"] == "file_operation" else None
    uncertain = (
        status["state"] == "recovery_required"
        or not active_operation
        or not active_operation["terminal"]
        or status["job_ref"] != active_operation["job_ref"]
    )
    page_error = "\n".join(part for part in (data["query_error"], data["active_error"]) if part) or None
    root = Path(runtime_base_dir(anchor_file=str(Path(__file__).resolve().parents[2] / "app.py")))
    templates = Environment(loader=FileSystemLoader(str(root / "templates")), autoescape=select_autoescape(("html",)))
    html = templates.get_template("workbench/recovery.html").render(
        host=status,
        result=result,
        operation=operation,
        error=page_error,
        history_error=data["history_error"],
        history_loaded=history_loaded,
        rows=data["recent_records"],
        reference=data["query"]["reference"],
        uncertain=uncertain,
        action_origin=data["action_origin"],
        source_facts=data["source_facts"],
    )
    # img-src data: 只为页面里内联的图标；维护期间 /static 不可用，所以图标不走外部地址。
    headers = {
        **_HEADERS,
        "Content-Security-Policy": (
            "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
            "img-src data:; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        ),
    }
    return Response(html, status=code, content_type="text/html; charset=utf-8", headers=headers)
