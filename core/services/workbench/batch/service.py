"""Prepare batch changes from bounded captures, then apply them in the command transaction."""

from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Set, Tuple

from core.errors import BusinessError, ErrorCode, ValidationError
from core.models.batch import Batch
from core.models.workbench_batch import normalize_batch_fields, text
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from data.repositories.batch_material_repo import BatchMaterialRepository
from data.repositories.batch_repo import BatchRepository
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository

from .facts import index_relations, require_deletable, require_delete_allowed, require_unreferenced
from .scope import BatchFactScope

# 数量、优先级与初始齐套状态不在这里：Batches.quantity 与 Batches.priority 由表级 CHECK 约束保证合法，
# 复制与拆分的齐套状态由本次内部逻辑给出，仅无 DDL CHECK 的可空存储字段在此准入。
_STORED_LABELS = {"fields.due_date": "交期", "fields.ready_date": "齐套日期",
                  "fields.remark": "备注", "part_name": "零件名称"}


@contextmanager
def stored_batch_values(ref, source, verb):
    """复制、拆分沿用原批次在库里的值；准入不过时点名是哪个原批次的哪一项，不当成这次填错。"""
    try:
        yield
    except ValidationError as exc:
        field = exc.field
        code, label = source["batch_id"], _STORED_LABELS[field]
        remedy = ("零件名称在批次里改不了，请联系维护人员核对这个批次的资料。" if field == "part_name"
                  else f"请先打开这个批次，把{label}核对改好后再{verb}。")
        raise WorkbenchCommandRejected(
            "constraint_conflict", f"原批次“{code}”在系统里存的{label}不对，这次没有{verb}。{remedy}",
            conflicts=[{"entity_ref": ref, "business_code": code, "field": field}]) from exc


def batch_update_relation_need(fields: Mapping[str, Any], batch: Mapping[str, Any]) -> str:
    """批次更新对关联事实的最小需求：改量需完整保护关联，仅改齐套只需物料存在性，仅改备注/优先级/交期/齐套日期无需关联。"""
    if "quantity" in fields and fields["quantity"] != batch["quantity"]:
        return "full"
    if "ready_status" in fields and fields["ready_status"] != batch["ready_status"]:
        return "materials"
    return "none"


def resolve_batch_update(
    fields: Mapping[str, Any],
    batch: Mapping[str, Any],
    *,
    has_materials: Callable[[], bool],
    relations: Callable[[], Mapping[str, Any]],
) -> Tuple[Dict[str, Any], bool]:
    """单一事实源：表单、批量修改与导入共用变更分类与改量/齐套规则，按需才加载物料存在性或完整关联。"""
    need = batch_update_relation_need(fields, batch)
    if need == "none":
        return {key: value for key, value in fields.items() if batch[key] != value}, False
    if need == "materials":
        if has_materials():
            raise WorkbenchCommandRejected(
                "constraint_conflict",
                "此批次的齐套按物料需求计算，请在物料需求中核对需求量和到料量。",
            )
        return {key: value for key, value in fields.items() if batch[key] != value}, False
    return resolve_batch_material_readiness_update(fields, batch, relations())


def _quantity_material_readiness_update(
    fields: Mapping[str, Any],
    batch: Mapping[str, Any],
    relations: Mapping[str, Any],
) -> Tuple[Dict[str, Any], bool]:
    has_materials = bool(relations["materials"])
    if has_materials and "ready_status" in fields and fields["ready_status"] != "no":
        raise WorkbenchCommandRejected(
            "constraint_conflict",
            "此批次的齐套按物料需求计算，修改数量后需重新核对物料，不能同时设为齐套或部分齐套。",
        )
    changes = {key: value for key, value in fields.items() if batch[key] != value}
    if has_materials:
        changes["ready_status"] = "no"
    return changes, has_materials


def resolve_batch_material_readiness_update(
    fields: Mapping[str, Any],
    batch: Mapping[str, Any],
    relations: Mapping[str, Any],
) -> Tuple[Dict[str, Any], bool]:
    """单一事实源：表单与导入共用同一套改量/齐套校验与派生规则（调用方已由 ``resolve_batch_update`` 确认改量）。

    ``fields`` 为调用方提交的字段（表单在 diff 过滤前传入原始提交，导入已剔除原样未动列）：
    有物料且改量时，齐套省略、原样回导旧值或显式填 ``no`` 均放行并派生 ``ready_status='no'`` 与待复核；
    显式提交 ``yes`` 或 ``partial`` 一致拒绝。
    """
    require_unreferenced(relations)
    return _quantity_material_readiness_update(fields, batch, relations)


