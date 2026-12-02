"""Per-row batch import validation and the complete replacement deletion set."""

from typing import Dict, Optional

from core.errors import ValidationError
from core.models.enums import BATCH_PRIORITY_LABELS, READY_STATUS_LABELS
from core.models.workbench_batch import FIELDS, admit_stripped_batch_code, text
from core.models.workbench_batch_file import HEADER_FIELDS, HEADERS
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.common.excel_validators import get_batch_row_validate_and_normalize

from .facts import index_relations, require_deletable
from .projection import active_entity_refs, entity_ref, stored_batch_fields
from .service import resolve_batch_update

# 原样回导时逐格比对的列；批次号和图号另有规则。
_COMPARED = HEADERS[2:]


def file_field_values(fields):
    """批次六个维护字段在导出文件里的写法；导出与回导逐格比对共用同一格式化口径。"""
    values = dict(fields)
    values["priority"] = BATCH_PRIORITY_LABELS[values["priority"]]
    values["ready_status"] = READY_STATUS_LABELS[values["ready_status"]]
    return values


def file_values(entity):
    """批次在导出文件里八列的写法；回导时据此判断哪一格原样没动。"""
    return {
        "business_code": entity["business_code"],
        "part_no": entity["relationships"]["part_no"],
        **file_field_values(entity["fields"]),
    }


