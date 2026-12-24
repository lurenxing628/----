"""Private material upsert/import/export orchestration; no Flask or token storage.

preview_import(content: bytes, *, file_format, mode) returns a
MaterialPreview. The upload route admits csv|xlsx and mode=upsert. Blank
cells/columns are omitted, 清除 clears only nullable fields. Headers and
escaping are documented in material_file_codec.
created_at is exported for reference and is never part of imported changes.

confirm_import(preview) requires an outer CommandService write transaction. The
preview carries its parsed source (preview.source). Bind the original in-memory
preview to the API's temporary write context and pass {"preview_ref": ref} as
normalized_input. All facts/inputs are rechecked before writes; the outer command
transaction rolls back the whole batch on any domain failure. Referenced updates
are flagged requires_confirmation in the approved preview.

export_rows(scope, *, request=None, selected_refs=None) requires the caller's
already validated read-snapshot transaction, its MaterialFactScope, and exactly one
validated MaterialPageRequest or ref list.
Filters export every matching row in query order; selected refs retain their
explicit order. The 2000-row import cap does not apply to either selection.
XLSX is limited only by worksheet capacity; CSV has no worksheet row/cell cap.
write_material_file(rows, file_format) encodes those rows after the read transaction
ends and returns FileDownload(filename, mime_type, content: bytes, row_count).
"""

from __future__ import annotations

from core.errors import ValidationError
from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_identity import WorkbenchEntityIdentity
from core.models.workbench_material import normalize_material_body
from core.models.workbench_material_file import (
    COLUMNS,
    MATERIAL_COLUMNS,
    MaterialPreview,
    preview_row,
)
from core.models.workbench_resource_action import action_column_field, reject_action_row
from core.models.workbench_resource_file_source import PreparedImportSource
from core.models.workbench_resource_input import admit_decoded_business_code
from core.services.workbench import messages
from data.repositories.workbench_material_file_repo import WorkbenchMaterialFileRepository

from .bulk import full_material_snapshot
from .file_codec import read_material_file
from .queries import MaterialFactScope
from .service import (
    PreparedMaterialChange,
    WorkbenchMaterialService,
    build_create_material_values,
    material_action_policy,
    resolve_material_update_changes,
)
from .table_facts import MaterialRow


