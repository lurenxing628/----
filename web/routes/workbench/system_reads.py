"""System maintenance collections with explicit log-window and snapshot semantics."""

from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from flask import current_app, g, request

from core.infrastructure.transaction import TransactionManager
from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_system import QUERY_FIELDS, RESTORE_DISABLED, SystemQuery, filter_records, query_input
from core.services.workbench import messages
from core.services.workbench.facts.system_journal import MAINTENANCE_UNFINISHED
from core.services.workbench.facts.system_reads import log_records
from core.services.workbench.facts.system_redaction import public_system_text
from core.services.workbench.system.config import SystemConfigWorkspace
from core.services.workbench.system.maintenance_records import maintenance_records
from core.shared.pagination import page_count
from web.api_responses import query_success
from web.runtime_host import restore_host

from .read_context import (
    ReadBinding,
    current_snapshot_time,
    fact_value,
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


def capture_backup_journal(event_journal):
    """This list's maintenance records, their original database scope and the file actions they allow. The
    restore host's capture has already admitted its records (an unfinished one rejects the list); without a host
    the list still answers and names what blocks file maintenance."""
    host = restore_host(current_app)
    if host is not None:
        records, readiness = host.capture_maintenance_records()
        return records, readiness.database_scope, file_capabilities("", can_restore=True)
    records = read_journal(event_journal.collection, purpose="read")
    readiness = event_journal.readiness_of(records)
    blocked_reason = "" if readiness.unfinished is None else MAINTENANCE_UNFINISHED
    return records, readiness.database_scope, file_capabilities(blocked_reason, can_restore=False)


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


def collection(kind, *, admitted: AdmittedCollectionRequest, event_journal=None, journal_records=None):
    query, scope, scope_text, token, binding = (
        admitted.query,
        admitted.scope,
        admitted.scope_text,
        admitted.token,
        admitted.binding,
    )
    if admitted.log_window is not None:
        rows, sources, snapshot = admitted.log_window
        return rows, sources, query, snapshot
    as_of = binding.as_of if binding is not None else current_snapshot_time()
    if kind == "backups":
        rows, sources = maintenance_records(
            g.db,
            current_app.config["BACKUP_DIR"],
            event_journal,
            journal_records=journal_records,
            record_kind=query["record_kind"],
        )
    else:
        rows, sources = log_records(g.db, current_app.config["LOG_DIR"], current_app.logger)
    filtered = filter_records(rows, query)
    if kind == "logs":
        snapshot = retain_log_snapshot(scope, filtered, sources, as_of=as_of)
    else:
        facts = fact_value(content_text({"rows": filtered, "sources": sources}))
        snapshot = (
            rebind_bound_facts(facts, token, binding)
            if token is not None and binding is not None
            else issue_read_facts_text(scope_text, facts, as_of=as_of)
        )
    return filtered, sources, query, snapshot


@system_endpoint
def system_collection(kind):
    admitted = admit_collection_request(kind)
    event_journal = records = capabilities = database = None
    if kind == "backups":
        event_journal = journal()
        records, database, capabilities = capture_backup_journal(event_journal)
    with TransactionManager(g.db).transaction():
        rows, sources, query, snapshot = collection(
            kind, admitted=admitted, event_journal=event_journal, journal_records=records
        )
    count, size, page = len(rows), query["page_size"], query["page"]
    pages = page_count(count, size)
    if page > pages:
        raise WorkbenchCommandRejected("invalid_input", "翻页位置已失效，请回到第 1 页重新查询。", 400)
    page_rows = rows[(page - 1) * size : page * size]
    if kind == "backups":
        public = []
        for row in page_rows:
            item = {key: value for key, value in row.items() if not key.startswith("_")}
            if row["record_kind"] == "backup_file":
                reference = issue_context(
                    "backup", {"filename": row["filename"], "signature": row["_signature"]}, database=database
                )
                item["backup_ref"] = reference
                item["write_context"] = {"write_token": issue_context("file", reference, database=database)}
            public.append(item)
    else:
        public = page_rows
    data = {"rows": public, "page": {"number": page, "size": size, "total": count, "pages": pages}, "sources": sources}
    if kind == "backups":
        data.update(
            {
                "capabilities": capabilities,
                "create_context": {"write_token": issue_context("create", {}, database=database)},
            }
        )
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
        key: public_system_text(value, 256) if value is not None else None
        for key, value in data["stored_values"].items()
    }
    database = read_journal(journal().readiness, purpose="read").database_scope
    data["write_context"] = {"write_token": issue_context("config", fingerprint, database=database)}
    return query_payload(data, as_of)
