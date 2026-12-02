"""Recovery presentation only: templates and external journal, never Flask or SQLite."""

import json
from pathlib import Path
from urllib.parse import quote

from jinja2 import Environment, FileSystemLoader, select_autoescape
from werkzeug.wrappers import Request, Response

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_system import validate_maintenance_job_ref

from .paths import runtime_base_dir

DIAGNOSTIC_FILENAME = "维护诊断.json"
# 恢复各阶段与数据库来源的叫法必须和 frontend/workbench/app/SystemRestoreStatus.js 的 labels / origins 逐字相同，
# 冷启动维护页和工作台里的维护面板才会说同一句话。
LABELS = {"accepted": "已接收", "checking": "检查中", "protecting": "生成保护副本", "restoring": "恢复中",
          "rolling_back": "还原中", "succeeded": "已完成", "failed": "操作失败",
          "rolled_back": "恢复失败，已还原", "rollback_failed": "还原失败，需人工核对",
          "recovery_required": "结果不确定，需人工核对"}
ORIGINS = {"selected_backup": "来自所选备份", "protection_backup": "已还原到恢复前的保护副本",
           "unchanged": "原数据库未被替换", "unconfirmed": "维护记录尚未确认数据库来源"}
_HISTORY_OVER_CAPACITY = "维护记录条数超过一次能列出的上限，这里不是完整清单。可以用维护记录编号单独查一条记录。"
_HISTORY_UNREADABLE = "维护记录损坏或读不出来，这里无法列出记录。请不要再操作，联系维护人员。"
_RESULT_UNREADABLE = "维护记录损坏或读不出来，不能确认这次恢复的结果。系统已停下，请不要再操作，联系维护人员。"
_ACTIVE_UNREADABLE = "当前维护记录损坏或读不出来，不能确认本次维护的最终结果。系统已停下，请不要再操作，联系维护人员。"
_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}


def _query(request, status):
    """The page's own query; the transport routes only GET requests here."""
    args = request.args
    if (set(args) - {"reference", "download", "view"}
            or any(len(args.getlist(key)) != 1 for key in args)
            or args.get("download", "") not in ("", "diagnostic")):
        raise WorkbenchCommandRejected("invalid_input", "这一页只能查看，查询条件不对，没有执行任何操作。", 400)
    if "reference" in args:
        reference = args["reference"].strip()
        if reference:
            validate_maintenance_job_ref(reference)
        return reference
    return status["job_ref"] or ""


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


def _lookup(request, status, observe_job, format_result, journal, records_by_ref, logger):
    """Returns ``(status, reference, result, synced_row, error, active_error, code)`` for the page's query."""
    try:
        reference = _query(request, status)
    except WorkbenchCommandRejected as exc:
        return status, "", None, None, str(exc), "", exc.status
    if not reference:
        return status, reference, None, None, "", "", 503
    is_hot = status["references"] != "unconfirmed_do_not_use"
    active_ref = status["job_ref"]
    if is_hot and active_ref and reference == active_ref:
        try:
            observed_status, row, observed_journal = observe_job(reference)
        except (OSError, RuntimeError):
            logger.exception("恢复页查询维护记录失败：reference=%s", reference)
            return status, reference, None, None, _RESULT_UNREADABLE, "", 503
        return observed_status, reference, format_result(row, observed_status, observed_journal), row, "", "", 503
    synced_row, active_error = None, ""
    if is_hot and active_ref:
        status, synced_row, active_error = _observe_active(status, active_ref, observe_job, logger)
    row, error = _read_record(reference, journal, records_by_ref, logger)
    if error:
        return status, reference, None, synced_row, error, active_error, 503
    return status, reference, format_result(row, status, journal), synced_row, "", active_error, 503


def recovery_response(environ, journal_factory, status, observe_job, format_result, logger):
    request = Request(environ)
    journal = journal_factory()
    records_by_ref, overflow_paths, history_error = _history(journal, logger)
    history_records = records_by_ref
    status, records_by_ref, history_error = _resolve_unbound_host(
        request, status, journal, records_by_ref, overflow_paths, history_error, logger
    )
    status, reference, result, synced_row, error, active_error, code = _lookup(
        request, status, observe_job, format_result, journal, records_by_ref, logger
    )
    if history_records is None:
        rows = []
    else:
        if synced_row is not None:
            history_records[synced_row["job_ref"]] = synced_row
        rows = _recent_records(journal, history_records.values())
    data = {"host": status, "result": result, "query_error": error or None, "active_error": active_error or None,
            "history_error": history_error or None,
            "query": {"reference": reference},
            "recent_records": rows, "scope": "read_only_maintenance", "result_source": "external_maintenance_journal",
            "database_checked_by_page": False, "history_limit": 20,
            "note": "这一页只显示本次读到的维护状态，不含数据库内容和完整日志；打开这一页不会改动任何数据。"}
    if request.args.get("download") == "diagnostic" and code != 400:
        # 与工作台里的「导出维护诊断」同名：维护诊断.json；ASCII 备用名给不认 UTF-8 文件名的浏览器。
        headers = {**_HEADERS, "Content-Disposition": ("attachment; filename=\"maintenance-diagnostic.json\"; "
                                                       "filename*=UTF-8''" + quote(DIAGNOSTIC_FILENAME))}
        return Response(json.dumps(data, ensure_ascii=True, indent=2, allow_nan=False), content_type="application/json", headers=headers)
    operation = result["operation"] if result and result["kind"] == "file_operation" else None
    if synced_row is None:
        active_operation = None
    elif operation and operation["job_ref"] == synced_row["job_ref"]:
        active_operation = operation
    else:
        active_operation = journal.public(synced_row)
    return _page(data, active_operation, code)


def _page(data, active_operation, code):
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
        host=status, result=result, operation=operation, error=page_error, history_error=data["history_error"],
        rows=data["recent_records"], reference=data["query"]["reference"], uncertain=uncertain,
        labels=LABELS, origins=ORIGINS)
    # img-src data: 只为页面里内联的图标；维护期间 /static 不可用，所以图标不走外部地址。
    headers = {**_HEADERS, "Content-Security-Policy": ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                                       "img-src data:; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")}
    return Response(html, status=code, content_type="text/html; charset=utf-8", headers=headers)
