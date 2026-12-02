"""Atomic process-file commands bound to the retained parsed source and one read-snapshot scope; each file
domain reads the facts it needs from that scope."""

from core.models.workbench_action_values import AtomicActionPreview
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_resource_file_source import PreparedImportSource

from .file_codec import decode_process_file
from .file_hours import ProcessHoursFileOperations
from .file_route import ProcessRouteFileOperations
from .file_route_preview import admit_route_rows
from .group_defaults import require_discarded
from .queries import WorkbenchProcessQueryService


def file_operation(kind):
    return "process_" + kind + "_import.confirm"


class WorkbenchProcessFileService:
    def __init__(self, conn, logger=None):
        self.conn, self.logger = conn, logger
        self.reader = WorkbenchProcessQueryService(conn, logger)

    def _domain(self, kind):
        if kind == "route":
            return ProcessRouteFileOperations(self.conn)
        return ProcessHoursFileOperations(self.conn)

    def _prepare_source(self, kind, content, *, file_format, mode, target_ref):
        decoded, notices = decode_process_file(kind, content, file_format)
        # A route file keeps each row's admitted route with it: its previews and confirmation never admit it again.
        rows = admit_route_rows(decoded) if kind == "route" else decoded
        request = {"kind": kind, "scope": {}, "target_ref": target_ref, "format": file_format, "mode": mode}
        return PreparedImportSource.build(request, rows, notices)

    def preview_import(self, kind, content, *, file_format, mode, target_ref):
        prepared = self._prepare_source(kind, content, file_format=file_format, mode=mode, target_ref=target_ref)
        preview, extra, _, _ = self._prepare_import(prepared)
        return preview, extra

    def _prepare_import(self, prepared):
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
            domain = self._domain(kind)
            rows, extra, shared_refs, applied = domain.preview_rows(prepared_rows, scope, target_ref)
            # The state binds the closure and, only when routes are saved, the shared dictionary entries those
            # routes and closure actually reference: unrelated op types, suppliers or machines leave it current.
            request.update(
                state=scope.state_fingerprint(shared_dictionaries=False if shared_refs is None else shared_refs),
                acknowledgements={
                    "discard_group_refs": sorted(group["ref"] for group in extra["affected_groups"]),
                    "zero_review_required": extra["zero_review_required"],
                },
            )
            return AtomicActionPreview.build(file_operation(kind), request, rows, notices, source=prepared), extra, domain, applied

    def confirm_import(self, preview, *, discard_group_refs, confirm_zero_unit_hours, confirmed_at):
        """``confirmed_at`` is the command's one confirmation stamp; only a route file confirms what it saves."""
        if not self.conn.in_transaction:
            raise RuntimeError("工艺文件确认必须位于外层命令与回执事务中。")
        current, extra, domain, applied = self._prepare_import(preview.source)
        body = preview.check_current(current)
        kind = body["request"]["kind"]
        require_discarded(discard_group_refs, extra["affected_groups"])
        if extra["zero_review_required"] and not confirm_zero_unit_hours:
            raise WorkbenchCommandRejected("zero_review_required", "单件工时为 0，排产只计算换型工时，数量增加不会增加加工时长。请按 0 导入。")
        if isinstance(domain, ProcessRouteFileOperations):
            rows, affected_refs = domain.apply_rows(applied, confirmed_at=confirmed_at)
        else:
            rows, affected_refs = domain.apply_rows(applied)
        data = {"kind": kind, "rows": rows, "summary": body["summary"], "affected_refs": affected_refs}
        unchanged = all(row["result"] == "unchanged" for row in rows)
        return WorkbenchCommandOutcome("unchanged" if unchanged else "committed", data)
