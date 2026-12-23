"""Per-row batch import validation and the complete replacement deletion set."""

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from core.errors import BusinessError, ValidationError
from core.models.enums import BATCH_PRIORITY_LABELS, READY_STATUS_LABELS
from core.models.workbench_batch import FIELDS, entry_code, is_blank, resolve_batch_code, text
from core.models.workbench_batch_file import HEADER_FIELDS, HEADERS
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.common.excel_validators import get_batch_row_validate_and_normalize
from core.services.process.workflow_state import project_part_workflow

from .facts import index_relations, require_deletable
from .projection import active_entity_refs, entity_ref, stored_batch_fields
from .service import PlanPartRegistry, batch_update_relation_need, resolve_batch_update
from .template_generation import require_template_demand, templates_by_part

# 原样回导时逐格比对的列：六个维护字段；批次号、计划号和图号另有规则。
_COMPARED = tuple(header for header in HEADERS if HEADER_FIELDS[header] in FIELDS)
_REMEDY = "请修正后重新导入。"
_BLANK_PART_FOR_CODE = "图号只填了空格。批次号留空时按“计划号-图号”生成，请填写图号。"
_BLANK_PART_FOR_NEW = "图号只填了空格。新增批次必须填写图号。"


def file_field_values(fields):
    """批次六个维护字段在导出文件里的写法；导出与回导逐格比对共用同一格式化口径。"""
    values = dict(fields)
    values["priority"] = BATCH_PRIORITY_LABELS[values["priority"]]
    values["ready_status"] = READY_STATUS_LABELS[values["ready_status"]]
    return values


def file_values(entity):
    """批次在导出文件里九个可填列的写法；回导时据此判断哪一格原样没动。"""
    return {
        "business_code": entity["business_code"],
        "plan_code": entity["plan_code"],
        "part_no": entity["relationships"]["part_no"],
        **file_field_values(entity["fields"]),
    }


def file_batch_code(values) -> Optional[str]:
    """文件一行的批号，读文件时算一次，点查、去重、预检与确认都用它：批次号格有字就是原文（已有批次按原值精确匹配，
    新增行在预检里过建批的编号准入）；批次号格真空、计划号格有字时，计划号先过同一道准入，再与图号拼成“计划号-图号”；
    图号格真空时生成不了，为 ``None``。计划号不过准入、图号格只填了空格时抛 ``ValidationError``。"""
    code, plan_code, part_no = values["批次号"], values.get("计划号"), values.get("图号")
    if code is not None or plan_code is None:
        return code
    plan_code = entry_code(plan_code, "plan_code", _REMEDY)
    if part_no is None:
        return None
    if is_blank(part_no):
        raise ValidationError(_BLANK_PART_FOR_CODE, field="part_no")
    return resolve_batch_code(None, plan_code, part_no)


def _quantity_error(code, quantity, exc: ValidationError) -> str:
    """数量列超出工序总工时上限的行错误：点名批次号、这一行的数量与超限的那道工序（``exc`` 的文案）。"""
    return f"批次“{code}”的数量 {quantity} 件：{exc.message}"


def _identity_mismatch(code, label, stored, given):
    have = f"{label}是“{stored}”" if stored is not None else f"没有{label}"
    return f"批次号“{code}”已存在，{have}，与文件里的“{given}”不一致，没有导入。"


def _kept_identity_error(mode, code, values, batch) -> Optional[str]:
    """已有批次（覆盖或只新增）的图号与计划号：真空格子沿用库里的值、不核对；只填了空格时点名说留空才是沿用；填了就按
    原文核对：只新增时不一致就不导入，覆盖时图号由单元格校验报错，计划号建好后不能改。"""
    part_no, plan_code = values.get("图号"), values.get("计划号")
    for label, given in (("图号", part_no), ("计划号", plan_code)):
        if given is not None and is_blank(given):
            return f"{label}只填了空格。维护已有批次时{label}留空就沿用原{label}。"
    if mode == "append" and part_no is not None and part_no != batch["part_no"]:
        return _identity_mismatch(code, "图号", batch["part_no"], part_no)
    if plan_code is None or plan_code == batch["plan_code"]:
        return None
    if mode == "append":
        return _identity_mismatch(code, "计划号", batch["plan_code"], plan_code)
    return f"批次“{code}”建好后不能修改计划号；录错请删除后重新建立。"


