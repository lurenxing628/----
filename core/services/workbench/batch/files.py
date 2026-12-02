"""Preview-first batch file service, reusing existing batch validators and CRUD."""

from typing import Any, Dict, Optional, cast

from core.errors import ValidationError
from core.models.enums import BATCH_STATUS_LABELS, READY_STATUS_LABELS
from core.models.workbench_batch import BATCH_QUANTITY_MAX, PYTHON38_ISSPACE_CHARS
from core.models.workbench_batch_file import COLUMNS, HEADERS
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.shared.strict_parse import parse_required_int

from .file_codec import read_batch_file, write_batch_file
from .file_preview import BatchImportPreview, file_values
from .scope import BatchFactScope
from .service import WorkbenchBatchService


def _nonblank_stripped(value: Any) -> Optional[str]:
    if type(value) is not str:
        return None
    stripped = value.strip(PYTHON38_ISSPACE_CHARS)
    return stripped or None


class WorkbenchBatchFileService:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.domain = WorkbenchBatchService(conn, logger)

    @staticmethod
    def read(content, mode):
        """Check the mode and parse the workbook; needs no ledger, so routes do it before a read snapshot."""
        if mode not in ("overwrite", "append", "replace"):
            raise WorkbenchCommandRejected("invalid_input", "批次导入方式选得不对。", 400)
        parsed, warnings = read_batch_file(content)
        if not parsed:
            raise ValidationError("文件里一行批次数据都没有，不能用空文件清除已有资料。", field="file")
        for row in parsed:
            values = row["values"]
            row["stripped_code"] = _nonblank_stripped(values.get("批次号"))
            row["stripped_part"] = _nonblank_stripped(values.get("图号"))
        return parsed, warnings

    @staticmethod
    def import_preview_filter(upload, mode: str) -> Dict[str, Any]:
        """构建 ``import_preview`` 读快照的按需过滤条件：append 无需关联，overwrite 按行意图仅在需要时取关联。"""
        parsed, _warnings = upload
        batch_code_set = set()
        part_no_set = set()
        seen = set()
        quantity_by_code: Dict[str, int] = {}
        quantity_errors_by_code: Dict[str, str] = {}
        ready_by_code: Dict[str, Any] = {}
        for row in parsed:
            values = row["values"]
            if row["stripped_code"] is not None:
                batch_code_set.add(values["批次号"])
            if row["stripped_part"] is not None:
                part_no_set.add(values["图号"])
            if mode != "overwrite" or row["errors"] or row["stripped_code"] is None:
                continue
            code = values["批次号"]
            if code in seen:
                continue
            seen.add(code)
            qty = values.get("数量")
            if qty not in (None, "") and type(qty) is not bool:
                try:
                    quantity_by_code[code] = parse_required_int(
                        qty, field="数量", min_value=1, max_value=BATCH_QUANTITY_MAX
                    )
                except ValidationError as exc:
                    quantity_errors_by_code[code] = exc.message
            ready = values.get(HEADERS[5])
            if ready not in (None, ""):
                ready_by_code[code] = ready
        return {
            "batch_codes": tuple(sorted(batch_code_set)),
            "part_nos": tuple(sorted(part_no_set)),
            "import_mode": mode,
            "quantity_values_by_code": quantity_by_code,
            "quantity_errors_by_code": quantity_errors_by_code,
            "ready_values_by_code": ready_by_code,
        }

    def preview(self, scope: BatchFactScope, mode, upload):
        parsed, warnings = upload
        facts = scope.load()
        if mode == "overwrite":
            query_filter = cast(Dict[str, Any], scope.query_filter)
            parsed_quantities = query_filter["quantity_values_by_code"]
            parsed_quantity_errors = query_filter["quantity_errors_by_code"]
        else:
            parsed_quantities = {}
            parsed_quantity_errors = {}
        preview = BatchImportPreview(
            facts,
            mode,
            parsed_quantities=parsed_quantities,
            parsed_quantity_errors=parsed_quantity_errors,
        )
        rows = [preview.row(row) for row in parsed]
        deleted = preview.deleted()
        can_confirm = not any(row["errors"] for row in rows + deleted)
        return {"operation": "batch.import_confirm", "mode": mode,
                "rows": rows, "deleted": deleted, "count": len(rows), "can_confirm": can_confirm,
                "warnings": warnings}

    def apply(self, scope: BatchFactScope, document):
        if document["operation"] != "batch.import_confirm" or not document["can_confirm"]:
            raise WorkbenchCommandRejected("constraint_conflict", "预检里还有不能通过的行，系统一条批次都没有写入。")
        deleted_refs = [row["entity_ref"] for row in document["deleted"]]
        updated_rows = [row for row in document["rows"] if row["action"] == "update"]
        created_rows = [row for row in document["rows"] if row["action"] == "create"]
        batch_refs = deleted_refs + [row["entity_ref"] for row in updated_rows]
        relation_refs = list(dict.fromkeys(
            deleted_refs + [
                row["entity_ref"]
                for row in updated_rows
                if "quantity" in row["input"]["fields"]
            ]
        ))
        material_refs = list(dict.fromkeys(
            row["entity_ref"]
            for row in updated_rows
            if "ready_status" in row["input"]["fields"] and "quantity" not in row["input"]["fields"]
        ))
        part_refs = [row["input"]["part_ref"] for row in created_rows]
        create_codes = [row["input"]["business_code"] for row in created_rows]
        preparation = self.domain.import_preparation(
            scope,
            batch_refs=batch_refs,
            relation_refs=relation_refs,
            material_refs=material_refs,
            part_refs=part_refs,
            create_codes=create_codes,
        )
        deletions = [preparation.prepare("delete", {}, row["entity_ref"]) for row in document["deleted"]]
        changes = [(row, preparation.prepare(row["action"], row["input"], row["entity_ref"]))
                   for row in document["rows"] if row["action"] not in ("skipped", "unchanged")]
        self.domain.apply_prepared_many(deletions)
        applied = iter(self.domain.apply_prepared_many([change for _row, change in changes]))
        outcomes = []
        for row in document["rows"]:
            if row["action"] in ("skipped", "unchanged"):
                outcomes.append({"entity_ref": row["entity_ref"], "business_code": row["business_code"], "result": row["action"]})
            else:
                result = next(applied)
                outcomes.append({**result.data, "result": result.result})
        changed = bool(document["deleted"]) or any(row["result"] == "committed" for row in outcomes)
        return WorkbenchCommandOutcome("committed" if changed else "unchanged", {"items": outcomes, "count": len(outcomes),
            "deleted_count": len(document["deleted"]), "deleted_refs": [row["entity_ref"] for row in document["deleted"]],
            "mode": document["mode"]}, document["warnings"])

    @staticmethod
    def export(entities):
        rows = []
        for entity in entities:
            # 与回导比对共用同一份写法，原样导回才能逐格判断“没动”。
            data = file_values(entity)
            # 有效齐套算不出时是 None，导出留空。
            effective_ready = entity["display_ready_status"]
            rows.append([data[key] for key in COLUMNS] + [
                BATCH_STATUS_LABELS[entity["status"]],
                None if effective_ready is None else READY_STATUS_LABELS[effective_ready],
            ])
        return write_batch_file(rows)