@dataclass(frozen=True)
class LocatedBatchTarget:
    """Single-batch write target verified in lock layers ① (404) and ② (permanent protection)."""

    batch: Dict[str, Any]
    relations: Optional[Dict[str, Any]] = None


@dataclass
class BatchChange:
    action: str
    business_code: str
    entity_ref: Optional[str]
    fields: Dict[str, Any]
    created: Optional[Batch] = None
    mark_material_review: bool = False


class BatchChangePreparation:
    """Current rows, identities and relations shared by every change before the first write."""

    scope: BatchFactScope
    facts: Any

    def __init__(
        self,
        scope: BatchFactScope,
        *,
        tables: Optional[Dict[str, Any]] = None,
        relation_refs: Optional[Sequence[str]] = None,
        material_batch_ids: Optional[Set[str]] = None,
    ):
        self.scope = scope
        self.facts = scope.current_facts()
        self._relation_refs = tuple(relation_refs) if relation_refs is not None else None
        self._material_batch_ids = material_batch_ids
        if self.facts is None and tables is None and scope.mode in ("single_instance", "single_create"):
            self.identities = {}
            self.batches = {}
            self.parts = {}
            self.used_codes = set()
        else:
            loaded = tables if tables is not None else (self.facts if self.facts is not None else scope.entity_tables())
            self.identities = {row["ref"]: row for row in loaded["WorkbenchEntityRefs"] if row["active"]}
            self.batches = {row["batch_id"]: row for row in loaded["Batches"]}
            self.parts = {row["part_no"]: row for row in loaded["Parts"]}
            self.used_codes = set(loaded.get("batch_codes", self.batches))
        self._relations = None

    @property
    def relations(self):
        if self._relations is None:
            if self.facts is None:
                if self._relation_refs is not None:
                    revisions = self.scope.revisions or self.scope.reader.read_revisions()
                    raw = self.scope.reader.capture_closure(self._relation_refs, revisions=revisions)
                    self.facts = self.scope.reader.project_captured(raw, material_day=self.scope.material_day)
                else:
                    self.facts = self.scope.load()
            self._relations = index_relations(self.facts)
        return self._relations

    def resolve(self, ref, kind):
        identity = self.identities.get(ref)
        if identity is None or identity["kind"] != kind:
            raise WorkbenchCommandRejected("entity_not_found", "这条记录已经不在了，请刷新后重新选择。", 404)
        return identity["entity_key"]

    def _resolve_single_part(self, part_ref: str) -> Dict[str, Any]:
        part = self.scope.reader.repo.active_part_by_ref(part_ref)
        if part is None:
            raise WorkbenchCommandRejected("entity_not_found", "这条记录已经不在了，请刷新后重新选择。", 404)
        return part

    def batch(self, ref):
        if self.scope.mode == "single_instance":
            return self.scope.batch(ref)
        key = self.resolve(ref, "batch")
        return self.batches[key]

    def _has_materials(self, code: str) -> bool:
        if self._relations is not None and code in self._relations:
            return bool(self._relations[code]["materials"])
        if self._material_batch_ids is not None:
            return code in self._material_batch_ids
        if self.facts is not None:
            return bool(self.relations[code]["materials"])
        return self.scope.reader.repo.batch_has_materials(code)

    def prepare(self, action, payload, ref=None, *, located: Optional[LocatedBatchTarget] = None):
        """Consume the normalized command input; no further input conversion during apply."""
        if action == "create":
            if self.scope.mode == "single_create" and self.facts is None and not self.identities:
                part = self._resolve_single_part(payload["part_ref"])
                part_no = part["part_no"]
                if self.scope.reader.repo.batch_exists(payload["business_code"]):
                    self.used_codes.add(payload["business_code"])
            else:
                part_no = self.resolve(payload["part_ref"], "part")
                part = self.parts[part_no]
            return self.create(Batch(batch_id=payload["business_code"], part_no=part_no,
                                     part_name=part["part_name"], **payload["fields"]))
        batch = located.batch if located is not None else self.batch(ref)
        code = batch["batch_id"]
        if action == "delete":
            if located is not None and located.relations is not None:
                require_delete_allowed(located.relations)
            else:
                require_deletable(self.relations[code])
            self.used_codes.discard(code)
            return BatchChange(action, code, ref, {})
        raw_fields = payload["fields"]
        if located is not None and located.relations is not None:
            changes, mark_material_review = _quantity_material_readiness_update(raw_fields, batch, located.relations)
        else:
            changes, mark_material_review = resolve_batch_update(
                raw_fields,
                batch,
                has_materials=lambda: self._has_materials(code),
                relations=lambda: self.relations[code],
            )
        return BatchChange(action, code, ref, changes, mark_material_review=mark_material_review)

    def create(self, batch):
        if batch.batch_id in self.used_codes:
            raise BusinessError(ErrorCode.BATCH_ALREADY_EXISTS,
                f"批次号“{batch.batch_id}”已存在，这次没有保存。请改用别的批次号，或去修改已有的那个批次。")
        self.used_codes.add(batch.batch_id)
        return BatchChange("create", batch.batch_id, None, {}, batch)

    def copy(self, source, code):
        """Copies admit only nullable stored fields without table CHECKs; callers wrap this in stored_batch_values."""
        checked = normalize_batch_fields({
            "due_date": source["due_date"],
            "remark": source["remark"],
        })
        return self.create(
            Batch(
                batch_id=code,
                part_no=source["part_no"],
                part_name=text(source["part_name"], "part_name"),
                quantity=source["quantity"],
                due_date=checked["due_date"],
                priority=source["priority"],
                ready_status="no",
                ready_date=None,
                remark=checked["remark"],
            )
        )


