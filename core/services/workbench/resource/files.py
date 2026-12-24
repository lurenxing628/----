"""Atomic upsert and complete scoped export, using existing resource domains."""

from datetime import datetime
from typing import Union, cast

from core.errors import BusinessError, ErrorCode, ValidationError
from core.infrastructure.transaction import TransactionManager
from core.models.workbench_action_values import AtomicActionPreview
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_resource_action import (
    ResourceColumnRejected,
    action_column_field,
    action_row,
    check_category,
    reject_action_row,
    resource_refs,
)
from core.models.workbench_resource_file import MULTI_CODES, READONLY, RELATIONS, WRITABLE, import_request
from core.models.workbench_resource_file_source import PreparedImportSource
from core.models.workbench_resource_input import (
    PYTHON38_ISSPACE_CHARS,
    admit_decoded_business_code,
)
from core.models.workbench_resource_query import ResourcePageRequest
from core.services.workbench.facts.file_codec import read_resource_file
from data.repositories.workbench_resource_file_repo import WorkbenchResourceFileRepository
from data.repositories.workbench_resource_table_repo import WorkbenchResourceTableRepository

from .entities import WorkbenchResourceService
from .file_input import ResourceFileInput, proposed_fields, same_value
from .file_projection import file_resource, flat_resource, reference_count, resource_export_state
from .queries import WorkbenchResourceQueryService
from .scope import ResourceFactScope
from .suppliers import WorkbenchSupplierService
from .table_facts import capture_export_facts, capture_scoped_export_facts