class WorkbenchMaterialFileService:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.adapter = WorkbenchMaterialService(conn, logger=logger)
        self.repo = WorkbenchMaterialFileRepository(conn, logger=logger)
        self.tx = TransactionManager(conn)

    def _prepare_source(self, content, *, file_format, mode):
        request = {"format": file_format, "mode": mode}
        source, notices = read_material_file(content, file_format)
        return PreparedImportSource.build(request, source, notices)

    def preview_import(self, content, *, file_format, mode):
        return self.preview_source(self._prepare_source(content, file_format=file_format, mode=mode))

    def preview_source(self, prepared):
        """按保留源重跑导入预检：文件不再读一遍，库里的现状在这次读事务里重新核对（剔错重检走这里）。"""
        with self.tx.transaction():
            preview, _ = self._prepare_import(prepared)
            return preview

    def _prepare_import(self, prepared):
        request = prepared.request()
        source, notices = prepared.parsed()
        # 编号列在读文件时已转成文字；没有编号（留空或这一格已报错）的行不参与查库。
        codes = set()
        for item in source:
            code = item["values"].get("business_code")
            if code is not None:
                codes.add(code)
        captured = self.repo.capture_by_codes(codes)
        planned = [self._import_row(item, captured) for item in source]
        rows = [row for row, _change in planned]
        duplicates = {}
        for row in rows:
            if row["business_code"] is not None:
                duplicates.setdefault(row["business_code"], []).append(row)
        for repeated in duplicates.values():
            if len(repeated) > 1:
                numbers = ", ".join(str(row["row"]) for row in repeated)
                for row in repeated:
                    reject_action_row(
                        row, "同一编号在文件中重复，涉及行：" + numbers, field="business_code", code="duplicate_entry"
                    )
        return MaterialPreview.build("material.import", request, rows, notices, source=prepared), planned

    def _import_row(self, source, captured):
        """Fill the preview row and build the ready-to-apply ``PreparedMaterialChange`` (or None when rejected)."""
        row = preview_row(source["row"])
        row["errors"] = list(source["errors"])
        errored_fields = {item["field"] for item in row["errors"]}
        values = source["values"]
        row["reference_fields"] = ["created_at"] if "created_at" in values else []
        code = values.get("business_code")
        prepared = None
        if code is None:
            if "business_code" not in errored_fields:
                reject_action_row(row, "物料编号不能留空，这一行没有导入。请填好编号。", field="business_code")
            return row, prepared
        row["business_code"] = code
        raw = captured["materials"].get(code)
        row["action"] = "create" if raw is None else "update"
        identity = None
        if raw is None:
            row["expected"] = {
                "identity": None,
                "material": None,
                "requirements": [],
                "identity_history": captured["identity_history"].get(code, []),
            }
            try:
                admit_decoded_business_code(code, label="物料编号")
            except ValidationError as exc:
                reject_action_row(row, exc.message, field="business_code")
        else:
            identity = WorkbenchEntityIdentity(raw["ref"], "material", code, raw["revision"], True)
            row["expected"] = full_material_snapshot(captured, identity)
        try:
            normalized = self._normalize_values(row["action"], code, values, raw)
            if not row["errors"]:
                row["input"] = normalized
                prepared = self._classify(row, raw, identity)
        except ValidationError as exc:
            # 物料取值的每个拒绝点都指明了字段。
            col_field = action_column_field(exc.field)
            if col_field not in errored_fields:
                reject_action_row(row, exc.message, field=col_field)
        return row, prepared

    @staticmethod
    def _normalize_values(action, code, values, raw):
        if raw is None:
            payload = {
                "fields": {
                    key: value for key, value in values.items() if key not in ("business_code", "label", "created_at")
                },
            }
            if "label" in values:
                payload["label"] = values["label"]
            normalized = normalize_material_body(action, payload)
            normalized["business_code"] = code
            return normalized
        fields = {
            key: value
            for key, value in values.items()
            if key not in ("business_code", "label", "created_at") and (type(value) is bool or value != raw[key])
        }
        payload = {"fields": fields}
        if "label" in values and values["label"] != raw["name"]:
            payload["label"] = values["label"]
        return normalize_material_body(action, payload)

    @staticmethod
    def _classify(row, raw, identity):
        normalized = row["input"]
        if raw is None:
            row["result"] = "new"
            return PreparedMaterialChange(
                "create", None, row["business_code"], build_create_material_values(normalized)
            )
        try:
            diff = resolve_material_update_changes(normalized, raw)
        except WorkbenchCommandRejected as exc:
            reject_action_row(row, str(exc), field=action_column_field(exc.fields[0]), code=exc.code)
            return None
        row["changes"] = {key: {"before": raw[key], "after": value} for key, value in diff.items()}
        row["result"] = "update" if diff else "unchanged"
        _, capabilities, _ = material_action_policy(raw["requirement_count"])
        row["requires_confirmation"] = bool(diff and not capabilities["material.delete"])
        if row["requires_confirmation"]:
            row["notes"].append("该物料已被批次用料使用，修改后会影响齐套核算，请核对后确认导入。")
        return PreparedMaterialChange("update", identity, identity.entity_key, diff)

    def confirm_import(self, preview):
        if not self.conn.in_transaction:
            raise RuntimeError("物料导入确认必须在外层工作台写事务中执行。")
        current, planned = self._prepare_import(preview.source)
        body = preview.check_current(current)
        outcomes = self.adapter.apply_prepared_many([change for _row, change in planned])
        results = [
            {"row": row["row"], "result": outcome.result, **outcome.data}
            for (row, _change), outcome in zip(planned, outcomes)
        ]
        result = "committed" if any(row["result"] == "committed" for row in results) else "unchanged"
        return WorkbenchCommandOutcome(result, {"rows": results, "summary": body["summary"]})

    def export_rows(self, scope: MaterialFactScope, *, request=None, selected_refs=None):
        """在调用方已验证的读快照里读完整份导出行；编码文件交给 write_material_file，在读事务结束后做。"""
        if not self.conn.in_transaction:
            raise RuntimeError("物料导出必须在调用方已验证的查询快照事务中执行。")
        rows = scope.matching_rows(request) if selected_refs is None else scope.selected_rows(selected_refs)
        return [self._export_row(row) for row in rows]

    @staticmethod
    def _export_row(row: MaterialRow):
        raw = row.raw
        exported = dict(zip(COLUMNS, (raw[key] for key in MATERIAL_COLUMNS)))
        exported["created_at"] = messages.local_created_at(raw["created_at"])
        return exported