class WorkbenchBatchService:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.identities = WorkbenchIdentityRepository(conn, logger=logger)
        self.repo = BatchRepository(conn, logger=logger)
        self.materials = BatchMaterialRepository(conn, logger=logger)

    def preparation(self, scope: BatchFactScope):
        return BatchChangePreparation(scope)

    def locate_write_target(
        self, scope: BatchFactScope, action: str, payload: Mapping[str, Any], ref: str
    ) -> LocatedBatchTarget:
        """Resolve the batch (layer ① 404) and enforce irreversible protection (layer ②) before fact check."""
        batch = scope.batch(ref)
        if action == "delete" or (
            action == "update" and batch_update_relation_need(payload["fields"], batch) == "full"
        ):
            relations = index_relations(scope.load())[batch["batch_id"]]
            require_unreferenced(relations)
            return LocatedBatchTarget(batch, relations)
        return LocatedBatchTarget(batch)

    def import_preparation(
        self,
        scope: BatchFactScope,
        *,
        batch_refs: Sequence[str],
        relation_refs: Sequence[str],
        material_refs: Sequence[str],
        part_refs: Sequence[str],
        create_codes: Sequence[str],
    ) -> BatchChangePreparation:
        tables = scope.reader.repo.import_apply_tables(
            batch_refs=batch_refs,
            part_refs=part_refs,
            create_codes=create_codes,
        )
        material_ref_set = set(material_refs)
        material_codes = [
            row["entity_key"]
            for row in tables["WorkbenchEntityRefs"]
            if row["kind"] == "batch" and row["active"] and row["ref"] in material_ref_set
        ]
        material_batch_ids = scope.reader.repo.batch_ids_with_materials(material_codes)
        return BatchChangePreparation(
            scope,
            tables=tables,
            relation_refs=relation_refs,
            material_batch_ids=material_batch_ids,
        )

    def apply_prepared_many(self, changes):
        if not changes:
            return []
        created_codes = []
        for change in changes:
            if change.action == "create":
                self.repo.create(change.created)
                created_codes.append(change.business_code)
            elif change.action == "delete":
                self.repo.delete(change.business_code)
            elif change.fields:
                self.repo.update(change.business_code, change.fields)
                if change.mark_material_review:
                    self.materials.mark_quantity_review_required(change.business_code)
        identities = self.identities.active_map("batch", created_codes) if created_codes else {}
        outcomes = []
        for change in changes:
            ref = change.entity_ref
            if change.action == "create":
                ref = identities[change.business_code].ref
            result = "unchanged" if change.action == "update" and not change.fields else "committed"
            outcomes.append(WorkbenchCommandOutcome(result, {"entity_ref": ref, "business_code": change.business_code}))
        return outcomes

    def apply_prepared(self, change):
        return self.apply_prepared_many([change])[0]
