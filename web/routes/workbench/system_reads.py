"""System maintenance collections with explicit log-window and stateless backup listing semantics."""

from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence, Tuple

from flask import current_app, g, request

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_system import QUERY_FIELDS, RESTORE_DISABLED, SystemQuery, filter_records, query_input
from core.services.workbench import messages
from core.services.workbench.facts.system_journal import MAINTENANCE_UNFINISHED, SystemMaintenanceJournal
from core.services.workbench.facts.system_reads import log_records, truncate_text
from core.services.workbench.system.config import SystemConfigWorkspace
from core.services.workbench.system.maintenance_records import MaintenancePageResult, query_maintenance_records
from core.shared.pagination import page_count
from web.api_responses import query_success
from web.runtime_host import restore_host

from .request_json import single_value_arguments
from .request_params import current_snapshot_time
from .system_context import issue_backup_ref, journal, query_payload, read_journal, system_endpoint
from .system_log_snapshots import resolve_log_snapshot, retain_log_snapshot


def file_capabilities(blocked_reason, *, can_restore):
    return {
        "create": not blocked_reason,
        "delete": not blocked_reason,
        "restore": not blocked_reason and can_restore,
        "blocked_reason": blocked_reason,
        "restore_reason": blocked_reason or ("" if can_restore else RESTORE_DISABLED),
    }


@dataclass(frozen=True)
class AdmittedCollectionRequest:
    query: SystemQuery
    scope: Dict[str, Any]
    log_window: Optional[Tuple[Any, Any, Dict[str, str]]] = None


def admit_collection_request(kind, *, require_snapshot: bool = False) -> AdmittedCollectionRequest:
    """轻量纯内存准入：先验查询参数、日志窗口号与精确 scope，通过后再扫维护日志或开事务；
    日志续页与日志导出在此只解析一次暂存窗并直接带出暂存结果，命中后免开数据库事务。"""
    allowed = QUERY_FIELDS if kind == "logs" else QUERY_FIELDS - {"log_window_ref"}
    arguments = single_value_arguments(
        allowed, message="筛选条件有重复或不支持的项，当前筛选没有变化。请刷新页面后重新选择。"
    )
    window_ref = arguments.get("log_window_ref") if kind == "logs" else None
    if kind == "logs" and (require_snapshot or window_ref is not None) and not window_ref:
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
    query = query_input(arguments, kind)
    scope = {
        "kind": "system." + kind,
        **{key: value for key, value in query.items() if key not in ("page", "page_size")},
    }
    log_window = resolve_log_snapshot(scope, window_ref) if window_ref is not None else None
    return AdmittedCollectionRequest(query=query, scope=scope, log_window=log_window)


def capture_maintenance_page(
    admitted: AdmittedCollectionRequest,
    *,
    selected_filename: Optional[str] = None,
    materialize_page: bool = True,
) -> Tuple[MaintenancePageResult, Dict[str, Any]]:
    """Run one complete maintenance scan inside the restore host capture slot (or read_journal without a host).

    Returns only after the capture slot and DB read transaction have both closed, so page checks and backup file
    reads never hold the journal capture slot."""
    host = restore_host(current_app)
    backup_dir = current_app.config["BACKUP_DIR"]
    query = admitted.query

    def _read(event_journal: SystemMaintenanceJournal) -> MaintenancePageResult:
        with TransactionManager(g.db).transaction():
            return query_maintenance_records(
                g.db,
                backup_dir,
                event_journal,
                query,
                selected_filename=selected_filename,
                materialize_page=materialize_page,
                require_ready=host is not None,
            )

    if host is not None:
        result = host.capture_maintenance_records(_read)
        return result, file_capabilities("", can_restore=True)
    event_journal = journal()
    result = read_journal(lambda: _read(event_journal))
    blocked_reason = "" if result.readiness.unfinished is None else MAINTENANCE_UNFINISHED
    return result, file_capabilities(blocked_reason, can_restore=False)


@system_endpoint
def system_collection(kind):
    admitted = admit_collection_request(kind)
    query = admitted.query
    size = query["page_size"]
    if kind == "backups":
        as_of = current_snapshot_time()
        page_result, capabilities = capture_maintenance_page(admitted, materialize_page=True)
        database = page_result.readiness.database_scope
        public = []
        for row in page_result.rows:
            item = {key: value for key, value in row.items() if not key.startswith("_")}
            if row["record_kind"] == "backup_file":
                item["backup_ref"] = issue_backup_ref(
                    {"filename": row["filename"], "signature": row["_signature"]}, database=database
                )
            public.append(item)
        data = {
            "rows": public,
            "page": {
                "number": page_result.number,
                "size": size,
                "total": page_result.total,
                "pages": page_result.pages,
            },
            "sources": page_result.sources,
            "capabilities": capabilities,
        }
        return query_success(data, as_of)

    page = query["page"]
    rows: Sequence[Any]
    window_meta: Optional[Dict[str, str]]
    as_of = None
    if admitted.log_window is not None:
        rows, sources, window_meta = admitted.log_window
    else:
        as_of = current_snapshot_time()
        with TransactionManager(g.db).transaction():
            raw_rows, sources = log_records(g.db, current_app.config["LOG_DIR"], current_app.logger)
        rows = filter_records(raw_rows, query)
        window_meta = None

    count = len(rows)
    pages = page_count(count, size)
    if page > pages:
        raise WorkbenchCommandRejected("invalid_input", "翻页位置已失效，请回到第 1 页重新查询。", 400)
    if window_meta is None:
        assert as_of is not None
        window_meta = retain_log_snapshot(admitted.scope, rows, sources, as_of=as_of)

    page_rows = rows[(page - 1) * size : page * size]
    data = {
        "rows": page_rows,
        "page": {"number": page, "size": size, "total": count, "pages": pages},
        "sources": sources,
        "log_window_ref": window_meta["log_window_ref"],
    }
    return query_success(data, window_meta["as_of"])


@system_endpoint
def system_config_read():
    if request.args:
        raise WorkbenchCommandRejected("invalid_input", "读取设置不需要筛选条件。请刷新页面后重试。", 400)
    as_of = current_snapshot_time()
    with TransactionManager(g.db).transaction():
        data, config_digest = SystemConfigWorkspace(
            g.db, current_app.logger, current_app.config["BACKUP_KEEP_DAYS"]
        ).snapshot()
    data["stored_values"] = {
        key: truncate_text(value, 256) if value is not None else None for key, value in data["stored_values"].items()
    }
    data["config_digest"] = config_digest
    return query_payload(data, as_of)
