"""Read an immutable response from a current, server-issued backup selection."""

import os
from urllib.parse import quote

from flask import Response, current_app

from core.infrastructure.backup import backup_file_io_lock
from core.infrastructure.safe_files import open_fixed_file_for_read_binary_with_stat
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.facts.system_reads import backup_file_signature

from .read_context import rebind_bound_facts
from .system_context import admit_system_token, confirm_system_context, system_endpoint
from .system_reads import admit_collection_request, capture_maintenance_page


def _selected_filename(selected, matched_row):
    if matched_row is None:
        raise WorkbenchCommandRejected(
            "entity_not_found", "所选备份不在当前清单里，没有开始下载。请刷新页面后重新选择备份。", 404
        )
    if matched_row["_signature"] != selected["signature"]:
        raise WorkbenchCommandRejected(
            "snapshot_stale", "备份文件有变化，没有开始下载。请刷新页面后重新点「下载备份」。"
        )
    return selected["filename"]


def _selected_bytes(selected, matched_row):
    name = _selected_filename(selected, matched_row)
    path = os.path.join(current_app.config["BACKUP_DIR"], name)
    try:
        with backup_file_io_lock(path):
            stream, info = open_fixed_file_for_read_binary_with_stat(path)
            with stream:
                before = backup_file_signature(info)
                if before != selected["signature"]:
                    raise WorkbenchCommandRejected(
                        "snapshot_stale", "备份文件有变化，没有开始下载。请刷新页面后重新点「下载备份」。"
                    )
                data = stream.read()
    except OSError as exc:
        raise WorkbenchCommandRejected(
            "entity_not_found", "所选备份已经不在或读不出来，没有开始下载。请刷新页面后重新选择备份。", 404
        ) from exc
    if not data.startswith(b"SQLite format 3\x00"):
        raise WorkbenchCommandRejected(
            "backup_format_invalid", "所选文件不是本软件能识别的备份，没有给出文件。请刷新页面后重新选择备份。", 422
        )
    return data, name


@system_endpoint
def system_backup_export(backup_ref):
    admitted = admit_collection_request("backups", require_snapshot=True)
    backup_ticket = admit_system_token("backup", backup_ref)
    selected_name = backup_ticket.payload["value"]["filename"]
    # Complete the journal scan and release the capture slot BEFORE acquiring backup_file_io_lock
    # so concurrent manual delete (backup_file_io_lock -> write journal gate) cannot deadlock.
    page_result, _capabilities = capture_maintenance_page(
        admitted, selected_filename=selected_name, materialize_page=False
    )
    selected = confirm_system_context(backup_ticket, database=page_result.readiness.database_scope)
    assert admitted.token is not None and admitted.binding is not None
    rebind_bound_facts(page_result.facts, admitted.token, admitted.binding)
    data, name = _selected_bytes(selected, page_result.selected_backup)
    response = Response(data, content_type="application/vnd.sqlite3")
    response.headers["Content-Disposition"] = "attachment; filename=aps-backup.db; filename*=UTF-8''" + quote(
        name, safe=""
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-APS-Backup-Ref"] = backup_ref
    return response