class WorkbenchResourceFileService:
    def __init__(self, conn, kind, logger=None, reader=None):
        self.conn, self.kind = conn, kind
        self.reader = reader if reader is not None else WorkbenchResourceQueryService(conn, kind, logger)
        self.adapter = cast(Union[WorkbenchResourceService, WorkbenchSupplierService], self.reader.domain)
        self.repo = WorkbenchResourceFileRepository(conn, logger)
        self.tx = TransactionManager(conn)

    def _prepare_source(self, content, *, file_format, mode, category):
        request = import_request(self.kind, file_format, mode, category=category)
        source, notices = read_resource_file(self.kind, content, file_format)
        return PreparedImportSource.build(request, source, notices)

    def preview_import(self, content, *, file_format, mode, category):
        return self.preview_source(self._prepare_source(content, file_format=file_format, mode=mode, category=category))

    def preview_source(self, prepared):
        """按保留源重跑导入预检：文件不再读一遍，库里的现状在这次读事务里重新核对（剔错重检走这里）。"""
        with self.tx.transaction():
            return self._prepare_import(prepared)[0]

    def _prepare_import(self, prepared):
        request = prepared.request()
        category = request["category"] if self.kind == "op_type" else None
        source, notices = prepared.parsed()
        # 编号列在读文件时已转成文字；没有编号（留空或这一格已报错）的行不参与查库。
        codes = sorted({code for item in source for code in (item["values"].get("business_code"),) if code is not None})
        file_labels = (
            {
                item["row"]: item["values"]["label"].strip(PYTHON38_ISSPACE_CHARS)
                for item in source
                if type(item["values"].get("label")) is str
            }
            if self.kind == "op_type"
            else {}
        )
        preparation = self._capture_import(source, codes, file_labels)
        identities = {
            code: identity
            for code in codes
            for identity in (preparation.find_identity(self.kind, code),)
            if identity is not None
        }
        existing = list(identities)
        states = preparation.states(self.kind, existing)
        histories = self.repo.identity_histories(self.kind, [code for code in codes if code not in states])
        inputs = ResourceFileInput(self.reader, preparation)
        adapter = self.adapter
        prepare_change = (
            (
                lambda code, identity, payload, state, related: adapter.prepare_import(
                    code, identity, payload, state, related=related
                )
            )
            if isinstance(adapter, WorkbenchSupplierService)
            else (
                lambda code, identity, payload, state, related: adapter.prepare_import(
                    code, identity, payload, state, preparation, related=related
                )
            )
        )
        planned = [
            self._import_row(
                item, category, preparation, identities, states, histories, inputs, file_labels, prepare_change
            )
            for item in source
        ]
        rows = [row for row, _change in planned]
        self._duplicates(rows, "business_code", file_labels)
        if self.kind == "op_type":
            self._duplicates(rows, "label", file_labels)
        if isinstance(self.adapter, WorkbenchSupplierService):
            self.adapter.reject_if_exhausts_available(planned, field="status")
        preview = AtomicActionPreview.build(self.kind + ".import", request, rows, notices, source=prepared)
        return preview, [change for _row, change in planned]

    def _capture_import(self, source, codes, file_labels):
        selected = {}
        for field, (_target, kind, _category) in RELATIONS[self.kind].items():
            for item in source:
                value = item["values"].get(field)
                if value is not None:
                    selected.setdefault(kind, set()).update(value if field in MULTI_CODES else (value,))
        names = {"op_type": {label for label in file_labels.values() if label}} if self.kind == "op_type" else {}
        return self.reader.preparation(
            codes={self.kind: set(codes)},
            selected_codes=selected,
            names=names,
            machine_authorizations=(self.kind == "machine"),
        )

    @staticmethod
    def _duplicates(rows, field, file_labels):
        seen = {}
        explicit = set()
        for row in rows:
            if field == "business_code":
                value = row["business_code"]
                if value is not None:
                    seen.setdefault(value, []).append(row)
                    explicit.add(value)
            else:
                file_label = file_labels.get(row["row"])
                value = file_label or (row["before"]["label"] if row["before"] is not None else None)
                if value is not None:
                    seen.setdefault(value, []).append(row)
                    if file_label is not None:
                        explicit.add(value)
        for value, repeated in seen.items():
            if len(repeated) > 1 and value in explicit:
                numbers = ", ".join(str(row["row"]) for row in repeated)
                for row in repeated:
                    reject_action_row(
                        row,
                        "文件里有重复的编号或名称，这些行都没有导入：第 " + numbers + " 行。请去掉重复项后重新上传。",
                        field=field,
                        code="duplicate_entry",
                    )

    def _import_row(
        self, source, category, preparation, identities, states, histories, inputs, file_labels, prepare_change
    ):
        row = action_row(source["row"])
        row["errors"] = list(source["errors"])
        errored_fields = {item["field"] for item in row["errors"]}
        values = source["values"]
        change = None
        row["reference_fields"] = [key for key in READONLY[self.kind] if key in values]
        code_label = "供应商编号" if self.kind == "supplier" else "编号"
        code = values.get("business_code")
        if code is None:
            if "business_code" not in errored_fields:
                reject_action_row(row, code_label + "不能留空，这一行没有导入。请填好编号。", field="business_code")
            return row, None
        row["business_code"] = code
        identity = identities.get(code)
        raw = None
        try:
            if identity is None:
                # 新编号还没有任何关联，关联数是真实的 0；没写编号的行认不出是哪一条，保持未知。
                row.update(action="create", expected={"state": None, "history": histories[code]}, reference_count=0)
                try:
                    admit_decoded_business_code(code, label=code_label)
                except ValidationError as exc:
                    reject_action_row(row, exc.message, field="business_code")
            else:
                row["action"] = "update"
                state = states[code]
                raw = state["supplier"] if self.kind == "supplier" else state["record"]
                expected = {"state": state}
                authorizations = (
                    preparation.authorizations(self.kind, code) if self.kind in ("machine", "operator") else ()
                )
                row.update(
                    entity_ref=identity.ref,
                    expected=expected,
                    before=flat_resource(
                        self.kind, identity, preparation.export_state(self.kind, code), authorizations
                    ),
                    reference_count=reference_count(self.kind, state),
                )
                check_category(self.kind, raw, category)
            normalized, related = inputs.normalize(
                row["action"],
                code,
                values,
                row["before"],
                category,
                stored=raw,
                errored_fields=errored_fields,
                stripped_label=file_labels.get(source["row"]),
            )
            if not row["errors"]:
                row["input"], row["related"] = normalized, related
                change = prepare_change(code, identity, normalized, row["expected"]["state"], related)
                self._classify(row)
        except ValidationError as exc:
            # 文件取值与关联编号的每个拒绝点都指明了字段。
            col_field = action_column_field(exc.field)
            if col_field not in errored_fields:
                reject_action_row(row, exc.message, field=col_field)
        except BusinessError as exc:
            if exc.code != ErrorCode.DUPLICATE_ENTRY:
                raise
            reject_action_row(row, exc.message, code="duplicate_entry", field="label")
        except ResourceColumnRejected as exc:
            reject_action_row(row, str(exc), field=exc.column_field, code=exc.code)
        except WorkbenchCommandRejected as exc:
            reject_action_row(row, str(exc), code=exc.code)
        return row, change

    def _classify(self, row):
        before, payload = row["before"], row["input"]
        row["after"] = proposed_fields(self.kind, row["business_code"], before, payload, row["related"])
        if before is None:
            row["result"] = "new"
            return
        row["changes"] = {
            key: {"before": before[key], "after": row["after"][key]}
            for key in WRITABLE[self.kind]
            if key in row["after"] and not same_value(before[key], row["after"][key])
        }
        if self.kind == "operator" and row["after"]["skills_declared"] != before["skills_declared"]:
            row["changes"]["skills_declared"] = {
                "before": before["skills_declared"],
                "after": row["after"]["skills_declared"],
            }
        row["result"] = "update" if row["changes"] else "unchanged"
        row["requires_confirmation"] = bool(
            row["changes"]
            and (
                row["related"]
                or row["reference_count"]
                or set(row["changes"])
                & {"status", "default_days", "default_merge_mode", "category", "max_concurrent_machines"}
            )
        )
        if row["requires_confirmation"]:
            row["notes"].append("该记录已被其他资料使用，或涉及状态、排产资格变更，请核对影响后确认导入。")

    def confirm_import(self, preview, *, now: datetime):
        if not self.conn.in_transaction:
            raise RuntimeError("资源导入确认必须在外层工作台写事务中执行。")
        current, changes = self._prepare_import(preview.source)
        document = preview.check_current(current)
        outcomes = self.adapter.apply_prepared_many(changes, now=now)
        results = [
            {"row": row["row"], "result": outcome.result, **outcome.data}
            for row, outcome in zip(document["rows"], outcomes)
        ]
        result = "committed" if any(row["result"] == "committed" for row in results) else "unchanged"
        return WorkbenchCommandOutcome(result, {"rows": results, "summary": document["summary"]})

    def preview_export(self, scope: ResourceFactScope, selection, *, request, selected_refs=None):
        """Export arguments holding the validated request (and any explicit refs), with their row count."""
        if not self.conn.in_transaction:
            raise RuntimeError("资源导出预览必须在已验证的查询快照事务中执行。")
        if selection == "selected":
            refs = resource_refs(selected_refs, allow_empty=True)
            identities = self.reader.resolve_refs(refs)
            if self.kind == "op_type" and request.category is not None and identities:
                repo = WorkbenchResourceTableRepository(self.conn, self.reader.logger)
                rows = {
                    row["op_type_id"]: row for row in repo.raw_rows("op_type", [item.entity_key for item in identities])
                }
                for identity in identities:
                    check_category(self.kind, rows[identity.entity_key], request.category)
            return {"request": request, "selected_refs": refs}, len(refs)
        effective = ResourcePageRequest(kind=self.kind, category=request.category) if selection == "all" else request
        return {"request": effective}, scope.count_matching(effective)

    def export_rows(self, scope: ResourceFactScope, *, request, selected_refs=None):
        """在已验证的读快照里读完整份导出行；编码文件由调用方用 write_resource_file 在读事务结束后做。"""
        if not self.conn.in_transaction:
            raise RuntimeError("资源导出必须在已验证的查询快照事务中执行。")
        if selected_refs is None:
            identities = scope.matching_identities(request)
            facts = capture_scoped_export_facts(
                self.conn,
                self.reader.logger,
                self.kind,
                [item.entity_key for item in identities],
                scope.table_facts_for(request),
            )
        else:
            identities = self.reader.resolve_refs(selected_refs)
            facts = capture_export_facts(
                self.conn, self.reader.logger, self.kind, [item.entity_key for item in identities]
            )
        return list(self._export_rows(identities, facts))

    def _export_rows(self, identities, facts):
        auth_key = "machine_id" if self.kind == "machine" else "operator_id"
        for identity in identities:
            code = identity.entity_key
            state = resource_export_state(facts, self.kind, code)
            authorizations = (
                facts.grouped("authorizations", auth_key)[code] if self.kind in ("machine", "operator") else ()
            )
            yield file_resource(self.kind, identity, state, authorizations)
