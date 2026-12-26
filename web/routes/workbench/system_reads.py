"""System maintenance collections with explicit log-window and snapshot semantics."""

from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from flask import current_app, g, request

from core.infrastructure.transaction import TransactionManager
from core.models.content import content_text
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

from .read_context import (
    ReadBinding,
    current_snapshot_time,
    issue_read_facts_text,
    rebind_bound_facts,
    resolve_read_snapshot,
)
from .request_json import single_value_arguments
from .system_context import issue_context, journal, query_payload, read_journal, system_endpoint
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
    scope_text: str
    token: Optional[str]
    binding: Optional[ReadBinding]
    log_window: Optional[Tuple[Any, Any, Dict[str, str]]] = None


def admit_collection_request(kind, *, require_snapshot: bool = False) -> AdmittedCollectionRequest:
    """轻量纯内存准入：先验查询参数、必填 snapshot_ref、票据存活与精确 scope，通过后再扫维护日志或开事务；
    日志续页在此只解析一次暂存票并直接带出暂存窗口。"""
    arguments = single_value_arguments(
        QUERY_FIELDS, message="筛选条件有重复或不支持的项，当前筛选没有变化。请刷新页面后重新选择。"
    )
    token = arguments.get("snapshot_ref")
    if (require_snapshot or token is not None) and not token:
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
    query = query_input(arguments, kind)
    scope = {
        "kind": "system." + kind,
        **{key: value for key, value in query.items() if key not in ("page", "page_size")},
    }
    scope_text = content_text(scope)
    binding = None
    log_window = None
    if token is not None:
        if kind == "logs":
            log_window = resolve_log_snapshot(scope, token)
        else:
            binding = resolve_read_snapshot(token)
            if binding.scope != scope_text:
                raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
    return AdmittedCollectionRequest(
        query=query, scope=scope, scope_text=scope_text, token=token, binding=binding, log_window=log_window
    )


def capture_maintenance_page(
    admitted: AdmittedCollectionRequest,
    *,
    selected_filename: Optional[str] = None,
    materialize_page: bool = True,
) -> Tuple[MaintenancePageResult, Dict[str, Any]]:
    """Run one complete maintenance scan inside the restore host capture slot (or read_journal without a host).

    Returns only after the capture slot and DB read transaction have both closed, so snapshot verification,
    page checks, and backup file reads never hold the journal capture slot."""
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


def collection(*, admitted: AdmittedCollectionRequest):
    """Logs collection (shared by logs paging and log/diagnostic exports)."""
    query, scope, binding = admitted.query, admitted.scope, admitted.binding
    if admitted.log_window is not None:
        rows, sources, snapshot = admitted.log_window
        return rows, sources, query, snapshot
    as_of = binding.as_of if binding is not None else current_snapshot_time()
    rows, sources = log_records(g.db, current_app.config["LOG_DIR"], current_app.logger)
    filtered = filter_records(rows, query)
    snapshot = retain_log_snapshot(scope, filtered, sources, as_of=as_of)
    return filtered, sources, query, snapshot


def _bind_maintenance_snapshot(admitted: AdmittedCollectionRequest, facts: Tuple[str, bytes]) -> Dict[str, str]:
    if admitted.token is not None and admitted.binding is not None:
        return rebind_bound_facts(facts, admitted.token, admitted.binding)
    return issue_read_facts_text(admitted.scope_text, facts, as_of=current_snapshot_time())


@system_endpoint
def system_collection(kind):
    admitted = admit_collection_request(kind)
    if kind == "backups":
        page_result, capabilities = capture_maintenance_page(admitted, materialize_page=True)
        snapshot = _bind_maintenance_snapshot(admitted, page_result.facts)
        query = admitted.query
        page, size = query["page"], query["page_size"]
        if page > page_result.pages:
            raise WorkbenchCommandRejected("invalid_input", "翻页位置已失效，请回到第 1 页重新查询。", 400)
        database = page_result.readiness.database_scope
        public = []
        for row in page_result.rows:
            item = {key: value for key, value in row.items() if not key.startswith("_")}
            if row["record_kind"] == "backup_file":
                reference = issue_context(
                    "backup", {"filename": row["filename"], "signature": row["_signature"]}, database=database
                )
                item["backup_ref"] = reference
                item["write_context"] = {"write_token": issue_context("file", reference, database=database)}
            public.append(item)
        data = {
            "rows": public,
            "page": {"number": page, "size": size, "total": page_result.total, "pages": page_result.pages},
            "sources": page_result.sources,
            "capabilities": capabilities,
            "create_context": {"write_token": issue_context("create", {}, database=database)},
        }
        return query_success(data, snapshot)

    with TransactionManager(g.db).transaction():
        rows, sources, query, snapshot = collection(admitted=admitted)
    count, size, page = len(rows), query["page_size"], query["page"]
    pages = page_count(count, size)
    if page > pages:
        raise WorkbenchCommandRejected("invalid_input", "翻页位置已失效，请回到第 1 页重新查询。", 400)
    page_rows = rows[(page - 1) * size : page * size]
    data = {
        "rows": page_rows,
        "page": {"number": page, "size": size, "total": count, "pages": pages},
        "sources": sources,
    }
    return query_success(data, snapshot)


@system_endpoint
def system_config_read():
    if request.args:
        raise WorkbenchCommandRejected("invalid_input", "读取设置不需要筛选条件。请刷新页面后重试。", 400)
    as_of = current_snapshot_time()
    with TransactionManager(g.db).transaction():
        data, fingerprint = SystemConfigWorkspace(
            g.db, current_app.logger, current_app.config["BACKUP_KEEP_DAYS"]
        ).snapshot()
    data["stored_values"] = {
        key: truncate_text(value, 256) if value is not None else None for key, value in data["stored_values"].items()
    }
    database = read_journal(journal().readiness).database_scope
    data["write_context"] = {"write_token": issue_context("config", fingerprint, database=database)}
    return query_payload(data, as_of)