class BatchImportPreview:
    def __init__(
        self,
        facts,
        mode,
        *,
        parsed_quantities: Dict[str, int],
        parsed_quantity_errors: Dict[str, str],
    ):
        self.facts = facts
        self.mode = mode
        self.parts = {row["part_no"]: row for row in facts["Parts"]}
        self.refs = active_entity_refs(facts)
        self._relations_index = None
        self.existing = {row["batch_id"]: row for row in facts["Batches"]}
        self._parsed_quantities = parsed_quantities
        self._parsed_quantity_errors = parsed_quantity_errors
        self.validator = get_batch_row_validate_and_normalize(parts_cache=self.parts)
        self.seen = set()

    def _relations(self, batch):
        """整份文件共用按同一份数据建好的关联索引，仅在改量或替换删除时按需构造。"""
        if self._relations_index is None:
            self._relations_index = index_relations(self.facts)
        return self._relations_index[batch["batch_id"]]

    def _has_materials(self, batch):
        return batch["batch_id"] in self.facts["material_batch_ids"]

    def row(self, parsed):
        raw_code = parsed["values"].get("批次号")
        row = {"row": parsed["row"], "business_code": raw_code if type(raw_code) is str else None,
               "errors": parsed["errors"], "action": "rejected", "input": None,
               "entity_ref": None, "before": None}
        if row["errors"]:
            return row
        try:
            error = self._plan(row, parsed, raw_code)
        except ValidationError as exc:
            # 公共的批次号、备注准入拒绝：行错误只要它的中文提示，不带错误码。
            error = exc.message
        except WorkbenchCommandRejected as exc:
            error = str(exc)
        if error is not None:
            row.update(action="rejected", input=None, errors=[error])
        return row

    def _plan(self, row, parsed, raw_code) -> Optional[str]:
        """把这一行的计划动作写进 ``row``；本地行校验不通过时返回中文提示。"""
        stripped_code = parsed["stripped_code"]
        if stripped_code is None:
            return "请将批次号和图号设为文本格式，保留前导零。"
        if raw_code in self.seen:
            return "文件内有重复批次号。"
        self.seen.add(raw_code)
        batch = self.existing.get(raw_code)
        create = batch is None or self.mode == "replace"
        if create:
            admit_stripped_batch_code(raw_code, stripped_code, "批次号不能有首尾空格，请修正后重新导入。")
        if batch is not None:
            row["entity_ref"] = entity_ref(self.refs, "batch", raw_code)
            if self.mode == "append":
                row["action"] = "skipped"
                return None
            before_fields = stored_batch_fields(batch)
            kept = self._kept(parsed["values"], before_fields) if self.mode == "overwrite" else ()
        else:
            before_fields = None
            kept = ()
        source = {key: parsed["values"].get(key) for key in HEADERS}
        error = self._cell_error(source, parsed, batch, kept)
        if error is not None:
            return error
        planned = self._planned(source, parsed["values"], batch, kept, create=create)
        row.update(planned)
        if planned["action"] == "update":
            row["before"] = {"ref": row["entity_ref"], "business_code": raw_code, "fields": before_fields}
        return None

    def _cell_error(self, source, parsed, batch, kept) -> Optional[str]:
        """按导入规则原地补齐、规范化 ``source`` 的各格；有格子不能用时返回中文提示。

        已有批次没填的图号、数量沿用库里的值，填了别的图号不能导入。原样没动的旧值不校验也不写回：带时间的交期照旧保留，
        备注首尾空格也不被去掉；数量是必填项，没改也照常校验。
        """
        code = source["批次号"]
        if code in self._parsed_quantities:
            source["数量"] = self._parsed_quantities[code]
        part_inherited = False
        if batch is not None and self.mode != "replace":
            if source["图号"] in (None, ""):
                source["图号"] = batch["part_no"]
                part_inherited = True
            if source["数量"] in (None, ""):
                source["数量"] = batch["quantity"]
        if not part_inherited and parsed["stripped_part"] is None:
            return "新增批次必须填写图号，请按文本填写并保留前导零。"
        if type(source["数量"]) is bool:
            return "数量要填数字，不能填「是/否」。"
        if code in self._parsed_quantity_errors and source["图号"] in self.parts:
            return self._parsed_quantity_errors[code]
        for key in kept:
            if key != "数量":
                source[key] = None
        error = self.validator(source)
        if error is not None:
            return error
        if batch is not None and self.mode != "replace" and source["图号"] != batch["part_no"]:
            return "已有批次不能在普通导入中切换图号。"
        return None

    def _planned(self, source, original, batch, kept, *, create):
        fields = {
            HEADER_FIELDS[key]: value
            for key, value in source.items()
            if HEADER_FIELDS[key] in FIELDS and (create or original.get(key) not in (None, "") and key not in kept)
        }
        if "remark" in fields:
            fields["remark"] = text(fields["remark"], "fields.remark", nullable=True)
        if create:
            return {
                "action": "create",
                "input": {
                    "business_code": source["批次号"],
                    "part_ref": entity_ref(self.refs, "part", source["图号"]),
                    "fields": fields,
                },
            }
        if not fields:
            return {"action": "unchanged"}
        changes, _mark_review = resolve_batch_update(
            fields,
            batch,
            has_materials=lambda: self._has_materials(batch),
            relations=lambda: self._relations(batch),
        )
        if not changes:
            return {"action": "unchanged"}
        return {"action": "update", "input": {"fields": changes}}

    @staticmethod
    def _kept(original, fields):
        """文件里和导出写法一模一样的格子（类型也要相同，免得 True 和 1 算成一样）。"""
        exported = file_field_values(fields)
        return {key for key in _COMPARED if original.get(key) not in (None, "")
                and type(original[key]) is type(exported[HEADER_FIELDS[key]]) and original[key] == exported[HEADER_FIELDS[key]]}

    def deleted(self):
        if self.mode != "replace":
            return []
        return [self._deletion(batch) for batch in self.facts["Batches"]]

    def _deletion(self, batch):
        ref = entity_ref(self.refs, "batch", batch["batch_id"])
        relations = self._relations(batch)
        before = {
            "ref": ref,
            "business_code": batch["batch_id"],
            "operation_count": len(relations["operations"]),
        }
        item = {"entity_ref": ref, "before": before, "errors": []}
        try:
            require_deletable(relations)
        except WorkbenchCommandRejected as exc:
            item["errors"].append(str(exc))
        return item