def _kept(original, fields):
    """文件里和导出写法一模一样的格子（类型也要相同，免得 True 和 1 算成一样）。"""
    exported = file_field_values(fields)
    return {
        key
        for key in _COMPARED
        if original.get(key) not in (None, "")
        and type(original[key]) is type(exported[HEADER_FIELDS[key]])
        and original[key] == exported[HEADER_FIELDS[key]]
    }


def _cell_error(mode, source, batch, kept, validator) -> Optional[str]:
    """按导入规则原地补齐、规范化 ``source`` 的各格；有格子不能用时返回中文提示。

    已有批次没填的图号、数量沿用库里的值，填了别的图号不能导入。原样没动的旧值不校验也不写回：带时间的交期照旧保留，
    备注首尾空格也不被去掉；数量是必填项，没改也照常校验，且每条通过前置准入的物理行只解析一次。
    """
    if batch is not None and mode != "replace":
        if source["图号"] is None:
            source["图号"] = batch["part_no"]
        if source["数量"] in (None, ""):
            source["数量"] = batch["quantity"]
    elif source["图号"] is None:
        return "新增批次必须填写图号。"
    elif is_blank(source["图号"]):
        return _BLANK_PART_FOR_NEW
    if type(source["数量"]) is bool:
        return "数量要填数字，不能填「是/否」。"
    for key in kept:
        if key != "数量":
            source[key] = None
    error = validator(source)
    if error is not None:
        return error
    if batch is not None and mode != "replace" and source["图号"] != batch["part_no"]:
        return "已有批次不能在普通导入中切换图号。"
    return None


@dataclass(frozen=True)
class AdmittedImportRow:
    """单条物理源行在批头与零件点查后的准入结果，按行持有、互不串行。"""

    row_no: int
    business_code: Optional[str]
    plan_code: Optional[str]
    outcome: str
    errors: Tuple[str, ...] = ()
    batch: Optional[Mapping[str, Any]] = None
    before_fields: Optional[Dict[str, Any]] = None
    part_no: Optional[str] = None
    fields: Optional[Dict[str, Any]] = None
    create: bool = False


@dataclass(frozen=True)
class AdmittedImportBatch:
    """整份文件按物理源行顺次准入的结果，以及供读快照按需点查的关联/物料/主批反连接目标集合。"""

    rows: Tuple[AdmittedImportRow, ...]
    full_ids: Tuple[str, ...]
    material_only_ids: Tuple[str, ...]
    plan_part_pairs: Tuple[Tuple[str, str], ...]
    #: 新建行里零件工艺已齐（建好就按模板生成工序）的图号：预检按它们读现用模板，核对各行数量下的总工时上限。
    template_part_nos: Tuple[str, ...]


