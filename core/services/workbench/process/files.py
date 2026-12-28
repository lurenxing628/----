"""Atomic process-file commands bound to the retained parsed source and one read-snapshot scope; each file
domain reads the facts it needs from that scope."""

from datetime import datetime
from typing import Any

from core.models.workbench_action_values import AtomicActionPreview
from core.models.workbench_command import WorkbenchCommandOutcome
from core.models.workbench_resource_file_source import PreparedImportSource

from .file_codec import decode_process_file
from .file_hours import ProcessHoursFileOperations
from .file_route import ProcessRouteFileOperations
from .file_route_preview import RouteFileRow, route_summary
from .group_defaults import require_discarded
from .queries import WorkbenchProcessQueryService


def file_operation(kind):
    return "process_" + kind + "_import.confirm"


class WorkbenchProcessFileService:
    def __init__(self, conn, logger=None):
        self.conn, self.logger = conn, logger
        self.reader = WorkbenchProcessQueryService(conn, logger)

    def _prepare_source(self, kind, content, *, file_format, mode, target_ref):
        decoded, notices = decode_process_file(kind, content, file_format)
        # A route file wraps each row so non-verbatim route texts are admitted on demand at most once and cached.
        rows = [RouteFileRow(item) for item in decoded] if kind == "route" else decoded
        request = {"kind": kind, "scope": {}, "target_ref": target_ref, "format": file_format, "mode": mode}
        return PreparedImportSource.build(request, rows, notices)

    def preview_import(self, kind, content, *, file_format, mode, target_ref):
        prepared = self._prepare_source(kind, content, file_format=file_format, mode=mode, target_ref=target_ref)
        preview, extra, _, _ = self._prepare_import(prepared, include_display=True)
        return preview, extra

    def _prepare_import(self, prepared, *, include_display: bool = False):
        request = prepared.request()
        kind, target_ref = request["kind"], request["target_ref"]
        prepared_rows, notices = prepared.parsed()
        if target_ref is not None:
            reader, part_codes = WorkbenchProcessQueryService(self.conn, self.logger, part_ref=target_ref), None
        else:
            # A collection file reads and binds only the closure of the parts it names, so preview and confirmation
            # scan no whole template table and a change to an unrelated part leaves the preview current.
            reader = self.reader
            decoded = (row.source for row in prepared_rows) if kind == "route" else prepared_rows
            part_codes = (row["values"]["business_code"] for row in decoded if "business_code" in row["values"])
        with reader.read_snapshot(part_codes=part_codes) as scope:
            if target_ref is not None:
                scope.identity_of(target_ref)
            if kind == "route":
                route_domain = ProcessRouteFileOperations(self.conn)
                rows, extra, shared_refs, planned = route_domain.preview_rows(prepared_rows, scope, target_ref)
                display_rows = (
                    [
                        {**row, "route_summary": route_summary(shown_plan)} if shown_plan is not None else row
                        for row, _write_plan, shown_plan in planned
                    ]
                    if include_display
                    else None
                )
                domain: Any = route_domain
                applied: Any = planned
            else:
                hours_domain = ProcessHoursFileOperations(self.conn)
                rows, extra, shared_refs, hours_applied = hours_domain.preview_rows(prepared_rows, scope, target_ref)
                display_rows = None
                domain = hours_domain
                applied = hours_applied
            # Route files bind the closure plus the shared dictionary entries those routes reference; hours files bind
            # the closure (including op_type_id) and each file row's before/after effective op-type name, so renaming
            # an unreferenced op type leaves an hours preview current.
            request.update(
                state=scope.state_fingerprint(shared_dictionaries=False if shared_refs is None else shared_refs),
                acknowledgements={
                    "discard_group_refs": sorted(group["ref"] for group in extra["affected_groups"]),
                },
            )
            preview = AtomicActionPreview.build(file_operation(kind), request, rows, notices, source=prepared)
            if display_rows is not None:
                preview = preview.with_display_rows(display_rows)
            return preview, extra, domain, applied

    def confirm_import(self, preview, *, discard_group_refs, now: datetime):
        """Write the file changes and settle workflow stamps once with ``now``."""
        if not self.conn.in_transaction:
            raise RuntimeError("工艺文件确认必须位于外层命令事务中。")
        current, extra, domain, applied = self._prepare_import(preview.source)
        body = preview.check_current(current)
        kind = body["request"]["kind"]
        require_discarded(discard_group_refs, extra["affected_groups"])
        rows, affected_refs = domain.apply_rows(applied, now=now)
        data = {"kind": kind, "rows": rows, "summary": body["summary"], "affected_refs": affected_refs}
        unchanged = all(row["result"] == "unchanged" for row in rows)
        return WorkbenchCommandOutcome("unchanged" if unchanged else "committed", data)
