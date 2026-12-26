"""Preview-first batch file service, reusing existing batch validators, the one batch-creation gate and the
create-then-generate entry."""

from functools import partial
from typing import Any, Dict

from core.errors import ValidationError
from core.models.enums import BATCH_STATUS_LABELS, READY_STATUS_LABELS
from core.models.workbench_batch_file import CLEARABLE_FIELDS, COLUMNS
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.services.workbench.facts.file_writer import encode_clear_or_text

from .file_codec import read_batch_file, write_batch_file
from .file_preview import BatchImportPreview, admit_import_rows, file_batch_code, file_values
from .scope import BatchFactScope
from .service import DELETED_MATERIALS_PURGED, WorkbenchBatchService
from .template_generation import OPERATIONS_NOT_GENERATED, create_batches


class WorkbenchBatchFileService:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.domain = WorkbenchBatchService(conn, logger)

    @staticmethod
    def read(content, mode):
        """Check the mode and parse the workbook; needs no ledger, so routes do it before a read snapshot.

        每行带上这一行的批号 ``business_code``（``file_batch_code``：批次号格有字用原文，留空时按“计划号-图号”生成；生成
        不了为 ``None``，预检报行错）；计划号不过准入、生成时图号只填了空格，记成这一行的错误。``plan_code`` 是计划号格
        原文（没有这一列或真空格子为 ``None``）。
        """
        if mode not in ("overwrite", "append", "replace"):
            raise WorkbenchCommandRejected("invalid_input", "批次导入方式选得不对。", 400)
        parsed, warnings = read_batch_file(content)
        if not parsed:
            raise ValidationError("文件里一行批次数据都没有，不能用空文件清除已有资料。", field="file")
        for row in parsed:
            try:
                code = file_batch_code(row["values"])
            except ValidationError as exc:
                row["errors"].append(exc.message)
                code = None
            row["business_code"], row["plan_code"] = code, row["values"].get("计划号")
        return parsed, warnings

    @staticmethod
    def import_preview_filter(upload, mode: str) -> Dict[str, Any]:
        """构建 ``import_preview`` 读快照的按需过滤规格：只收集待点查批号与图号，拿到批头与零件后再按物理源行顺次准入。"""
        parsed, _warnings = upload
        batch_code_set = set()
        part_no_set = set()
        for row in parsed:
            code, part_no = row["business_code"], row["values"].get("图号")
            if code is not None:
                batch_code_set.add(code)
            if part_no is not None:
                part_no_set.add(part_no)
        return {
            "batch_codes": tuple(sorted(batch_code_set)),
            "part_nos": tuple(sorted(part_no_set)),
            "admit_rows": partial(admit_import_rows, parsed, mode=mode),
        }

    def preview(self, scope: BatchFactScope, mode, upload):
        parsed, warnings = upload
        facts = scope.load()
        preview = BatchImportPreview(facts, mode)
        rows = preview.rows(parsed)
        deleted = preview.deleted()
        can_confirm = not any(row["errors"] for row in rows + deleted)
        # 清除重导要删的批次里有物料需求时，带与批量删除同一条清料提醒（逐批需求数在删除项的 before 里）。
        if any(item["before"]["material_requirement_count"] for item in deleted):
            warnings = warnings + [DELETED_MATERIALS_PURGED]
        return {
            "operation": "batch.import_confirm",
            "mode": mode,
            "rows": rows,
            "deleted": deleted,
            "count": len(rows),
            "can_confirm": can_confirm,
            "warnings": warnings,
        }

    def apply(self, scope: BatchFactScope, document):
        if document["operation"] != "batch.import_confirm" or not document["can_confirm"]:
            raise WorkbenchCommandRejected("constraint_conflict", "预检里还有不能通过的行，系统一条批次都没有写入。")
        deleted_refs = [row["entity_ref"] for row in document["deleted"]]
        updated_rows = [row for row in document["rows"] if row["action"] == "update"]
        created_rows = [row for row in document["rows"] if row["action"] == "create"]
        batch_refs = deleted_refs + [row["entity_ref"] for row in updated_rows]
        relation_refs = list(
            dict.fromkeys(
                deleted_refs + [row["entity_ref"] for row in updated_rows if "quantity" in row["input"]["fields"]]
            )
        )
        material_refs = list(
            dict.fromkeys(
                row["entity_ref"]
                for row in updated_rows
                if "ready_status" in row["input"]["fields"] and "quantity" not in row["input"]["fields"]
            )
        )
        # 清除重导时库里全部批次都在待删的批头里，新增行只和文件里其他行比批号与计划号图号：不再按新批号、计划号与图号
        # 点查同一批旧记录，同计划同图号的登记表从空开始。
        lookup_rows = () if document["mode"] == "replace" else created_rows
        preparation = self.domain.import_preparation(
            scope,
            batch_refs=batch_refs,
            relation_refs=relation_refs,
            material_refs=material_refs,
            part_refs=[row["input"]["part_ref"] for row in created_rows],
            create_codes=[row["input"]["business_code"] for row in lookup_rows],
            create_plan_parts=[
                (row["input"]["plan_code"], row["input"]["part_ref"])
                for row in lookup_rows
                if row["input"]["plan_code"] is not None
            ],
        )
        # 先准备全部删除，让出它们的批号，再准备修改与新建；任何一项准备不过都还没有写入。
        deletions = [preparation.prepare("delete", {}, row["entity_ref"]) for row in document["deleted"]]
        updates = [preparation.prepare("update", row["input"], row["entity_ref"]) for row in updated_rows]
        creates = [preparation.prepare_create(row["input"]) for row in created_rows]
        self.domain.apply_prepared_many(deletions)
        updated = self.domain.apply_prepared_many(updates)
        created = create_batches(self.domain, creates)
        applied = {"update": iter(updated), "create": iter(created)}
        outcomes = []
        for row in document["rows"]:
            if row["action"] in ("skipped", "unchanged"):
                outcomes.append(
                    {"entity_ref": row["entity_ref"], "business_code": row["business_code"], "result": row["action"]}
                )
            else:
                result = next(applied[row["action"]])
                outcomes.append({**result.data, "result": result.result})
        changed = bool(document["deleted"]) or any(row["result"] == "committed" for row in outcomes)
        # 回执只给这次写入产生的提示（预检里的提示已在预检展示过）：工艺未齐的新批次只建批次，整份回执提醒一次。
        warnings = [OPERATIONS_NOT_GENERATED] if any(not result.data["operation_count"] for result in created) else []
        return WorkbenchCommandOutcome(
            "committed" if changed else "unchanged",
            {
                "items": outcomes,
                "count": len(outcomes),
                "deleted_count": len(document["deleted"]),
                "deleted_refs": [row["entity_ref"] for row in document["deleted"]],
                "mode": document["mode"],
            },
            warnings,
        )

    @staticmethod
    def export(entities):
        rows = []
        for entity in entities:
            # 与回导比对共用同一份写法，原样导回才能逐格判断“没动”。
            data = file_values(entity)
            # 有效齐套算不出时是 None，导出留空。
            effective_ready = entity["display_ready_status"]
            rows.append(
                [
                    encode_clear_or_text(data[key], clearable=key in CLEARABLE_FIELDS)
                    if data[key] is None or type(data[key]) is str
                    else data[key]
                    for key in COLUMNS
                ]
                + [
                    BATCH_STATUS_LABELS[entity["status"]],
                    None if effective_ready is None else READY_STATUS_LABELS[effective_ready],
                ]
            )
        return write_batch_file(rows)