def admit_import_rows(
    parsed: Sequence[Mapping[str, Any]],
    existing: Mapping[str, Mapping[str, Any]],
    parts: Mapping[str, Mapping[str, Any]],
    *,
    mode: str,
) -> AdmittedImportBatch:
    """拿到批量点查到的已有批头与零件后，按物理源行顺次完成前置编号/重复/存量身份检查与单元格准入。"""
    validator = get_batch_row_validate_and_normalize(parts_cache=parts)
    seen: Set[str] = set()
    admitted: List[AdmittedImportRow] = []
    full_ids: List[str] = []
    material_only_ids: List[str] = []
    plan_part_pairs: Set[Tuple[str, str]] = set()
    template_part_nos: Set[str] = set()

    for item in parsed:
        row_no, code, plan_code, values = item["row"], item["business_code"], item["plan_code"], item["values"]
        if item["errors"]:
            admitted.append(AdmittedImportRow(row_no, code, plan_code, "rejected", errors=tuple(item["errors"])))
            continue
        if code is None:
            admitted.append(
                AdmittedImportRow(
                    row_no,
                    code,
                    plan_code,
                    "rejected",
                    errors=("请填写批次号，或填写计划号和图号由系统生成批次号。",),
                )
            )
            continue
        batch = existing.get(code)
        create = batch is None or mode == "replace"
        if create and values["批次号"] is not None:
            try:
                entry_code(code, "business_code", _REMEDY)
                entry_code(plan_code, "plan_code", _REMEDY)
            except ValidationError as exc:
                admitted.append(AdmittedImportRow(row_no, code, plan_code, "rejected", errors=(exc.message,)))
                continue
        if code in seen:
            dup_part = values.get("图号") if create else None
            if create and mode != "replace" and plan_code is not None and dup_part is not None:
                plan_part_pairs.add((plan_code, dup_part))
            admitted.append(AdmittedImportRow(row_no, code, plan_code, "duplicate", part_no=dup_part, create=create))
            continue
        seen.add(code)
        if batch is not None and not create:
            identity_error = _kept_identity_error(mode, code, values, batch)
            if identity_error is not None:
                admitted.append(
                    AdmittedImportRow(row_no, code, plan_code, "rejected", errors=(identity_error,), batch=batch)
                )
                continue
            if mode == "append":
                admitted.append(AdmittedImportRow(row_no, code, plan_code, "skipped", batch=batch))
                continue
            before_fields = stored_batch_fields(batch)
            kept = _kept(values, before_fields)
        else:
            before_fields = None
            kept = ()
        source = {key: values.get(key) for key in HEADERS}
        cell_error = _cell_error(mode, source, batch, kept, validator)
        if cell_error is not None:
            admitted.append(AdmittedImportRow(row_no, code, plan_code, "rejected", errors=(cell_error,), batch=batch))
            continue
        fields = {
            HEADER_FIELDS[key]: value
            for key, value in source.items()
            if HEADER_FIELDS[key] in FIELDS and (create or values.get(key) not in (None, "") and key not in kept)
        }
        if "remark" in fields:
            try:
                fields["remark"] = text(fields["remark"], "fields.remark", nullable=True)
            except ValidationError as exc:
                admitted.append(
                    AdmittedImportRow(row_no, code, plan_code, "rejected", errors=(exc.message,), batch=batch)
                )
                continue
        if create:
            part_no = source["图号"]
            if mode != "replace" and plan_code is not None:
                plan_part_pairs.add((plan_code, part_no))
            if project_part_workflow(parts[part_no])["ready"]:
                template_part_nos.add(part_no)
            admitted.append(
                AdmittedImportRow(
                    row_no,
                    code,
                    plan_code,
                    "create",
                    batch=batch,
                    part_no=part_no,
                    fields=fields,
                    create=True,
                )
            )
            continue
        if not fields:
            admitted.append(AdmittedImportRow(row_no, code, plan_code, "unchanged", batch=batch))
            continue
        assert batch is not None
        need = batch_update_relation_need(fields, batch)
        if need == "full":
            full_ids.append(code)
        elif need == "materials":
            material_only_ids.append(code)
        admitted.append(
            AdmittedImportRow(
                row_no,
                code,
                plan_code,
                "update",
                batch=batch,
                before_fields=before_fields,
                fields=fields,
            )
        )

    return AdmittedImportBatch(
        rows=tuple(admitted),
        full_ids=tuple(full_ids),
        material_only_ids=tuple(material_only_ids),
        plan_part_pairs=tuple(sorted(plan_part_pairs)),
        template_part_nos=tuple(sorted(template_part_nos)),
    )


class BatchImportPreview:
    def __init__(self, facts, mode):
        self.facts = facts
        self.mode = mode
        self.parts = {row["part_no"]: row for row in facts["Parts"]}
        self.refs = active_entity_refs(facts)
        self._relations_index = None
        self.existing = {row["batch_id"]: row for row in facts["Batches"]}
        # 新建行要生成工序的零件的现用模板工序，与批头同一读快照读出（``AdmittedImportBatch.template_part_nos``）。
        self.templates = templates_by_part(facts["PartOperations"])
        # 清除重导先删全部旧批次，新建行只和文件里其他行比计划号与图号。
        self.plan_parts = PlanPartRegistry({} if mode == "replace" else facts["plan_part_batches"])

    def _relations(self, batch):
        """整份文件共用按同一份数据建好的关联索引，仅在改量或替换删除时按需构造。"""
        if self._relations_index is None:
            self._relations_index = index_relations(self.facts)
        return self._relations_index[batch["batch_id"]]

    def _has_materials(self, batch):
        return batch["batch_id"] in self.facts["material_batch_ids"]

    def rows(self, parsed):
        admitted = (
            admit_import_rows(parsed, existing=self.existing, parts=self.parts, mode=self.mode).rows
            if self.mode == "replace"
            else self.facts["admitted_import_rows"]
        )
        return [self._materialize(item) for item in admitted]

    def _materialize(self, item: AdmittedImportRow):
        row = {
            "row": item.row_no,
            "business_code": item.business_code,
            "plan_code": item.plan_code,
            "errors": list(item.errors),
            "action": "rejected",
            "input": None,
            "entity_ref": None if item.batch is None else entity_ref(self.refs, "batch", item.business_code),
            "before": None,
            "will_generate_operations": False,
            "readiness": None,
        }
        if item.outcome == "rejected":
            return row
        if item.outcome == "duplicate":
            try:
                if item.create and item.part_no is not None:
                    self.plan_parts.require_available(item.plan_code, item.part_no)
            except BusinessError as exc:
                row["errors"] = [exc.message]
            else:
                row["errors"] = ["文件内有重复批次号。"]
            return row
        if item.outcome in ("skipped", "unchanged"):
            row["action"] = item.outcome
            return row
        if item.outcome == "create":
            assert item.part_no is not None and item.business_code is not None and item.fields is not None
            try:
                self.plan_parts.require_available(item.plan_code, item.part_no)
            except BusinessError as exc:
                row["errors"] = [exc.message]
                return row
            generates = project_part_workflow(self.parts[item.part_no])["ready"]
            if generates:
                try:
                    require_template_demand(self.templates[item.part_no], item.fields["quantity"])
                except ValidationError as exc:
                    row["errors"] = [_quantity_error(item.business_code, item.fields["quantity"], exc)]
                    return row
            self.plan_parts.reserve(item.plan_code, item.part_no, item.business_code)
            row["action"] = "create"
            row["input"] = {
                "business_code": item.business_code,
                "plan_code": item.plan_code,
                "part_ref": entity_ref(self.refs, "part", item.part_no),
                "fields": item.fields,
            }
            row["will_generate_operations"] = generates
            return row
        assert item.batch is not None and item.fields is not None
        batch = item.batch
        try:
            changes, mark_review = resolve_batch_update(
                item.fields,
                batch,
                has_materials=lambda: self._has_materials(batch),
                relations=lambda: self._relations(batch),
            )
        except WorkbenchCommandRejected as exc:
            row["errors"] = [str(exc)]
            return row
        except ValidationError as exc:
            row["errors"] = [_quantity_error(item.business_code, item.fields["quantity"], exc)]
            return row
        if not changes:
            row["action"] = "unchanged"
            return row
        row["action"] = "update"
        row["input"] = {"fields": changes}
        row["before"] = {"ref": row["entity_ref"], "business_code": item.business_code, "fields": item.before_fields}
        if "quantity" in changes or "ready_status" in changes:
            # 改量或改维护标记时，规则已经看过这批有没有物料需求：有物料需求只能是改量，改完物料行待复核，详情与列表显示
            # 待核对（null）；没有物料需求时有效齐套就是写入的维护标记。
            mark = changes["ready_status"] if "ready_status" in changes else batch["ready_status"]
            row["readiness"] = {
                "ready_status": mark,
                "display_ready_status": None if mark_review else mark,
                "material_review_required": mark_review,
            }
        return row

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
            "material_requirement_count": len(relations["materials"]),
        }
        item = {"entity_ref": ref, "before": before, "errors": []}
        try:
            require_deletable(relations)
        except WorkbenchCommandRejected as exc:
            item["errors"].append(str(exc))
        return item
